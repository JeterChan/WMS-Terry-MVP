# Test plan: ticket #10「學習證據與匯出」 (spec #1)

Independent verification of branch `feat/10-evidence-export` (implementation commits f50ff06, c124280, 9a9a0bc, b2c1264, 734b29e). U = Unit (service-level on in-memory SQLite, HTTP-level via TestClient, ASGI/pool-level on a SQLite file, race tests with one session per thread), E = E2E (real uvicorn + migrated SQLite file + headless Chromium via Playwright, `pytest -m e2e`).
"Existing" = implementer's tests (`tests/test_svc_evidence.py` 25, `tests/test_web_evidence.py` 31, `tests/e2e/test_ticket10_e2e.py::test_browse_report_with_a_photo_and_download_the_export`); "V" = `tests/verification/test_ticket10_unit.py` (349 cases); "E2E" = the ten verification tests appended to `tests/e2e/test_ticket10_e2e.py`.
Every exported file is checked twice: read back with openpyxl, and as raw XML out of the zip (no `<f>` element in any sheet part; every part must be well-formed XML, tested with expat). Photo files only ever go to pytest `tmp_path` (the E2E server gets `PHOTO_DIR` under `tmp_path`); no xlsx or `photos/` is written into the repository. The real Supabase is never called.
Out of scope for #10 (belong to later tickets): reconciliation and lot tracing pages (#11), README and Render/Supabase set-up (#12), the exchange page (nav link 換貨 is still a dead link).

## 1. Acceptance criteria of #10

