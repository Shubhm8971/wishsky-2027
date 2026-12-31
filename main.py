import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(exist_ok=True)
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
SQLITE_PATH = BASE_DIR / "wishsky_local.db"

RATE_LIMIT_MAX_WISHES = int(os.getenv("WISH_RATE_LIMIT_MAX", "5"))
RATE_LIMIT_WINDOW_SEC = int(os.getenv("WISH_RATE_LIMIT_WINDOW", "60"))
RATE_LIMIT_SHARED_DB = os.getenv("WISH_RATE_LIMIT_SHARED_DB", "").strip().lower() in {
    "1",
    "true",
    "yes",
}
_wish_rate_buckets: dict[tuple[str, str], deque[float]] = defaultdict(deque)

WISH_SEAL_KEY = os.getenv("WISH_SEAL_KEY", "").strip()
_fernet = None
_fernet_disabled = False

_pg_pool = None
_pg_pool_disabled = False


def hash_admin_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def verify_admin_token(
    provided_token: Optional[str],
    token_hash: Optional[str],
    legacy_token: Optional[str] = None,
) -> bool:
    if not provided_token:
        return False
    if token_hash:
        provided_hash = hash_admin_token(provided_token)
        return hmac.compare_digest(provided_hash, token_hash)
    if legacy_token:
        return hmac.compare_digest(provided_token, legacy_token)
    return False


def get_fernet():
    global _fernet, _fernet_disabled
    if not WISH_SEAL_KEY or _fernet_disabled:
        return None
    if _fernet is None:
        try:
            from cryptography.fernet import Fernet

            _fernet = Fernet(WISH_SEAL_KEY.encode("utf-8"))
        except Exception as exc:
            print(f"[wishsky] Fernet init failed: {exc}", flush=True)
            _fernet_disabled = True
            return None
    return _fernet


def seal_wish_message(plaintext: str) -> str:
    f = get_fernet()
    if f is None:
        return plaintext
    token = f.encrypt(plaintext.encode("utf-8")).decode("utf-8")
    return f"enc:v1:{token}"


def unseal_wish_message(stored: str) -> str:
    if not stored or not stored.startswith("enc:v1:"):
        return stored
    f = get_fernet()
    if f is None:
        return stored
    try:
        token = stored[len("enc:v1:") :].encode("utf-8")
        return f.decrypt(token).decode("utf-8")
    except Exception:
        return stored


def get_pg_pool():
    global _pg_pool, _pg_pool_disabled
    if not DATABASE_URL or _pg_pool_disabled:
        return None
    if _pg_pool is None:
        try:
            from psycopg_pool import ConnectionPool

            _pg_pool = ConnectionPool(
                conninfo=DATABASE_URL,
                min_size=1,
                max_size=int(os.getenv("PG_POOL_MAX", "8")),
                kwargs={"autocommit": True},
                open=True,
            )
        except Exception as exc:
            print(f"[wishsky] PG pool init failed: {exc}", flush=True)
            _pg_pool_disabled = True
            return None
    return _pg_pool


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield
    global _pg_pool
    if _pg_pool is not None:
        try:
            _pg_pool.close()
        except Exception:
            pass
        _pg_pool = None


