# eBay Lister

A local-first tool for turning a pile of photographed second-hand items into reviewed,
AI-drafted eBay listings. **One user, one machine, no auth, no external calls until you
configure them.**

The workflow is *label first*: print a sheet of QR labels, stick one on each item,
photograph the label before the item's detail photos, and let the backend group the
photos deterministically by SKU.

> **Current status: Phase 1 · Step 1 — foundation & skeleton.**
> Schema, migrations, system endpoints and the UI shell are in place. Photo ingestion,
> QR decoding, AI copy generation and eBay publishing are *not* implemented yet
> (Steps 2–6 in `PLAN.md`). Startup performs **zero network I/O**.

## Stack

| Layer | Choice |
|---|---|
| Backend | Python 3.11+, FastAPI, SQLAlchemy 2.0, Alembic, Pydantic v2 / pydantic-settings |
| Database | SQLite in WAL mode, `PRAGMA foreign_keys=ON` on every connection |
| Frontend | Vite + React 18 + TypeScript + Tailwind CSS, React Router |
| Quality gates | pytest, ruff, mypy, `tsc --noEmit`, `vite build` |

## Requirements

- Python **3.11+** (`python3 --version`)
- Node.js **20+** with npm
- macOS or Linux (Windows is untested)

No API keys are needed for Step 1 — the app boots with every key blank.

## Quickstart

```bash
make install                      # backend/.venv + deps, then npm install in frontend/
cp .env.example backend/.env      # optional: the built-in defaults also work
make migrate                      # creates data/db/app.db with all 17 tables + seed rows
make api                          # FastAPI on http://127.0.0.1:8000
make web                          # Vite dev server on http://127.0.0.1:5173 (second terminal)
```

Then open <http://127.0.0.1:5173> — the app redirects to `/review` and the header pill
turns **green** once it can reach the backend.

Useful URLs and checks:

```bash
curl -s http://127.0.0.1:8000/api/v1/health   # {"status":"ok", ...}
open  http://127.0.0.1:8000/docs              # OpenAPI (system routes only)
```

Make targets:

| Target | What it does |
|---|---|
| `make install` | `install-backend` + `install-frontend` |
| `make migrate` | `alembic upgrade head` (idempotent) |
| `make api` | uvicorn with `--reload` on `127.0.0.1:8000` |
| `make web` | Vite dev server on `127.0.0.1:5173` |
| `make test` | backend pytest suite |
| `make lint` / `make typecheck` | ruff + mypy, and `tsc --noEmit` |
| `make build-web` | production frontend build |

## Repository layout

```
backend/            FastAPI app, SQLAlchemy models, Alembic migrations, pytest suite
  app/core/         config, paths, logging, exceptions
  app/db/           engine + pragmas, enums, model registry
  app/models/       all 17 tables (including the Phase 2 ones)
  app/api/v1/       health / config / stats, Phase 2 webhook stubs
  alembic/versions/0001_initial.py
  tests/            isolated temp SQLite DB, schema + API contract tests
frontend/           Vite + React + TS + Tailwind shell
  src/api/          client.ts (typed fetch wrapper), types.ts (schema mirrors)
  src/components/   Layout, SideNav, StatusPill, PageHeader, EmptyState
  src/pages/        ReviewQueue, SkuLabels, Ingestion, Publish, Settings
data/               gitignored runtime data (created on boot / by migrations)
PLAN.md             the agreed build plan (source of truth)
```

## Data directory

Created automatically on startup and by `make migrate` — never commit it:

```
data/
├── inbox/            Syncthing target from the phone (watched in Step 3)
├── processed/        SKU-0001/01.jpg … (+ _unassigned/ for orphans)
├── derived/thumbs/   400px previews for the review UI
├── derived/ai/       1024px copies sent to the vision model (prunable)
├── labels/           generated label sheet PDFs
├── db/app.db         SQLite (+ -wal / -shm)
└── logs/app.log
```