| # | Criterion | Case | Type | Expected | Where |
|---|-----------|------|------|----------|-------|
| AC1 | Every logged-in request is recorded (time, method, path, status) | GET page, POST, redirects (303), 404 route, 404 from the service handler, 422, 405, 403 (CSRF and missing Origin), 400, 200 login form, logout; HTTP and service level | U | one row each with the right method, path, status and user, in request order | Existing; V `test_status_codes_of_every_kind_of_request_are_recorded`, `test_the_log_keeps_time_method_path_status_and_user_and_nothing_else` |
| AC1 | A crashing page (500), `HTTPException` 418/503 | extra routes added to the app; the server error still reaches the server | U | rows `500`, `418`, `503` | Existing (500); V |
| AC1 | Static files and photos are excluded, nothing else is | `/static/...` (file, missing, dir, with query), `/photos/<key>`, `/photos`, a served feedback photo; look-alikes `/Static/`, `/PHOTOS/`, `/photo/`, `/statics`, `/photosx/`, `/x/static/y`, `/xphotos` | U + E | excluded exactly for the first group; look-alikes are logged | Existing; V `test_static_files_and_photos_are_excluded_in_every_spelling_but_nothing_else_is`; E2E browsing test (browser loads `htmx.min.js` on every page, opens the photo) |
| AC1 | Only logged-in requests: visitors, forged/broken cookies, revoked cookies, missing users, wrong session version | anonymous GET/POST, failed login by a visitor, cookie `""`/garbage/5,000 chars/forged signature/unsigned JSON, signed cookie for a deleted user / other version / `None` / text id / negative / float / empty payload, cookie of a logged-out user | U | no row, redirect to `/login`, never a 500 | Existing; V (4 parametrised tests) |
| AC1 | The row belongs to the user the cookie was valid for on arrival | logout row carries the user who left; second logout with the old cookie logs nothing; two clerks working alternately | U | user ids match | V |
| AC1 | Only method, path, status, time, user are kept | columns of `activity_log` are exactly those six; query string (`?q=SECRET&token=...`), request body, passwords (also a wrong password typed by a logged-in user), bearer header, cookie value, upload file names, photo keys and photo file names appear nowhere in the table or the exported activity sheet; the middleware source never reads query string, headers or body | U | none of the secrets found | Existing (query/body); V `test_the_log_never_holds_query_strings_bodies_passwords_tokens_or_photo_paths`, `test_the_log_table_has_no_column_...` |
| AC1 | Path is stored as the server saw it, control characters escaped, cut at 500 | `/a%00b%1b%7f%C2%85c`, 4,000 `z`, `/中文` | U | `/a%00b%1B%7F%85c`, 500 characters, `/中文` | Existing; V |
| AC1 | The log never gets in the way of a page | write raises, user lookup raises, session provider for the log raises (pool exhausted), a write that makes the database raise `IntegrityError` and rolls back, `ActivityRepo.log` raising `OSError`; next request still answered and logged; feedback still saved | U | page unchanged (200/404), later requests logged | Existing; V (4 tests) |
| AC1 | The log never exhausts the connection pool | pool of 1 connection, no overflow, 12 simultaneous page/POST/export requests; pool of 5 with serial requests counting checkouts | U | all answered, one row per request, never more than one connection checked out at a time, all returned | Existing (pool of 2, 8 threads); V `test_a_pool_of_one_connection_...`, `test_one_request_never_holds_two_connections_at_once` |
| AC1 | Time is real | row time within the test's start/end window, ids and times non-decreasing in request order | U + E | as stated | V; E2E browsing test (window and UTC + 8 h) |
| AC2 | The form keeps screen, text, optional photo and reporter | screen/text/user stored, photo key stored, redirect shows 已收到 and a link back to the screen | U + E | one `feedback` row | Existing; V; E2E journey and report test |
| AC2 | Text 1..1000 characters | 1000 CJK accepted, 1001 refused (400, what was typed kept, message names 1000); trimmed before counting; CRLF counts as one; 501 lines refused; blank, spaces, tab, NBSP, ideographic space, U+0085, missing field refused | U + E | boundary exact; browser `maxlength=1000` and `required` | Existing; V; E2E form test |
| AC2 | No control characters | every C0 (except tab, LF, CR) and every DEL/C1 character, over HTTP and in the service; NUL in a multipart field; tab becomes a space; CR/CRLF become LF | U | `InvalidInput` / 400, nothing stored | V (62 cases) |
| AC2 | Screen must be an internal path | 31 refused values: empty, relative, `//host`, `///`, ` //host`, ideographic-space-led, backslash forms, `http(s):`, `javascript:` in mixed case, `data:`, `vbscript:`, `mailto:`, `file:`, control characters, 300 and 5,000 characters; 13 accepted values incl. query, Chinese, spaces, `/%2F%2Fevil`, `/@evil`, `/.//evil`, `/javascript:`, `/?next=http://evil` | U | refused with the form falling back to `/`; accepted ones redirect to `/feedback?sent=1&screen=...` with no host and the parsed `screen` equal to what was sent | V |
| AC2 | No open redirect, no script URL | every `href` on the refusal and thank-you pages starts with `/`; a hostile but legal path (`/"><img onerror>`) is escaped in the hidden input, `<code>`, links; text with `</textarea><script>` is escaped on re-render | U + E | no markup produced; in the browser no image/script element and no dialog | V; E2E report test |
| AC2 | Optional single photo through the #9 checks | HTML/SVG/GIF/BMP/PDF/EXE/ZIP/short magic/empty/WAV-in-RIFF under four names and types; a real PNG named `../../../etc/passwd\0.html` gets a server-made key; two, three, six photos refused; good + bad refused together; file under another field name never stored; exactly 10 MB taken, +1 byte 413; polyglot served as image with `nosniff`, `private, no-store`; anonymous and wrong-extension keys refused | U + E | refused: 400/413 and no file on disk; accepted: key `[0-9a-f]{32}.ext` | Existing; V; E2E (non-image refused in the browser, photo opened by the browser) |
| AC2 | Malformed requests | JSON, `text/plain`, bare or empty-boundary multipart, empty body, truncated part, garbage, duplicate fields, 50 fields, 200 KB text, a field without `=`, no content type | U | 400/413/415/422, never 500, nothing stored | V (12 cases) |
| AC2 | Login and CSRF | foreign Origin, `null`, look-alike host, other port, other scheme, no Origin and no Referer, foreign Referer: 403; same-origin Referer accepted; anonymous GET/POST (also with a photo) go to `/login` | U | as stated | Existing; V |
| AC2 | The screen is filled in by the button | every working page; query kept; refusal pages; the form page itself | U + E | screen equals the page (path and query) | V; E2E |
| AC2 | Button at the bottom right of every screen | position `fixed`, inside 60 px of the viewport corner on desktop, still inside the viewport after scrolling a 4,000 px page on a 375 x 640 phone viewport | E | as stated | E2E |
| AC2 | Button on a 404 screen | `/warehouses/沒有這個倉`, `/returns/999999`, `/no-such-page` as a logged-in clerk | U + E | button present | V; E2E (fail, see defect 3) |
| AC3 | File name `poc-export-YYYYMMDD.xlsx`, date in Taipei | `export_filename` at 15:59:59.999999 / 16:00:00 UTC, year end, 29 Feb 2028, 1 March 2027, July (no DST), other offsets (+8, -5, +9); response `Content-Disposition` has `filename="..."` and `filename*=UTF-8''...` that agree, parsed with the stdlib header parser; `no-store`, `nosniff`, content type and length | U + E | exact names; browser's `suggested_filename` matches `\d{8}` and the Taipei date | Existing; V; E2E |
| AC3 | Eight sheets in fixed order with fixed headers | literal header lists per sheet; a username column after every user-id column; headers are plain text; empty database gives eight header-only sheets; export of the same database twice gives the same cells | U + E | `movements, documents, document_lines, items, gtin_bindings, photos, activity_log, feedback` | Existing; V; E2E |
| AC3 | Rows complete and ordered | oldest first by primary key (items by code); 20,000 movements, 30,000 log rows, 5,000 items and 2,000 feedback of 1,000 characters exported completely in < 60 s (read back in streaming mode); tracemalloc peak for 40,000 rows far below 400 MB | U | counts exact, first row correct | V |
| AC3 | Times in Asia/Taipei | all eight time columns (`created_at` of movements, documents, document_lines and photos; `submitted_at`; `bound_at`; `at` of log and feedback) at six UTC edges (day end, day start, year end, leap day, summer, noon), stored naive (SQLite) and aware (Postgres); an aware time in other zones is converted not relabelled; microseconds kept to the millisecond; dates (`mfg_date`, `exp_date`) are not shifted; cell number format is a date format | U + E | Taipei wall time | Existing; V; E2E (sheet value = stored UTC + 8 h, 23:30 on 31 Dec) |
| AC3 | The researcher's file holds the evidence | feedback entry, browsing, a full loan journey: document `created_at` < scanned lines' `created_at` < `submitted_at`, scan POSTs in order with 1 s gaps, photo row with uploader, movements | U + E | as stated | Existing; V; E2E loan journey |
| AC4 | Tests: operation layer (feedback in the export, all sheets present) and HTTP smoke (browsing logged, feedback sent) | present and green on the implementer's side (checked, not duplicated) | – | – | Existing |