app = FastAPI(title="WishSky 2027", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").strip()
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _enforce_memory_rate_limit(slug: str, client_ip: str) -> Optional[int]:
    now = time.monotonic()
    key = (client_ip, slug)
    bucket = _wish_rate_buckets[key]

    while bucket and now - bucket[0] >= RATE_LIMIT_WINDOW_SEC:
        bucket.popleft()

    if len(bucket) >= RATE_LIMIT_MAX_WISHES:
        retry_after = max(1, int(RATE_LIMIT_WINDOW_SEC - (now - bucket[0])) + 1)
        return retry_after

    bucket.append(now)
    return None


def enforce_wish_rate_limit(slug: str, client_ip: str) -> Optional[int]:
    if RATE_LIMIT_SHARED_DB and DATABASE_URL:
        try:
            bucket_epoch = int(time.time() // RATE_LIMIT_WINDOW_SEC)
            retry_after = RATE_LIMIT_WINDOW_SEC - (int(time.time()) % RATE_LIMIT_WINDOW_SEC)
            with pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        insert into wish_rate_limits (bucket_key, window_epoch, hits)
                        values (%s, %s, 1)
                        on conflict (bucket_key, window_epoch)
                        do update set hits = wish_rate_limits.hits + 1
                        returning hits
                        """,
                        (f"{client_ip}:{slug}", bucket_epoch),
                    )
                    row = cur.fetchone()
                    if row and int(row[0]) > RATE_LIMIT_MAX_WISHES:
                        return max(1, retry_after)
            return None
        except Exception:
            pass
    return _enforce_memory_rate_limit(slug, client_ip)


def build_base_url(request: Request) -> str:
    base_url = str(request.base_url).rstrip("/")
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if proto == "https" and base_url.startswith("http://"):
        base_url = "https://" + base_url[len("http://") :]
    return base_url


def build_og_image_url(request: Request) -> str:
    return f"{build_base_url(request)}/static/og-wishsky.png"


class _PooledConnCtx:
    def __init__(self, pool, conn):
        self._pool = pool
        self._conn = conn

    def __enter__(self):
        return self._conn

    def __exit__(self, exc_type, exc, tb):
        if self._pool is not None:
            self._pool.putconn(self._conn)
        else:
            self._conn.close()


def pg_connection():
    pool = get_pg_pool()
    if pool is not None:
        return _PooledConnCtx(pool, pool.getconn())
    import psycopg

    conn = psycopg.connect(DATABASE_URL, autocommit=True)
    return _PooledConnCtx(None, conn)


def init_db():
    if DATABASE_URL:
        with pg_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    create table if not exists rooms (
                        id uuid default gen_random_uuid() primary key,
                        slug text unique not null,
                        owner_name text not null,
                        theme text default 'sky-lanterns',
                        admin_token text,
                        admin_token_hash text,
                        unlock_at timestamptz default '2027-01-01T00:00:00+05:30',
                        created_at timestamptz default now()
                    );
                    """
                )
                cur.execute(
                    """
                    alter table rooms add column if not exists admin_token_hash text;
                    """
                )
                cur.execute(
                    """
                    create table if not exists wishes (
                        id uuid default gen_random_uuid() primary key,
                        room_id uuid references rooms(id) on delete cascade not null,
                        sender_name text default 'Anonymous',
                        icon_type text default 'lantern',
                        message text not null,
                        pos_x double precision,
                        pos_y double precision,
                        created_at timestamptz default now()
                    );
                    """
                )
                cur.execute(
                    """
                    alter table wishes add column if not exists pos_x double precision;
                    """
                )
                cur.execute(
                    """
                    alter table wishes add column if not exists pos_y double precision;
                    """
                )
                cur.execute(
                    """
                    create index if not exists idx_wishes_room_created
                    on wishes (room_id, created_at);
                    """
                )
                if RATE_LIMIT_SHARED_DB:
                    cur.execute(
                        """
                        create table if not exists wish_rate_limits (
                            bucket_key text not null,
                            window_epoch bigint not null,
                            hits int not null default 1,
                            primary key (bucket_key, window_epoch)
                        );
                        """
                    )
    else:
        conn = sqlite3.connect(SQLITE_PATH)
        conn.execute(
            """
            create table if not exists rooms (
                id text primary key,
                slug text unique not null,
                owner_name text not null,
                theme text default 'sky-lanterns',
                admin_token text,
                admin_token_hash text,
                unlock_at text not null,
                created_at text not null
            )
            """
        )
        cols = {row[1] for row in conn.execute("pragma table_info(rooms)").fetchall()}
        if "admin_token_hash" not in cols:
            conn.execute("alter table rooms add column admin_token_hash text")
        conn.execute(
            """
            create table if not exists wishes (
                id text primary key,
                room_id text not null,
                sender_name text default 'Anonymous',
                icon_type text default 'lantern',
                message text not null,
                pos_x real,
                pos_y real,
                created_at text not null
            )
            """
        )
        wish_cols = {row[1] for row in conn.execute("pragma table_info(wishes)").fetchall()}
        if "pos_x" not in wish_cols:
            conn.execute("alter table wishes add column pos_x real")
        if "pos_y" not in wish_cols:
            conn.execute("alter table wishes add column pos_y real")
        conn.commit()
        conn.close()


class CreateRoomRequest(BaseModel):
    owner_name: str = Field(..., min_length=1, max_length=40)
    theme: Literal["sky-lanterns", "time-capsule", "midnight-wall"] = "sky-lanterns"


class CreateWishRequest(BaseModel):
    sender_name: Optional[str] = Field(default="Anonymous", max_length=30)
    icon_type: Literal["lantern", "star", "sparkle", "heart"] = "lantern"
    message: str = Field(..., min_length=1, max_length=500)
    pos_x: Optional[float] = Field(default=None, ge=8.0, le=92.0)
    pos_y: Optional[float] = Field(default=None, ge=14.0, le=86.0)


def parse_unlock_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


@app.head("/")
def home_head():
    return Response(status_code=200)


@app.head("/health")
def health_head():
    return Response(status_code=200)


@app.get("/health")
def health():
    return {
        "status": "ok",
        "db": "postgres" if DATABASE_URL else "sqlite",
        "pool": "active" if get_pg_pool() is not None else "direct_or_sqlite",
        "seal": "fernet" if get_fernet() is not None else "plain_or_disabled",
    }


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    base_url = build_base_url(request)
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "og_image_url": f"{base_url}/static/og-wishsky.png",
            "page_url": f"{base_url}/",
        },
    )


