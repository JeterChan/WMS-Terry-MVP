# Test plan: ticket #2「可登入的骨架」 (spec #1)

Independent verification. U = Unit / HTTP-level via TestClient (pytest), E = E2E (real uvicorn + migrated SQLite file + Chromium via Playwright, `pytest -m e2e`).
"Existing" = implementer's tests under `tests/`; "V" = `tests/verification/test_ticket02_unit.py`; "E2E" = `tests/e2e/test_ticket02_e2e.py`.

## 1. Acceptance criteria

| # | Criterion | Case | Type | Expected | Where |
|---|-----------|------|------|----------|-------|
| AC1 | Empty DB + migration => exactly 9 warehouses | Upgrade on empty SQLite, compare codes | U | exactly 冠亞倉、天誠倉、冠亞暫存倉、天誠寄存倉、林口長庚、台北長庚、基隆長庚、已使用、期初 | Existing `test_migration`; V `test_migration_seeds_exactly_...` |
| AC1 | Kinds & pairing | supplier/company/hospital/consumed/opening; 冠亞倉→冠亞暫存倉, 天誠倉→天誠寄存倉 | U | per-code (kind, paired_with) match | V |
| AC1 | Migration builds full schema | every model table/column exists after upgrade | U | sets equal | V `test_migration_creates_every_model_table_and_column` |
| AC1 | Migration reversible/idempotent, `session_version` server default 0 | upgrade twice, downgrade base, upgrade | U | no error, 9 rows, default 0 | V |
| AC1 | Seed idempotent; count by kind | seed x2 | U | 9 rows; 3 hospital / 2 company / 2 supplier | Existing `test_seed`; V |
| AC1 | Real server runs on migrated DB | E2E fixture runs `alembic upgrade head` then serves | E | login works against it | E2E fixture |
| AC2 | CLI creates account | `create-user` with matching passwords | U | exit 0, can authenticate | Existing `test_auth`; V (real migrated DB via `DATABASE_URL`) |
| AC2 | CLI failure paths | mismatched confirmation; empty password; duplicate username | U | non-zero exit, nothing created | Existing (mismatch); V (empty, duplicate) |
| AC2 | scrypt + salt | hash format `scrypt$n$r$p$salt$digest`, digest recomputable, per-user salt, plaintext absent | U | as stated | Existing; V `test_stored_hash_is_scrypt_...` |
| AC2 | Duplicate username | `create_user` twice | U | `UsernameTaken` | Existing |
| AC3 | Anonymous => login | GET `/` | U | 303 → `/login` | Existing |
| AC3 | Anonymous => login (browser) | open `/` | E | URL `/login`, form visible, no nav | E2E `test_anonymous_visit_...` |
| AC3 | "Any page" | anonymous GET of each nav target | U | never 200 (V passes); redirect to /login for every nav target is XFAIL because pages of later tickets 404 | V (`..._never_gets_page_content...` pass; `..._redirects_to_login` xfail) |
| AC3 | Wrong password stays on login with hint | POST wrong pw | U | 200, form re-rendered, 「帳號或密碼錯誤」, username kept, no session | Existing; V |
| AC3 | Wrong password (browser) | fill wrong pw, submit | E | URL `/login`, `.error` text, home still redirects | E2E `test_wrong_password_...` |
| AC3 | Unknown user indistinguishable | wrong pw vs unknown user | U + E | same status/body, same message | V; E2E |
| AC3 | Missing fields / XSS echo | omit password; username with `<script>` | U | 422 / escaped | V |
| AC4 | Login => home with nav | POST valid creds | U | 200 at `/`, all 11 labels in order, display name | Existing; V |
| AC4 | Nav in browser | login via form | E | URL `/`, nav text/buttons exactly 首頁…登出, greeting | E2E `test_login_shows_home_...` |
| AC4 | Login page has no nav | GET /login | U | no `<nav` | V |
| AC4 | Logout | POST /logout | U | 303 → /login, `/` redirects after | Existing; V (POST-only, anonymous logout harmless) |
| AC4 | Logout (browser) | click 登出 | E | `/login`, `/` unreachable, back+reload still login | E2E |
| AC4 | No open redirect | `/login?next=...` | U | Location is `/` | V |
| AC5 | Only Repository layer touches DB | AST scan of app/ outside repositories | U | no sqlalchemy query names imported, no `.execute/.scalar/.scalars/.query` | V `test_only_repositories_use_sqlalchemy_query_api` |
| AC5 | Page layer only calls services | AST scan of app/web | U | no `repos.<repo>.…`, no import of `app.repositories.*` submodules | V |
| AC5 | Services take `repos` first | inspect signatures | U | first param is `repos` | V |
| AC5 | Repository skeleton | `Repositories` exposes users, warehouses, commit | U | present | V |
| AC6 | In-memory SQLite fixture | `session`/`repos`/`app`/`client` fixtures | U | used by all tests | `tests/conftest.py` |
| AC6 | Migration test | see AC1 | U | | Existing |
| AC6 | HTTP smoke tests | see AC3/AC4 | U | | Existing |