## 2. Security review findings (the brief asks that both be verified closed)

| Finding | How verified | Result |
|---------|--------------|--------|
| **Formula injection** in exported cells | (1) every one of the 36 text cells of the eight sheets (every text column plus every `_username` column, listed by a guard test so a new column cannot be forgotten) is filled with 19 payloads: `=`, `+`, `-`, `@`, leading tab, leading CR, `=HYPERLINK`, `=cmd\|`, `+cmd\|`, `-2+3+cmd\|`, `=DDE(...)`, `@SUM(...)*cmd\|`, multi-line, `\x00=`, `\x01\x02\x1f=`, single `=`/`+`/`-`/`@`; each must come out as `'` + original, and no cell may be a formula; (2) the raw sheet XML must contain no `<f>`; (3) the same payloads typed through the real pages (tray number, lots, unlisted-item reason, feedback text, items import with `=A1`/`+名稱`/`@規格`); (4) usernames that look like formulas in all four user columns; (5) blanks before `=` (space, NBSP, ideographic space, ZWSP, LF) are string cells and not formulas; (6) a 60,000-character formula stays inside the cell limit; (7) negative numbers stay numbers; (8) in the browser a `=cmd\|...` report with markup is exported as text | **Closed.** Observation 1 (blank-led payloads are not prefixed) |
| **Illegal-character DoS** on the export | every XML-illegal C0 character (U+0000-0008, 000B, 000C, 000E-001F) alone and inside values; DEL and C1; lone surrogates cannot be stored (SQLite and psycopg refuse them: tested); 100,000-character values; illegal characters inside a very long value; `_x0041_` escape look-alikes round-trip unchanged; every part of a busy export parsed with expat | **Closed after 1633f31** (first round: closed for C0 only, U+FFFE/U+FFFF were defect 1; section 12 sweeps every Unicode scalar value) |

## 3. Spec #1 user stories

| Story | Case | Type | Expected |
|-------|------|------|----------|
| 3 operator on every row | `created_by_username`, `bound_by_username`, `uploaded_by_username`, `user_id_username` filled for every sheet with a user; unknown id gives an empty name, not an error | U + E | as stated |
| 4 「這裡不符合實際」 on any screen, a sentence or a photo | AC2 cases; button on every logged-in page and refusal page; 404 pages fail | U + E | see AC2, defect 3 |
| 5 every page view and action with time and path | AC1 cases; loan journey shows scans, photo upload and submit in order | U + E | see AC1 |
| 6 one-click xlsx | AC3 cases; the nav link 匯出 downloads in the browser; anonymous and logged-out browsers get the login page and no download | U + E | see AC3 |
| 7 Traditional Chinese, Taiwan time | feedback page `lang="zh-Hant"`, all labels and every refusal message contain CJK; time columns in Taipei; filename date in Taipei | U + E | as stated |
| 1/2 (shared) login needed | `/export`, `/feedback` GET and POST anonymous -> 303 `/login`, no row, no report; revoked or forged cookie likewise | U + E | as stated |
| 51/52 (shared) append-only | `ActivityRepo` has no update/delete/set method, `ExportRepo` only `sheets` and `rows`, no `update(`/`delete(` in either source; exporting changes no table; the export request itself appears in the next export, not in its own file | U | as stated |

