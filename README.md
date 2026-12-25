# WishSky 2027

A New Year 2027 wish-collection web app (inspired by Decor My Tree) where friends drop sealed notes and icons that unlock at **00:00 IST on January 1, 2027**. Built with **FastAPI**, **PostgreSQL (Supabase)**, **Jinja2**, and **Tailwind CSS**, and deployed on **Render**.

## Features

- **Instant Room Creation (No Login):** Pick a name and backdrop theme (`sky-lanterns`, `time-capsule`, or `midnight-wall`) to generate a public share link (`/w/<slug>`) and a private owner link (`/w/<slug>?token=<admin_token>`).
- **Server-Side Time-Lock:** Before `2027-01-01T00:00:00+05:30`, `GET /api/rooms/{slug}` returns only sender nicknames, icon types, and timestamps—withholding message text on the backend so it cannot be viewed early in network requests.
- **Sealed Wishes:** Friends can pick an icon (`lantern`, `star`, `sparkle`, or `heart`), leave a nickname or stay `Anonymous`, and submit wishes up to 500 characters.
- **Owner Moderation:** Owners can remove spam wishes via `DELETE /api/rooms/{slug}/wishes/{wish_id}?token=<admin_token>` using their private link.
- **One-Click Copy & Previews:** Built-in copy buttons for share/owner links and Open Graph metadata for cleaner link previews in WhatsApp and Instagram.
- **Automatic Local Fallback:** Uses Supabase PostgreSQL when `DATABASE_URL` is set, and falls back to a local SQLite file (`wishsky_local.db`) for quick offline development.

## Tech Stack

- **Backend:** Python, FastAPI, Uvicorn, Pydantic, `psycopg[binary]`
- **Database:** PostgreSQL (Supabase) / SQLite (local fallback)
- **Frontend:** Jinja2 templates, Tailwind CSS, vanilla JavaScript
- **Hosting:** Render

## Project Structure

```text
wishsky-2027/
├── templates/
│   ├── index.html       # Room creator & copyable links
│   └── room.html        # Countdown, wish sky, submission form & owner delete
├── static/
├── .env                 # Local secrets (ignored by Git)
├── .gitignore
├── main.py              # FastAPI app, DB layer & time-locked API routes
└── requirements.txt