@app.get("/w/{slug}", response_class=HTMLResponse)
def room_page(request: Request, slug: str):
    base_url = build_base_url(request)
    return templates.TemplateResponse(
        request,
        "room.html",
        {
            "slug": slug,
            "og_image_url": f"{base_url}/static/og-wishsky.png",
            "page_url": f"{base_url}/w/{slug}",
        },
    )


@app.post("/api/rooms", status_code=201)
def create_room(payload: CreateRoomRequest):
    clean_name = re.sub(r"[^a-z0-9]", "", payload.owner_name.lower())[:12] or "user"
    slug = f"{clean_name}-{secrets.token_hex(3)}"
    raw_token = secrets.token_hex(16)
    token_hash = hash_admin_token(raw_token)
    unlock_at = "2027-01-01T00:00:00+05:30"
    now_iso = datetime.now(timezone.utc).isoformat()
    owner_clean = re.sub(r"\s+", " ", payload.owner_name.strip())

    if DATABASE_URL:
        with pg_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    insert into rooms (slug, owner_name, theme, admin_token, admin_token_hash, unlock_at)
                    values (%s, %s, %s, null, %s, %s)
                    returning slug, owner_name, theme, unlock_at
                    """,
                    (slug, owner_clean, payload.theme, token_hash, unlock_at),
                )
                row = cur.fetchone()
        unlock_out = row[3].isoformat() if hasattr(row[3], "isoformat") else str(row[3])
    else:
        room_id = secrets.token_hex(16)
        conn = sqlite3.connect(SQLITE_PATH)
        conn.execute(
            """
            insert into rooms (id, slug, owner_name, theme, admin_token, admin_token_hash, unlock_at, created_at)
            values (?, ?, ?, ?, null, ?, ?, ?)
            """,
            (room_id, slug, owner_clean, payload.theme, token_hash, unlock_at, now_iso),
        )
        conn.commit()
        conn.close()
        row = (slug, owner_clean, payload.theme, unlock_at)
        unlock_out = unlock_at

    return {
        "slug": row[0],
        "owner_name": row[1],
        "theme": row[2],
        "admin_token": raw_token,
        "unlock_at": unlock_out,
        "share_path": f"/w/{row[0]}",
        "owner_path": f"/w/{row[0]}?token={raw_token}",
    }


@app.get("/api/rooms/{slug}")
def get_room(slug: str, token: Optional[str] = Query(default=None)):
    if DATABASE_URL:
        with pg_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "select id, slug, owner_name, theme, admin_token, admin_token_hash, unlock_at from rooms where slug = %s",
                    (slug,),
                )
                room = cur.fetchone()
                if not room:
                    raise HTTPException(status_code=404, detail="Room not found")
                room_id, slug, owner_name, theme, admin_token, admin_token_hash, unlock_at = room
                unlock_str = unlock_at.isoformat() if hasattr(unlock_at, "isoformat") else str(unlock_at)
                is_unlocked = datetime.now(timezone.utc) >= parse_unlock_dt(unlock_str)
                is_owner = verify_admin_token(token, admin_token_hash, admin_token)

                cur.execute("select count(*) from wishes where room_id = %s", (room_id,))
                wish_count = int(cur.fetchone()[0])

                if is_unlocked and is_owner:
                    cur.execute(
                        "select id, sender_name, icon_type, message, pos_x, pos_y, created_at from wishes where room_id = %s order by created_at asc",
                        (room_id,),
                    )
                    rows = cur.fetchall()
                    wishes = [
                        {
                            "id": str(r[0]),
                            "sender_name": r[1],
                            "icon_type": r[2],
                            "message": unseal_wish_message(r[3]),
                            "pos_x": float(r[4]) if r[4] is not None else None,
                            "pos_y": float(r[5]) if r[5] is not None else None,
                            "created_at": r[6].isoformat() if hasattr(r[6], "isoformat") else str(r[6]),
                        }
                        for r in rows
                    ]
                else:
                    cur.execute(
                        "select id, sender_name, icon_type, pos_x, pos_y, created_at from wishes where room_id = %s order by created_at asc",
                        (room_id,),
                    )
                    rows = cur.fetchall()
                    wishes = [
                        {
                            "id": str(r[0]),
                            "sender_name": r[1],
                            "icon_type": r[2],
                            "pos_x": float(r[3]) if r[3] is not None else None,
                            "pos_y": float(r[4]) if r[4] is not None else None,
                            "created_at": r[5].isoformat() if hasattr(r[5], "isoformat") else str(r[5]),
                        }
                        for r in rows
                    ]
    else:
        conn = sqlite3.connect(SQLITE_PATH)
        cur = conn.cursor()
        cur.execute(
            "select id, slug, owner_name, theme, admin_token, admin_token_hash, unlock_at from rooms where slug = ?",
            (slug,),
        )
        room = cur.fetchone()
        if not room:
            conn.close()
            raise HTTPException(status_code=404, detail="Room not found")
        room_id, slug, owner_name, theme, admin_token, admin_token_hash, unlock_at = room
        unlock_str = unlock_at.isoformat() if hasattr(unlock_at, "isoformat") else str(unlock_at)
        is_unlocked = datetime.now(timezone.utc) >= parse_unlock_dt(unlock_str)
        is_owner = verify_admin_token(token, admin_token_hash, admin_token)

        cur.execute("select count(*) from wishes where room_id = ?", (room_id,))
        wish_count = int(cur.fetchone()[0])

        if is_unlocked and is_owner:
            cur.execute(
                "select id, sender_name, icon_type, message, pos_x, pos_y, created_at from wishes where room_id = ? order by created_at asc",
                (room_id,),
            )
            rows = cur.fetchall()
            wishes = [
                {
                    "id": r[0],
                    "sender_name": r[1],
                    "icon_type": r[2],
                    "message": unseal_wish_message(r[3]),
                    "pos_x": float(r[4]) if r[4] is not None else None,
                    "pos_y": float(r[5]) if r[5] is not None else None,
                    "created_at": r[6],
                }
                for r in rows
            ]
        else:
            cur.execute(
                "select id, sender_name, icon_type, pos_x, pos_y, created_at from wishes where room_id = ? order by created_at asc",
                (room_id,),
            )
            rows = cur.fetchall()
            wishes = [
                {
                    "id": r[0],
                    "sender_name": r[1],
                    "icon_type": r[2],
                    "pos_x": float(r[3]) if r[3] is not None else None,
                    "pos_y": float(r[4]) if r[4] is not None else None,
                    "created_at": r[5],
                }
                for r in rows
            ]
        conn.close()

    return {
        "slug": slug,
        "owner_name": owner_name,
        "theme": theme,
        "unlock_at": unlock_str,
        "is_unlocked": is_unlocked,
        "is_owner": is_owner,
        "wish_count": wish_count,
        "wishes": wishes,
    }


@app.post("/api/rooms/{slug}/wishes", status_code=201)
def create_wish(slug: str, payload: CreateWishRequest, request: Request):
    retry_after = enforce_wish_rate_limit(slug, get_client_ip(request))
    if retry_after is not None:
        return JSONResponse(
            status_code=429,
            content={"detail": f"Too many wishes sent. Try again in {retry_after}s."},
            headers={"Retry-After": str(retry_after)},
        )

    sender = re.sub(r"\s+", " ", (payload.sender_name or "").strip())[:30] or "Anonymous"
    message = payload.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    sealed_message = seal_wish_message(message)
    now_iso = datetime.now(timezone.utc).isoformat()

    if DATABASE_URL:
        with pg_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("select id from rooms where slug = %s", (slug,))
                room = cur.fetchone()
                if not room:
                    raise HTTPException(status_code=404, detail="Room not found")
                cur.execute(
                    "insert into wishes (room_id, sender_name, icon_type, message, pos_x, pos_y) values (%s, %s, %s, %s, %s, %s)",
                    (room[0], sender, payload.icon_type, sealed_message, payload.pos_x, payload.pos_y),
                )
    else:
        conn = sqlite3.connect(SQLITE_PATH)
        cur = conn.cursor()
        cur.execute("select id from rooms where slug = ?", (slug,))
        room = cur.fetchone()
        if not room:
            conn.close()
            raise HTTPException(status_code=404, detail="Room not found")
        cur.execute(
            "insert into wishes (id, room_id, sender_name, icon_type, message, pos_x, pos_y, created_at) values (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                secrets.token_hex(16),
                room[0],
                sender,
                payload.icon_type,
                sealed_message,
                payload.pos_x,
                payload.pos_y,
                now_iso,
            ),
        )
        conn.commit()
        conn.close()

    return {"ok": True}


@app.delete("/api/rooms/{slug}/wishes/{wish_id}")
def delete_wish(slug: str, wish_id: str, token: Optional[str] = Query(default=None)):
    if not token:
        raise HTTPException(status_code=401, detail="Owner token required")

    if DATABASE_URL:
        with pg_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "select id, admin_token, admin_token_hash from rooms where slug = %s",
                    (slug,),
                )
                room = cur.fetchone()
                if not room:
                    raise HTTPException(status_code=404, detail="Room not found")
                room_id, admin_token, admin_token_hash = room
                if not verify_admin_token(token, admin_token_hash, admin_token):
                    raise HTTPException(status_code=403, detail="Invalid owner token")
                cur.execute(
                    "delete from wishes where id::text = %s and room_id = %s returning id",
                    (wish_id, room_id),
                )
                deleted = cur.fetchone()
                if not deleted:
                    raise HTTPException(status_code=404, detail="Wish not found")
    else:
        conn = sqlite3.connect(SQLITE_PATH)
        cur = conn.cursor()
        cur.execute(
            "select id, admin_token, admin_token_hash from rooms where slug = ?",
            (slug,),
        )
        room = cur.fetchone()
        if not room:
            conn.close()
            raise HTTPException(status_code=404, detail="Room not found")
        room_id, admin_token, admin_token_hash = room
        if not verify_admin_token(token, admin_token_hash, admin_token):
            conn.close()
            raise HTTPException(status_code=403, detail="Invalid owner token")
        cur.execute("delete from wishes where id = ? and room_id = ?", (wish_id, room_id))
        if cur.rowcount == 0:
            conn.close()
            raise HTTPException(status_code=404, detail="Wish not found")
        conn.commit()
        conn.close()

    return {"deleted": True}