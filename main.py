import os
import re
import secrets
import sqlite3
import time
from collections import defaultdict, deque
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
_wish_rate_buckets: dict[tuple[str, str], deque[float]] = defaultdict(deque)

app = FastAPI(title="WishSky 2027")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").strip()
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def enforce_wish_rate_limit(slug: str, client_ip: str) -> Optional[int]:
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


def build_og_image_url(request: Request) -> str:
    base_url = str(request.base_url).rstrip("/")
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if proto == "https" and base_url.startswith("http://"):
        base_url = "https://" + base_url[len("http://") :]
    return f"{base_url}/static/og-wishsky.png"


def get_pg_conn():
    import psycopg

    return psycopg.connect(DATABASE_URL, autocommit=True)


def init_db():
    if DATABASE_URL:
        with get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    create table if not exists rooms (
                        id uuid default gen_random_uuid() primary key,
                        slug text unique not null,
                        owner_name text not null,
                        theme text default 'sky-lanterns',
                        admin_token text not null,
                        unlock_at timestamptz default '2027-01-01T00:00:00+05:30',
                        created_at timestamptz default now()
                    );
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
                        created_at timestamptz default now()
                    );
                    """
                )
                cur.execute(
                    """
                    create index if not exists idx_wishes_room_created
                    on wishes (room_id, created_at);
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
                admin_token text not null,
                unlock_at text not null,
                created_at text not null
            )
            """
        )
        conn.execute(
            """
            create table if not exists wishes (
                id text primary key,
                room_id text not null,
                sender_name text default 'Anonymous',
                icon_type text default 'lantern',
                message text not null,
                created_at text not null
            )
            """
        )
        conn.commit()
        conn.close()


init_db()


class CreateRoomRequest(BaseModel):
    owner_name: str = Field(..., min_length=1, max_length=40)
    theme: Literal["sky-lanterns", "time-capsule", "midnight-wall"] = "sky-lanterns"


class CreateWishRequest(BaseModel):
    sender_name: Optional[str] = Field(default="Anonymous", max_length=30)
    icon_type: Literal["lantern", "star", "sparkle", "heart"] = "lantern"
    message: str = Field(..., min_length=1, max_length=500)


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
    }


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    og_image_url = build_og_image_url(request)
    return templates.TemplateResponse(
        request,
        "index.html",
        {"og_image_url": og_image_url},
    )


@app.get("/w/{slug}", response_class=HTMLResponse)
def room_page(request: Request, slug: str):
    og_image_url = build_og_image_url(request)
    page_url = og_image_url.removesuffix("/static/og-wishsky.png") + f"/w/{slug}"
    return templates.TemplateResponse(
        request,
        "room.html",
        {
            "slug": slug,
            "og_image_url": og_image_url,
            "page_url": page_url,
        },
    )


@app.post("/api/rooms", status_code=201)
def create_room(payload: CreateRoomRequest):
    clean_name = re.sub(r"[^a-z0-9]", "", payload.owner_name.lower())[:12] or "user"
    slug = f"{clean_name}-{secrets.token_hex(3)}"
    admin_token = secrets.token_hex(16)
    unlock_at = "2027-01-01T00:00:00+05:30"
    now_iso = datetime.now(timezone.utc).isoformat()
    owner_clean = re.sub(r"\s+", " ", payload.owner_name.strip())

    if DATABASE_URL:
        with get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    insert into rooms (slug, owner_name, theme, admin_token, unlock_at)
                    values (%s, %s, %s, %s, %s)
                    returning slug, owner_name, theme, admin_token, unlock_at
                    """,
                    (slug, owner_clean, payload.theme, admin_token, unlock_at),
                )
                row = cur.fetchone()
        unlock_out = row[4].isoformat() if hasattr(row[4], "isoformat") else str(row[4])
    else:
        room_id = secrets.token_hex(16)
        conn = sqlite3.connect(SQLITE_PATH)
        conn.execute(
            """
            insert into rooms (id, slug, owner_name, theme, admin_token, unlock_at, created_at)
            values (?, ?, ?, ?, ?, ?, ?)
            """,
            (room_id, slug, owner_clean, payload.theme, admin_token, unlock_at, now_iso),
        )
        conn.commit()
        conn.close()
        row = (slug, owner_clean, payload.theme, admin_token, unlock_at)
        unlock_out = unlock_at

    return {
        "slug": row[0],
        "owner_name": row[1],
        "theme": row[2],
        "admin_token": row[3],
        "unlock_at": unlock_out,
        "share_path": f"/w/{row[0]}",
        "owner_path": f"/w/{row[0]}?token={row[3]}",
    }


