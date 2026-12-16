# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project status

The PoC (tickets #2-#12) is built; #13 is the deployment to Render + Supabase, whose repo side (`render.yaml`, `.env.example`, `/healthz`, README) is done. The accounts, the Supabase project and the real deploy are the user's (README, "上線到 Render + Supabase"). README, GLOSSARY and the user-facing screens are Traditional Chinese; code identifiers are English.

## Commands

- Setup: `uv sync`; browsers for the e2e tests (once): `uv run playwright install chromium`.
- All tests: `uv run pytest -v` (about 11 minutes, mostly e2e). Without the browser e2e tests (about 4 minutes): `uv run pytest -m "not e2e" -q`. Only the real-browser / live-server tests: `uv run pytest -m e2e`.
- Single test: `uv run pytest tests/test_web_auth.py::test_logout_ends_the_session`; a file: `uv run pytest tests/test_health.py`.
- Lint: none configured.
- Migrate: `uv run alembic upgrade head` (URL from `DATABASE_URL`, default `sqlite:///./dev.db`). `postgresql://` and `postgres://` addresses are read as psycopg 3 by `Settings`.
- Create an account: `uv run python -m app.auth create-user <username> <display_name>` (asks for the password; on the real database set `DATABASE_URL` for that one command).
- Run: `uv run uvicorn app.main:app --reload`. Settings (all environment variables, `.env` locally) are listed in `.env.example`; keep that file, `render.yaml` and `app/config.py::Settings` in step (`tests/test_deploy_files.py` fails when they drift).
- Deploy: `render.yaml` runs `alembic upgrade head` and then uvicorn with `--proxy-headers --forwarded-allow-ips='*'` (without it the app sees http behind Render's proxy and the CSRF origin check refuses every POST). `GET /healthz` is the open, database-free health check, kept out of the activity log. In `ENV=prod` the app refuses to start with a `SECRET_KEY` under 32 characters or with `PHOTO_BACKEND=local`.

## Architecture

Python 3.12 / FastAPI / Jinja2 + HTMX / SQLAlchemy 2 + Alembic; Supabase Postgres + Storage and Render in production, SQLite in dev and tests.

**Layers and the layering rule** (outermost first): `app/web/` (routes and templates, call services only) -> `app/services/` (business operations, first argument `repos: Repositories`) -> `app/repositories/` (the only code that imports SQLAlchemy queries or runs SQL) -> database. Two independent modules sit beside the services: `app/gs1.py` (pure GS1 barcode parser) and `app/photos.py` (`PhotoStore`: `LocalPhotoStore` / `SupabasePhotoStore`, chosen by `PHOTO_BACKEND`). `app/main.py::create_app(settings)` wires the middlewares (CSRF origin check, activity log, signed session cookie) and the routers.

**Front end**: no build step. `app/static/app.css` styles every page. The loan, inbound and return pages have their own templates and share `app/static/workbench.js`, which posts their forms with `htmx.ajax`, one at a time, and swaps `#lists` plus the out-of-band `#side-status` (a return's used counts swap only the status); the server answers with the same 303-then-page as a plain post, and `?last=<line id>` marks the line a scan touched. The scan form itself is never swapped, so fast scans are not lost. Without JavaScript every form still works. Tests read table rows as bare `<tr>`, so grouping goes on one `<tbody>` per line.

**The movement ledger** (ADR 0001): the database stores no "current quantity". Every move of a lot is an append-only `Movement` (item, lot, qty > 0, from/to warehouse and tray, document, operator, time); the content of any warehouse or tray is the sum of its movements (`services/inventory.py`, `repositories/movements.py`; `MovementRepo` only adds and reads). A mistake is corrected by `inventory.reverse()`, which adds an opposite movement (at most one reversal per movement; readers that sum a document's movements net reversals out). Sums may go negative; reconciliation shows the difference rather than blocking.

**Document: draft to submit** (`services/documents.py`, `web/document_flow.py`): inbound, baseline (期初), exchange, loan and return are documents. A document is a draft that collects scan lines (`DocumentLine`: scanned, prefilled, or manual; lines can still be edited, photos added); `submit` locks the draft and turns the lines into movements in one transaction, and a second submit is refused (no double movements on a double click). After submit nothing is editable. A loan draft can be discarded (status `discarded`, never deleted: numbering counts rows), and its submit is refused (`StaleDraft`) when the prefilled lines no longer match the tray; a return draft is refused likewise when its lines no longer match what the loan shipped, and can be discarded too (the one-return-per-loan index ignores discarded ones). A loan pre-fills from the tray's current content; a return is tied to one loan (one return per loan) and derives the consumption and the replenishment list.

**A tray (出貨盤) is a label, not a location**: a tray number is just `tray_no` on documents and `from_tray`/`to_tray` on movements, attached to a warehouse; the tray's content is the sum of the movements carrying that label in that warehouse (`tray=None` means loose stock, `ANY_TRAY` means the whole warehouse). The 9 locations (7 physical warehouses + the virtual 已使用 and 期初) are fixed in `app/seed.py` and frozen into migration 0001.

**Evidence** (`services/evidence.py`): every request of a logged-in user goes to the activity log (not `/static`, `/photos`, `/healthz`), feedback ("這裡不符合實際") can carry a photo, and `/export` writes every table to one xlsx.

**Tests, three seams** (plan `docs/plans/2026-12-14-lot-tracking-poc.md`): 1) the service layer, mostly (`tests/test_svc_*.py`, in-memory SQLite, no repository mocks); 2) GS1 parsing (`tests/test_gs1.py`); 3) HTTP smoke through `TestClient` (`tests/test_web_*.py`, with `Origin` set so the CSRF check passes). Concurrency cases run on a migrated SQLite file (`tests/test_*_races.py`). `tests/verification/` and `tests/e2e/` hold the independent per-ticket verification and the real-browser tests (`docs/test-plans/ticket-NN.md` explain each). Do not assert movement counts or page layout text. Deployment files are tested as data in `tests/test_deploy_files.py` and `tests/e2e/test_launch_e2e.py`; nothing in the tests talks to Render or Supabase (the Supabase adapter runs on a fake `httpx` transport).

**Modules by feature**: inbound scanning (#4): `services/catalog.py` (scan resolution, GTIN binding), `services/documents.py`, `services/inventory.py`; pages `web/inbound_routes.py`, `web/warehouse_routes.py`. Photos (#9): `services/photos.py` (magic-byte type check, 10 MB cap, all-or-none attach to a *draft* loan or return under `lock_draft`, max 20 per document), `web/upload.py` (streaming multipart reader that stops at the caps), `web/photo_routes.py` (`GET /photos/{key}` for logged-in users, `private, no-store`). Photos are optional and only added while the document is a draft; they stay visible after the submit. Reconciliation (#11): `services/reconcile.py`; lot trace and reversals (#12): `web/lot_routes.py`.

## Agent skills

### Issue tracker

Issues live in this repo's GitHub Issues (`JeterChan/WMS-Terry-MVP`), managed with `gh`. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.
