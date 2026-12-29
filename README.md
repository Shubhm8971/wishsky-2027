# WishSky 2027

A New Year 2027 wish-collection web app (inspired by Decor My Tree) where friends drop sealed notes and icons around a glowing centerpiece lantern that unlocks at **00:00 IST on January 1, 2027**. Built with **FastAPI**, **PostgreSQL (Supabase)**, **Jinja2**, and **Tailwind CSS**, and deployed on **Render**.

## Features

- **Instant Room Creation (No Login):** Pick a name and backdrop theme (`sky-lanterns`, `time-capsule`, or `midnight-wall`) to generate a public share link (`/w/<slug>`) and a private owner link (`/w/<slug>?token=<admin_token>`), with local room recovery (`wishsky_2027_rooms`).
- **Full-Bleed Sky Stage:** Persistent `2027` centerpiece lantern with orbiting wish markers, modal composer, starter prompts, live wish-count badge/title, chime toggle, confetti unlock burst, and `1080×1920` Story card PNG export for unlocked owner rooms.
- **Server-Side Time-Lock:** Before `2027-01-01T00:00:00+05:30`, `GET /api/rooms/{slug}` returns only sender nicknames, icon types, timestamps, and `wish_count`—withholding message text on the backend.
- **Hashed Owner Tokens:** New rooms generate a raw token once for the owner link/drawer and store `admin_token_hash` (SHA-256, verified via `hmac.compare_digest`), keeping `admin_token` nullable for legacy room compatibility.
- **Optional Sealing at Rest:** When `WISH_SEAL_KEY` (44-char Fernet key) is set and `cryptography` is installed, new wishes are stored as `enc:v1:...` and unsealed only in the unlocked owner response; falls back cleanly to plaintext/disabled otherwise.
- **Owner Moderation & Controls:** Owners can remove wishes via `DELETE /api/rooms/{slug}/wishes/{wish_id}?token=<admin_token>` and filter/sort/search unlocked wishes.
- **Rate Limiting & Uptime Hygiene:** Per-room IP rate limiting (`429` + `Retry-After`, with optional `WISH_RATE_LIMIT_SHARED_DB`), `HEAD` support on `/` and `/health`, and HTTPS-aware `1200×630` Open Graph / Twitter card previews (`/static/og-wishsky.png`).
- **Automatic Local Fallback:** Uses Supabase PostgreSQL when `DATABASE_URL` is set, and falls back to a local SQLite file (`wishsky_local.db`) for offline development.

## Tech Stack

- **Backend:** Python, FastAPI, Uvicorn, Pydantic, `psycopg[binary]`, optional `psycopg-pool`, `cryptography`, `python-dotenv`
- **Database:** PostgreSQL (Supabase) / SQLite (local fallback)
- **Frontend:** Jinja2 templates, Tailwind CSS, vanilla JavaScript (Canvas API, Web Audio API)
- **Hosting:** Render

## Environment Variables

- `DATABASE_URL` — Supabase PostgreSQL connection string (omit for local SQLite fallback).
- `WISH_SEAL_KEY` — Optional Fernet key for sealing `wishes.message` at rest.
- `WISH_RATE_LIMIT_MAX` — Max wish submissions per window (default: `5`).
- `WISH_RATE_LIMIT_WINDOW` — Rate-limit window in seconds (default: `60`).
- `WISH_RATE_LIMIT_SHARED_DB` — Set to `1`/`true` to persist rate limits in `wish_rate_limits`.
- `PG_POOL_MAX` — Optional max `psycopg-pool` connections (default: `8`).

## Supabase Migration (Token Hashing)

```sql
alter table rooms add column if not exists admin_token_hash text;
alter table rooms alter column admin_token drop not null;
```

Project Structure
Directory tree
```
wishsky-2027/
├── templates/
│   ├── index.html       # Room creator, jumper, recovery drawer & copyable links
│   └── room.html        # Full-bleed sky, orbiting wishes, modal form, popover & Story export
├── static/
│   └── og-wishsky.png   # 1200x630 Open Graph / Twitter preview image
├── .env                 # Local secrets (ignored by Git)
├── .gitignore
├── main.py              # FastAPI app, DB/pool layer, token hashing, sealing & API routes
└── requirements.txt
```