@app.get("/api/rooms/{slug}")
def get_room(slug: str, token: Optional[str] = Query(default=None)):
    if DATABASE_URL:
        with get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "select id, slug, owner_name, theme, admin_token, unlock_at from rooms where slug = %s",
                    (slug,),
                )
                room = cur.fetchone()
                if not room:
                    raise HTTPException(status_code=404, detail="Room not found")
                room_id, slug, owner_name, theme, admin_token, unlock_at = room
                unlock_str = unlock_at.isoformat() if hasattr(unlock_at, "isoformat") else str(unlock_at)
                is_unlocked = datetime.now(timezone.utc) >= parse_unlock_dt(unlock_str)
                is_owner = bool(token and token == admin_token)

                if is_unlocked and is_owner:
                    cur.execute(
                        "select id, sender_name, icon_type, message, created_at from wishes where room_id = %s order by created_at asc",
                        (room_id,),
                    )
                    rows = cur.fetchall()
                    wishes = [
                        {
                            "id": str(r[0]),
                            "sender_name": r[1],
                            "icon_type": r[2],
                            "message": r[3],
                            "created_at": r[4].isoformat() if hasattr(r[4], "isoformat") else str(r[4]),
                        }
                        for r in rows
                    ]
                else:
                    cur.execute(
                        "select id, sender_name, icon_type, created_at from wishes where room_id = %s order by created_at asc",
                        (room_id,),
                    )
                    rows = cur.fetchall()
                    wishes = [
                        {
                            "id": str(r[0]),
                            "sender_name": r[1],
                            "icon_type": r[2],
                            "created_at": r[3].isoformat() if hasattr(r[3], "isoformat") else str(r[3]),
                        }
                        for r in rows
                    ]
    else:
        conn = sqlite3.connect(SQLITE_PATH)
        cur = conn.cursor()
        cur.execute(
            "select id, slug, owner_name, theme, admin_token, unlock_at from rooms where slug = ?",
            (slug,),
        )
        room = cur.fetchone()
        if not room:
            conn.close()
            raise HTTPException(status_code=404, detail="Room not found")
        room_id, slug, owner_name, theme, admin_token, unlock_at = room
        unlock_str = unlock_at.isoformat() if hasattr(unlock_at, "isoformat") else str(unlock_at)
        is_unlocked = datetime.now(timezone.utc) >= parse_unlock_dt(unlock_str)
        is_owner = bool(token and token == admin_token)

        if is_unlocked and is_owner:
            cur.execute(
                "select id, sender_name, icon_type, message, created_at from wishes where room_id = ? order by created_at asc",
                (room_id,),
            )
            rows = cur.fetchall()
            wishes = [
                {"id": r[0], "sender_name": r[1], "icon_type": r[2], "message": r[3], "created_at": r[4]}
                for r in rows
            ]
        else:
            cur.execute(
                "select id, sender_name, icon_type, created_at from wishes where room_id = ? order by created_at asc",
                (room_id,),
            )
            rows = cur.fetchall()
            wishes = [
                {"id": r[0], "sender_name": r[1], "icon_type": r[2], "created_at": r[3]}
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
        "wish_count": len(wishes),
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
    now_iso = datetime.now(timezone.utc).isoformat()

    if DATABASE_URL:
        with get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("select id from rooms where slug = %s", (slug,))
                room = cur.fetchone()
                if not room:
                    raise HTTPException(status_code=404, detail="Room not found")
                cur.execute(
                    "insert into wishes (room_id, sender_name, icon_type, message) values (%s, %s, %s, %s)",
                    (room[0], sender, payload.icon_type, message),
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
            "insert into wishes (id, room_id, sender_name, icon_type, message, created_at) values (?, ?, ?, ?, ?, ?)",
            (secrets.token_hex(16), room[0], sender, payload.icon_type, message, now_iso),
        )
        conn.commit()
        conn.close()

    return {"ok": True}


@app.delete("/api/rooms/{slug}/wishes/{wish_id}")
def delete_wish(slug: str, wish_id: str, token: Optional[str] = Query(default=None)):
    if not token:
        raise HTTPException(status_code=401, detail="Owner token required")

    if DATABASE_URL:
        with get_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("select id, admin_token from rooms where slug = %s", (slug,))
                room = cur.fetchone()
                if not room:
                    raise HTTPException(status_code=404, detail="Room not found")
                room_id, admin_token = room
                if token != admin_token:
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
        cur.execute("select id, admin_token from rooms where slug = ?", (slug,))
        room = cur.fetchone()
        if not room:
            conn.close()
            raise HTTPException(status_code=404, detail="Room not found")
        room_id, admin_token = room
        if token != admin_token:
            conn.close()
            raise HTTPException(status_code=403, detail="Invalid owner token")
        cur.execute("delete from wishes where id = ? and room_id = ?", (wish_id, room_id))
        if cur.rowcount == 0:
            conn.close()
            raise HTTPException(status_code=404, detail="Wish not found")
        conn.commit()
        conn.close()

    return {"deleted": True}