## 2. Spec #1 user stories relevant to #2

| Story | Case | Type | Expected |
|-------|------|------|----------|
| 1 登入 | login success/failure above | U + E | see AC3/AC4 |
| 2 研究者建立帳號，不需第三方登入 | CLI create-user, local password only | U | AC2 |
| 7 全繁體中文 | `<html lang="zh-Hant">`, labels in Chinese | U + E | V home test; E2E nav labels |
| 19 倉庫固定清單 | seed list | U | AC1 |
| 53/54/55 deployment/migration | alembic upgrade on empty DB; prod secret rule | U | AC1, §3 |
| (out of #2: stories 3-6, 8-52 belong to other tickets) | n/a | | |

## 3. Global Constraints

| Constraint | Case | Type | Expected |
|-----------|------|------|----------|
| `Settings.env` dev/prod | default dev; invalid value rejected; `ENV` env var honoured | U | V |
| prod refuses secret `dev` or <32 chars | 31 chars refused, 32 accepted, default refused, dev allows default, `ENV=prod` w/o `SECRET_KEY` refused | U | Existing `test_app_config`; V (env-var path) |
| Cookie: SameSite=lax, 12h, Secure in prod | inspect `Set-Cookie` dev vs prod(https) | U | `samesite=lax`, `max-age=43200`, `httponly`; `secure` only in prod. V |
| Cookie flags in a real browser | Chromium cookie jar | E | httpOnly true, sameSite Lax |
| session_version revocation | logout bumps version; copied cookie rejected | U | Existing; V (revoke counter, relogin works, old cookie dead, other session of same user revoked, stale-cookie logout harmless — Existing) |
| session_version revocation (live) | copy cookie via browser, logout, replay with httpx; second browser context | E | 303 → /login |
| Forged/tampered/deleted-user cookie | bad signature, other key, user row deleted | U | treated anonymous |
| Cookie holds no secrets | decode session payload | U | no hash/password |
| CSRF Origin/Referer | POST/PUT/PATCH/DELETE without Origin+Referer | U | 403 |
| CSRF matching | other host, other port, other scheme, lookalike host, `null`, empty | U | 403, no session created |
| CSRF Origin precedence / Referer fallback | Origin bad + Referer good; Referer only | U | 403; fallback Existing |
| CSRF cross-origin logout | POST /logout with foreign Origin | U | 403, session stays |
| CSRF safe methods | GET/HEAD/OPTIONS no header | U | not 403 |
| CSRF live | foreign Origin / no headers against uvicorn | E | 403, no Set-Cookie |
| Timing-safe login | unknown user performs one scrypt verify (existing); known+wrong pw performs one; dummy hash has same cost params; compare via `hmac.compare_digest` | U | V |
| MovementRepo append-only | N/A for #2 (no MovementRepo yet) | – | not applicable |
| Tests use SQLite in-memory | conftest | U | Existing |
| htmx vendored & served | GET /static/htmx.min.js, executes in browser | U + E | 200 JS >10KB; `window.htmx` defined |

## 4. Notes
- Known observation (not a #2 defect): nav links (`/inbound`, `/loans`, …) belong to later tickets and currently 404 (also for anonymous users). Tracked by the xfail case above.
- Browser E2E needs `uv run playwright install chromium`.