## 4. Learning questions the evidence has to serve (共識文件 section 8)

| # | Question | Evidence the export must carry | Case |
|---|----------|--------------------------------|------|
| L1 | Lot checked before or after shipping? | `documents.created_at`, `document_lines.created_at` (scan times), `documents.submitted_at`, activity rows of POST scan/submit, all in Taipei time | V `test_l1_...` and E2E loan journey (ordering with 1 s gaps) |
| L2 | Expiry order when picking? | `movements.exp_date`, `lot`, `document_lines.exp_date` | V `test_l2_l3_l6_...` |
| L3 | How often cross-tray borrowing? | `document_lines.source_tray`, `removed`, `reason`, `movements.from_tray` | V `test_l2_l3_l6_...` |
| L4 | Photos enough? | `documents.needs_physical_check`, `physical_check_reason`, `document_lines.used_qty` | V `test_l4_...` |
| L5 | Replenishment linked to returns? | interview; `documents.loan_id` is exported | V (L4 test checks `loan_id`) |
| L6 | Multi-piece packs? | `document_lines.qty` and POST `.../qty` rows in the activity log | V `test_l2_l3_l6_...` |
| L7 | Tray number on the EC loan? | interview | – |
| L8 | Steps that go back to Excel or paper? | `feedback` (screen, text, user, time, photo key) | V `test_l8_...`, E2E |
| L9 | Mixed manufacturers in one tray, blocked scans? | refused scans appear as 4xx rows in the log | V `test_l9_...` |

## 5. Global Constraints

