# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

- Setup / tests: `uv sync`, `uv run pytest -v` (single test: `uv run pytest tests/test_web_auth.py::test_logout_ends_the_session`).
- Migrate: `uv run alembic upgrade head` (URL from `DATABASE_URL`, default `sqlite:///./dev.db`).
- Create an account: `uv run python -m app.auth create-user <username> <display_name>` (asks for the password).
- Run: `uv run uvicorn app.main:app --reload`.

## Architecture

Python 3.12 / FastAPI / Jinja2 + HTMX / SQLAlchemy 2 + Alembic. Layers, outermost first: `app/web/` (routes and templates, call services only) -> `app/services/` (business operations, first argument `repos: Repositories`) -> `app/repositories/` (the only code that runs queries) -> database. Movements are append-only (ADR 0001). Inbound scanning (#4): `app/gs1.py` (pure GS1 parser), `services/catalog.py` (scan resolution, GTIN binding), `services/documents.py` (draft documents/lines, submit), `services/inventory.py` (movement ledger, location content); pages in `web/inbound_routes.py` and `web/warehouse_routes.py`. Photos (#9): `app/photos.py` (`PhotoStore` with `LocalPhotoStore` and `SupabasePhotoStore`, chosen by `PHOTO_BACKEND`; local files go to `PHOTO_DIR`, default `photos/`, git-ignored), `services/photos.py` (magic-byte type check, 10 MB cap, all-or-none attach to a *draft* loan or return under `lock_draft`, max 20 per document), `web/upload.py` (streaming multipart reader that stops at the caps), `web/photo_routes.py` (`GET /photos/{key}` for logged-in users with `nosniff`; the per-kind upload route). Photos are optional and only added while the document is a draft; they stay visible after the submit and the return page shows the loan's photos beside the return's own. Plan: `docs/plans/2026-12-14-lot-tracking-poc.md`.

## Agent skills

### Issue tracker

Issues live in this repo's GitHub Issues (`JeterChan/WMS-Terry-MVP`), managed with `gh`. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.