## API surface (Step 1)

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/health` | liveness + SQLite + data-dir health (`200` healthy, `503` degraded) |
| GET | `/api/v1/config` | non-secret config snapshot (marketplace, defaults, feature flags) |
| GET | `/api/v1/stats` | dashboard counters, every product status present and zeroed |
| POST | `/api/v1/ebay/notifications` | **Phase 2 stub** → `501 NOT_IMPLEMENTED` |
| GET | `/api/v1/listings` | **Phase 2 stub** → `501 NOT_IMPLEMENTED` |

All errors share one envelope:

```json
{ "error": { "code": "NOT_FOUND", "message": "Not Found", "details": {} } }
```

## Database

The migrations create all 17 tables — including the Phase 2 ones (`product_listings`,
`ebay_notifications`, `product_status_history`) — and seed the locked defaults into
`app_settings` plus the `SKU` counter row (`prefix='SKU'`, `next_number=1`). Seeding uses
`INSERT OR IGNORE`, so re-running is safe.

```bash
make migrate                                  # apply migrations
make migration m='add widget table'           # autogenerate a new revision
cd backend && .venv/bin/alembic downgrade base   # drop everything (careful)
cd backend && .venv/bin/alembic current          # show the applied revision
```

## Tests and checks

```bash
make test        # pytest -q  (isolated temp SQLite DB, built by the real migration)
make lint        # ruff
make typecheck   # mypy + tsc --noEmit
make build-web   # production build of the frontend
```

The test suite never touches `data/`: `tests/conftest.py` points `DATABASE_URL` and
`DATA_DIR` at a temporary directory before the app is imported, and applies the Alembic
migration to it.

## Phone → inbox setup (Syncthing)

1. Install Syncthing on the machine and on the Pixel; pair the two devices.
2. Share a phone folder **Send Only** → machine folder `data/inbox` **Receive Only**.
3. Point the phone camera/sync folder at that shared folder, so label + item photos land
   in `data/inbox`.

The watcher that consumes `data/inbox` is built in Step 3.

## Shooting workflow — **QR LABEL FIRST**

> **Rule: photograph the QR label FIRST for each product.** A QR-label photo *closes* the
> previous product and *opens* a new one for that SKU; every photo after it belongs to
> that new product until the next QR-label photo appears.

1. Print a label sheet (`/labels`) and stick one QR label on each item **before**
   photographing anything.
2. Put the item with its label on the table and **photograph the QR label first** — it is
   frame #1 of that product.
3. Photograph that item's detail photos (front, back, tags, flaws, measurements…).
4. Move to the **next** item, place it down, and **photograph its QR label first** again,
   then its details.
5. Never start an item's detail photos before its QR label — they would be grouped with
   the previous product.

**If you slip up:** exclude the stray photo in the review UI
(`POST /products/{id}/photos/{photo_id}/exclude`), or re-assign photos that arrived
before the first label from the orphan tray on `/ingest`.

## Limits worth remembering

- ≤ **25** items per eBay bulk call (chunking is automatic).
- ≤ **12** images per listing.
- Listings are **fixed-price, quantity 1** (unique physical items).
- Category comes from the cached category tree; item aspects are fetched on demand.
- `storage_bin` is optional and **local only** — it is never sent to eBay.

## Roadmap

| Step | Scope | Status |
|---|---|---|
| 1 | Foundation: schema, migrations, system endpoints, UI shell | **done** |
| 2 | QR SKU label generator (codes → PDF sheets) | planned |
| 3 | Inbox watcher, ingestion pipeline, thumbnail derivatives | planned |
| 4 | Gemini vision drafting + review queue | planned |
| 5 | R2 image upload + eBay inventory/offer publish (dry-run + live) | planned |
| 6 | Publish progress, per-item error handling, sold-item status | planned |

Phase 2 (webhooks, per-marketplace listing state) is scaffolded in the schema only.