| Constraint | Case | Type | Expected |
|-----------|------|------|----------|
| Auth on pages | section 3, story 1/2 | U + E | V; E2E |
| Origin/CSRF on POST | `POST /feedback` with 7 foreign/odd Origins, foreign and same-origin Referer; `POST/PUT/PATCH/DELETE /export` -> 405 (same origin) or 403 (foreign); `GET /export` and `GET /export?token=1` work with a foreign Origin (a safe method that changes nothing) | U | V |
| HTML escaping | AC2 row "No open redirect"; feedback text with `<b>`, `<script>`, `</textarea>`; screen with `"><img onerror>`; button href built from a query holding `<script>`; in the browser `<img src=x onerror=...>` and `<script>` in a report produce no element and no dialog | U + E | V; Existing; E2E |
| Traditional Chinese UI | section 3, story 7 | U + E | V |
| Time stored in UTC, shown as Asia/Taipei | AC3 row | U + E | V; E2E |
| Layering | `services/evidence.py` imports no `sqlalchemy` and no repository submodule, calls no query API, public functions take `repos` first; `web/export_routes.py`, `feedback_routes.py`, `activity.py` import only `sqlalchemy.orm.Session` (type), call no `execute/scalars/query/add/flush/commit/delete`, and never reach `repos.<repository>.<method>` | U (AST) | V |
| Movements append-only | `export` and `activity` repositories never touch `Movement` writes; exporting changes no table; the pinned `MovementRepo` API of the earlier tickets still passes | U | V; earlier tests |
| Upload hardening (from #9) | AC2 photo rows; streaming reader reused (truncation, caps, one file) | U + E | V |
| No secrets in exports | no `users` sheet, no display name, no column whose name contains pass/hash/secret/token/session/cookie/salt/version; the raw zip contains no password hash, `scrypt`, session cookie, `SECRET_KEY` or `session_version` for two users; only photo keys (not bytes, not client file names) | U | V |
| Robustness | malformed bodies, hostile cookies, 40,000-character values, 100,000-character cell, 12 simultaneous requests on a 1-connection pool | U | no 500 and no hang |
| Concurrency | pool of 1; two simultaneous identical reports (barrier between check and insert) | U | pool passes; double report fails, defect 2 |
| Tests use in-memory SQLite, no repository mocks | race tests wrap `recent_feedback` only to make two threads meet after the read (behaviour unchanged); other fault injection replaces `log_request`, `ActivityRepo.log` or the log's session provider, never a repository that the page itself needs | – | by construction |

## 6. Browser journeys (E2E, headless Chromium, `tests/e2e/test_ticket10_e2e.py`)

| Test | Steps and checks |
|------|------------------|
| `test_browse_report_with_a_photo_and_download_the_export` (implementer) | items page, button, form screen `/items`, report with markup and `=1+1` plus a drawn PNG, thank-you, download via 匯出, eight sheets, feedback row, no formula cells, activity rows without `/static` or `/photos` |
| `test_the_button_sits_bottom_right_on_every_page_and_opens_the_form_for_that_page` | seven pages: visible, `position: fixed`, within 60 px of the corner, click opens `/feedback?screen=`, hidden field and `<code>` show the path, 取消 returns to that page |
| `test_the_button_stays_bottom_right_after_scrolling_a_long_page_and_on_a_phone_screen` | 375 x 640 viewport, 4,000 px page scrolled 3,000 px: button fully inside the viewport |
| `test_a_report_with_formula_markup_and_a_photo_double_clicked_is_kept_once_and_exported_safely` | `=cmd\|...`, `<img onerror>`, `<script>`, a line break and a PNG, send button double-clicked: one row, one file on disk, no element, no dialog, 回到原畫面 goes back; export shows `'` + text, key equals the file, photo served as `image/png` with the same bytes |
| `test_the_form_in_a_browser_refuses_blank_too_long_and_non_image_reports_in_chinese` | `maxlength=1000`, `required`, no `multiple`; empty held back by the browser (`valueMissing`), spaces refused by the server 「請填寫…」, a 1001st character cannot be typed, an HTML file named `.png` refused with a 照片 message and nothing stored, then a clean 1000-character report is kept |
| `test_browsing_is_logged_in_taiwan_time_without_static_files_photos_or_secrets` | five pages (with query, 404 twice), a report with a photo, the photo opened; in the export the paths and statuses, no `/static` or `/photos`, one username, times inside the test window, ids and times ordered, no secret or key in the log, DB value + 8 h = sheet value |
| `test_the_file_name_and_every_sheet_follow_taiwan_time_not_server_or_browser_time` | a report forced to 15:30 UTC on 31 Dec shows 23:30; file name = Taipei date; literal headers |
| `test_the_export_and_the_report_form_need_a_login_in_a_browser` | anonymous `/export` and `/feedback` land on `/login`; after logout `/export` and Back/Forward never download; no button on the login page |
| `test_a_loan_journey_leaves_ordered_timestamps_log_entries_and_a_photo_row_in_the_export` | master upload, baseline S1 with a first-sight GTIN binding, loan, confirming rescan, new lot, photo upload, button on the loan page (screen = `/loans/<id>`), submit, export: document < scans < submit, POST sequence `scan, scan, photos, submit` all 303 with 1 s gaps, photo row, movements, no `users` sheet |
| `test_a_report_with_an_xml_noncharacter_does_not_make_the_download_unreadable` | report containing U+FFFF, download, open: **fails** (defect 1) |
| `test_a_dead_link_page_still_offers_the_report_button` | `/warehouses/沒有這個倉` (404) as a logged-in clerk: **fails** (defect 3) |

## 7. Defects

**All three were fixed in 1633f31 and re-verified (section 12); open defects: none.** The text below is the first-round record.

Found in the first verification (implementation 734b29e); the failing tests were left in the suite and pass since 1633f31.

1. **Medium - U+FFFE and U+FFFF make the whole workbook unreadable.** `_cell` strips only the characters in openpyxl's `ILLEGAL_CHARACTERS_RE` (C0 controls). U+FFFE and U+FFFF are valid UTF-8 but not allowed in XML 1.0; they are written raw into the sheet part, which is then not well-formed (`openpyxl.load_workbook` raises `ParseError`, expat "invalid token"; Excel will refuse or offer to repair). Reachable by any logged-in user without a script: `POST /feedback` with such a character in the text (passes `has_control_chars`), or simply `GET /%EF%BF%BF` (a 404 whose path is logged; `log_request` only escapes C0/C1). The tables are append-only, so every later export is broken until someone edits the database. Same class as the "illegal-character DoS" the security review flagged, so that finding is closed for C0 only. Tests: `test_the_xml_noncharacters_do_not_make_the_workbook_unreadable[U+FFFE|U+FFFF]`, `test_a_feedback_with_an_xml_noncharacter_cannot_poison_the_researchers_export`, `test_a_visited_path_with_an_xml_noncharacter_cannot_poison_the_researchers_export`, E2E `test_a_report_with_an_xml_noncharacter_does_not_make_the_download_unreadable`. Likely fix: strip `￾￿` in `evidence._cell` (and ideally refuse them in `textutil`/`log_request`).
2. **Low - the double-click guard is not atomic.** `submit_feedback` reads "same report in the last 10 s" and inserts in separate steps; two requests that both read before either commits both insert (and the photo is stored twice). A real double click reaches the server as two requests handled in parallel threads (the route runs `submit_feedback` through `run_in_threadpool`). Test: `test_two_clicks_in_the_same_instant_still_keep_one_report` (barrier right after `recent_feedback`; got 2 rows). The sequential case, the 10-second edge and everything else about the guard pass. Likely fix: re-check after insert, or serialise per user/screen/text.
3. **Low-medium - the 404 screen has no 「這裡不符合實際」 button (and no nav) for a logged-in clerk.** `app/main.py::not_found_page` renders `error.html` with `user: None`, so `base.html` hides both. The issue says the button is on every screen and story 4 says "any screen"; today the nav still links 換貨, 對帳 and 批號查詢 to pages that do not exist yet, so a clerk lands on exactly this screen. Tests: `test_the_button_is_on_the_not_found_screen_a_logged_in_clerk_lands_on`, E2E `test_a_dead_link_page_still_offers_the_report_button`. Likely fix: pass `session_user(request, ...)` to the template in the handler.

## 8. Observations (not asserted as failures)

1. **Payloads that start with a blank are not prefixed** (` =1+1`, NBSP, ideographic space, ZWSP, LF). They are string cells in the xlsx and no spreadsheet evaluates them (checked: `data_type == "s"`, no `<f>`), so this is safe as shipped; only a "save as CSV, reopen" path could change that.
2. **A prefixed `'` also lands on harmless text** such as a lot `-1` or `+886...`; the researcher sees a leading apostrophe. Numbers are unaffected.
3. **The log time is the moment the answer was finished**, not the moment the request arrived (the entry is written after the page releases its connection, by design, to keep one connection per request). For a 10 MB upload that is seconds later; ordering by id equals order of completion. L1 compares seconds-level orderings of scans, so this is fine.
4. **The logged path is the decoded path** (`scope["path"]`): a tray number with an encoded slash (`A%2Fb`) is logged as `/.../A/b`. Query strings are dropped by design, so item searches and `?pending=` states are indistinguishable. A feedback `screen` does keep the query (a search word typed into `/items?q=` reaches the export through the report).
5. **`app/web/activity.py` handled sessions itself** (first round). After 1633f31 the helper lives in `app/auth.py::with_repos` and `web/activity.py` only delegates; the layering AST tests still pass.
6. **The export is built in memory** and returned in one response (the writer streams rows, so memory stays small: peak for 40,000 rows is far below 400 MB by tracemalloc). The 20,000 + 30,000 + 5,000 + 2,000-row case, including inserting the rows and reading the file back, runs in about 7 s here.
7. **Supplementary-plane characters count twice in Excel's 32,767 limit** (UTF-16 code units); `_cell` cuts by code points. Only fields without a tight limit (item names from the EC report) could reach it.
8. **Zero-width space alone counts as text** (`"​".strip()` is not empty); a report of only invisible characters is accepted.
9. **Photos are listed by key only.** The xlsx holds no image bytes; the researcher needs to be logged in to open `/photos/<key>` (and the Supabase signing in prod). A zip of photos next to the workbook may be wanted.
10. **Any logged-in user can download the export** (single-role PoC). It holds every movement and every clerk's name; no password data.
11. **Unrelated, found on the way (ticket #5 area):** a tray number that literally contains `%2F` (for example `A%2Fb`) is resolved a second time by the tray page (`/warehouses/<w>/trays/A%252Fb` shows 出貨盤 `A/b` and no content). Not part of #10 and not tested here.
12. Forged cookies can only be made with the secret; a signed cookie holding a user id beyond 64 bits gave a 500 in `session_user` (first round). Fixed in 1633f31: only an `int` in 1..2^63-1 is looked up, anything else is a visitor (tested with 16 odd ids).
13. The dead nav links 換貨 (`/exchange`), 對帳 (`/reconcile`) and 批號查詢 (`/lots`) answer 404 until their tickets land; each click is a logged 404.

## 9. Questions for the warehouse staff and the researcher

- Is a 10-second window the right size for treating two identical reports as one click? A clerk who deliberately sends the same sentence twice within 10 s on the same screen gets one report.
- Should the export be offered to the clerks at all, or only to the researcher account (it shows every clerk's name and every action)?
- Do you want the photos themselves in a zip beside the xlsx, or is the key plus logged-in browsing enough?
- Is knowing the page path enough for L1/L6 (for example "qty edit" rows show only `.../lines/<id>/qty`), or should the log carry the document number (`OUT-0003`) so rows can be filtered without joining ids?
- Should a 404 screen carry the report button and the nav (see defect 3), given that three nav links lead there today?

## 10. Notes

- Reused: fixtures `logged_in_client`, `repos`, `bound_item`, `user_with_password`; helpers `make_tray`, `open_loan`, `post`, `label` (`test_web_loans`), `shipped`, `open_return` (`test_web_returns`), `filedb`, `run_in_threads` (`test_photo_races`); for E2E `_start_server`, `login`, `nav`, `make_tray`, `open_loan`, `scan`, `submit_document`, `upload_master` (`test_ticket06_e2e`) and `draw`, `as_file`, `choose_and_upload`, `watch_dialogs` (`test_ticket09_e2e`).
- `ruff format` reformats `tests/e2e/test_ticket10_e2e.py` (the repository hook), so the implementer's first test shows as re-wrapped in the diff; its content is unchanged.
- Run: `uv run pytest -v` (everything, about 8 minutes), `uv run pytest tests/verification/test_ticket10_unit.py`, `uv run pytest -m e2e tests/e2e/test_ticket10_e2e.py`.
- Browser E2E needs `uv run playwright install chromium`; each E2E test starts its own uvicorn on a free port with a fresh migrated SQLite file and its own photo directory.

## 11. Results of the first round (implementation 734b29e)

- Verification cases: 349 unit (343 pass, 6 fail) and 10 browser (8 pass, 2 fail); with the implementer's own tests, #10 is 416 cases (25 + 31 service/HTTP, 349 V, 11 E2E).
- Whole suite, run twice with `uv run pytest -v`: run 1 `9 failed, 3126 passed, 1 skipped, 2 xfailed` (9 minutes), run 2 `8 failed, 3127 passed, 1 skipped, 2 xfailed`. The 8 failures are the same in both runs and are exactly the tests of defects 1-3: `test_the_xml_noncharacters_do_not_make_the_workbook_unreadable[U+FFFE]`, `[U+FFFF]`, `test_a_feedback_with_an_xml_noncharacter_cannot_poison_the_researchers_export`, `test_a_visited_path_with_an_xml_noncharacter_cannot_poison_the_researchers_export`, `test_two_clicks_in_the_same_instant_still_keep_one_report`, `test_the_button_is_on_the_not_found_screen_a_logged_in_clerk_lands_on`, and the E2E `test_a_report_with_an_xml_noncharacter_does_not_make_the_download_unreadable` and `test_a_dead_link_page_still_offers_the_report_button`.
- Run 1 had one more failure, an earlier ticket's browser test (`tests/e2e/test_ticket07_e2e.py::test_remove_this_piece_with_each_reason_then_rescan_one`): a 30 s timeout waiting for the navigation after clicking 期初. It did not recur: 3 isolated reruns passed, run 2 passed, and a stress script (4 clients x 40 rounds of five pages plus a report against a live uvicorn and a SQLite file, 960 requests) had a slowest request of 52 ms. Treated as an environment hiccup (cold start under load), not a #10 regression; if it shows again, look at the activity middleware's extra read/write on a file database first.
- The first full-suite baseline before adding any verification test (implementation only): `2776 passed, 1 skipped, 2 xfailed`.

## 12. Re-verification after 1633f31

Changes under test: `_cell` strips every XML 1.0-illegal character (C0 except tab/LF/CR, lone surrogates, U+FFFE/U+FFFF); report text and screen refuse them; `log_request` percent-encodes them; `submit_feedback` re-checks the 10-second window under a user-row lock (`UserRepo.lock`), the loser rolls back and removes its own photo; 404 pages (the service `NotFound` and plain Starlette 404s) look the user up with `auth.optional_user` and render the Chinese 404 screen; `session_user` treats ids outside `int` 1..2^63-1 as visitors.

- The 8 failing tests of the first round pass without any change to them.
- 116 further unit cases (now 465 in `test_ticket10_unit.py`), grouped:

| Probe | Cases | Result |
|-------|-------|--------|
| Other non-characters: U+FDD0-U+FDEF (32) and the last two code points of planes 1-16 (32) as a cell value: file is well-formed XML (expat) and reads back with openpyxl; four of them also typed into a report | 68 | pass. They are legal in XML 1.0 (only U+FFFE/U+FFFF are not) and are kept as typed; the same characters in a report are accepted and the export stays valid |
| Every Unicode scalar value (1,112,063, in 2,000-character pieces) through the export: well-formed, and every legal character reads back unchanged, every illegal one dropped | 1 | pass |
| U+FFFE/U+FFFF, NUL, C0 controls in a report's text or screen | 7 | refused 400, nothing stored |
| Log path with U+FFFE/U+FFFF and lone surrogates | 2 | `%EF%BF%BE`, `%EF%BF%BF`, `%ED%A0%80`; method stripped; export well-formed; a real `GET /%EF%BF%BE-%EF%BF%BF` is logged encoded |
| Dedupe under parallel clicks (file database, a barrier makes all callers finish the first look before any takes the lock): 2, 3, 6 clicks with a photo | 3 | one report, the photo directory holds exactly the winner's file, every caller gets the same report |
| Three clicks, same report | 1 | one id for all three |
| Four users x two clicks of the same sentence | 1 | four reports, one per user |
| Ten different reports at once | 1 | all ten kept |
| Six parallel HTTP posts with a photo (six cookies of one account) | 1 | all 303, one report, one file |
| Lock vs document work: 4 reports, 3 scans and a submit of one loan, an export, a page, a logout, all released at the same instant | 1 | all finish in under 40 s, no 500, no "database is locked", the log kept writing |
| 404 for a visitor (`/no-such-page`, `/wp-login.php`, `/a/b/c`, `/static/nope.js`, `/%EF%BF%BFx`): Chinese page, no nav, no button, no link to `/export`; the session provider is called 0 times | 1 | pass |
| 404 for garbage, oversized or unrelated-payload cookies: 0 session lookups; for an unknown account or revoked session: visitor page | 2 | pass |
| 404 for a logged-in clerk (unknown path, service NotFound, unknown warehouse, missing static file, missing photo key, `/exchange`, `/reconcile`, `/lots`): nav and a button pointing at the dead address; query kept; page text escaped; session lookup failing still shows the page; activity row is the clerk's with status 404 | 6 | pass |
| Other statuses unchanged: 405 stays JSON with `Allow`, 422 JSON, 403 `Forbidden`, 303 to `/login`; `HTTPException` 410 and 403 (with its header) unchanged; a hand-raised 404 becomes the Chinese page; POST/PUT to a dead path is 404 not 405; a missing photo is still 404 and anonymous gets 303 | 4 | pass |
| Session ids 0, -1, True, False, 2^63, 2^63-1, 2^64, 2^70, 10^40, "1", "abc", 1.0, 1.5, `[1]`, `{}`, null: visitor on 5 pages and the POST, never a 500, nothing logged or stored; the real account is still recognised | 17 | pass |

- Mutation check: with `UserRepo.lock` replaced by a no-op, 7 of the parallel-click tests fail (including the first round's `test_two_clicks_in_the_same_instant_still_keep_one_report`), so they do exercise the lock.
- Is U+FDD0-style data a problem for Excel? Not by the XML rules (legal characters; the file parses with expat and openpyxl). Excel itself was not run (the app cannot be opened from this sandbox). A file holding all the cases, `noncharacters-export.xlsx` (items named `U+FDD0`, `U+FDEF`, `U+1FFFE`, `U+10FFFF`, `U+FFFE`, `U+FFFF`, `U+0041`), is in the session scratchpad for anyone to open in Excel.
- Lock and deadlock reasoning that the SQLite tests cannot prove: on PostgreSQL `UserRepo.lock` is `UPDATE users SET id = id` on one row, a non-key update, so it takes FOR NO KEY UPDATE and does not block the `FOR KEY SHARE` that feedback and activity-log inserts take on the same user row. Feedback holds nothing but that row between its lock and its commit (the photo is saved before), and no other code takes a user row lock besides logout/login's `session_version` update, so there is no lock cycle with the document row locks. PostgreSQL was not available here to confirm it.
- Whole suite after 1633f31, `uv run pytest -v` run twice: `3257 passed, 1 skipped, 2 xfailed` both times (9 min 34 s and 9 min 33 s), no failures and no flaky earlier-ticket browser test this time. #10 now has 28 + 33 service/HTTP cases of the implementer, 465 V and 11 E2E.
