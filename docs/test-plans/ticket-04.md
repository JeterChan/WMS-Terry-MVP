# Test plan: ticket #4「入庫掃描」 (spec #1)

Independent verification. U = Unit (service-level on in-memory SQLite, HTTP-level via TestClient, or race tests on a migrated SQLite file with one session per thread), E = E2E (real uvicorn + migrated SQLite file + headless Chromium via Playwright, `pytest -m e2e`).
"Existing" = implementer's tests (`tests/test_gs1.py`, `test_svc_scan.py`, `test_svc_inbound.py`, `test_web_inbound.py`); "V" = `tests/verification/test_ticket04_unit.py`; "E2E" = `tests/e2e/test_ticket04_e2e.py`.
The scanner gun is emulated as keyboard wedge: characters typed into the autofocused input, then Enter. The real label `(01)04719886972191(11)260204(10)25M145` is used throughout.

## 1. Acceptance criteria of #4

| # | Criterion | Case | Type | Expected | Where |
|---|-----------|------|------|----------|-------|
| AC1 | GS1 AIs 01/10/11/17/30 parsed | bracketed, raw, with expiry, with qty | U | fields as given | Existing; V |
| AC1 | `]C1` prefix, trailing newline, `\x1d` or not, bracketed with spaces parse identically | 15 variants of the real label; prefix x suffix x format matrix (2 x 6 x 3) gives one `GS1Data`; lot followed by another field needs `\x1d`, bracketed gives the same | U | all equal | Existing; V |
| AC1 | DD=00 is month end | (11)/(17), leap/non-leap February, 2000-02-29, 2099-12 | U | last day | Existing; V |
| AC1 | Unsupported AI or missing GTIN shows an error | 00, 02, 37, 91, 99, raw 91/99; no GTIN; 13/15-digit, non-digit, full-width GTIN; duplicate AI; empty values; bad dates (month 13/00, 30 Feb, 29 Feb non-leap, 5/7 digits, letters); qty 0/-1/1.5/abc/9 digits/empty; truncated fixed fields | U | `GS1Error` with a Chinese message | Existing; V |
| AC1 | Unsupported 3-digit AI in bracket form (`(240)`, `(3103)`, `(421)`) and non-AI bracket text (`(x)`, `(ABC)`, `(1)`) | parse | U | `GS1Error`; today silently dropped, a lot is cut at the next `(` | V `test_bracketed_text_that_is_not_understood_is_refused_not_silently_dropped`, `..._chinese_message[(240)X]` (fixed in d6f3a26) |
| AC1 | Hostile input: 1 MB text, 100k `(`/`\x1d`/`]C1`/spaces/zeros, emoji, bidi controls, Arabic-Indic digits; 12,000 fuzz inputs (random alphabet; mutations of real labels) | parse | U | only `GS1Data` or `GS1Error`, never another exception or a hang; every success has a 14-digit GTIN, positive qty, trimmed non-empty lot | V |
| AC1 | Length cap 200 | exactly 200 ok, 201 / 5,000 / 1,000,000 refused; same through the page | U | 400 with message | V |
| AC1 | No NUL byte reaches storage (Postgres refuses NUL in text) | `\x00` in lot (bracket and raw) and in reason | U | refused or stripped | V `test_a_nul_byte_never_ends_up_in_a_lot`, `test_a_nul_character_in_form_text_...` (fixed in d6f3a26) |
| AC2 | Real label parses to GTIN 04719886972191, lot 25M145, mfg 2026-02-04, no expiry, no qty | all fields asserted; also typed into the browser | U + E | exact | Existing; V; E2E journey |
| AC3 | First sight of unbound GTIN: search master and bind | page shows panel with GTIN and lot, search by code/name, empty result message, bind adds the line, next scan of the same GTIN adds directly with no panel | U + E | line A1001 / 25M145 / 2026-02-04 / qty 1 | Existing; V; E2E journey |
| AC3 | GTIN <-> item one-to-one | same GTIN to other item, same item to other GTIN, same pair twice (idempotent), unrelated pair ok, refused bind leaves old bindings untouched, message names the existing partner, HTTP 409 | U | `GtinConflict` / 409, no half-done binding | Existing; V |
| AC3 | Bind target must be a master item | unknown, empty, wrong case, trailing space, `UNREG-` placeholder; garbage raw | U | `NotFound` / 400, nothing bound | Existing; V |
| AC3 | Bind race: two requests bind the same GTIN (same item, other item, other GTIN for same item) | file DB, both pass the existence checks before either writes; also over HTTP | U | one winner; loser gets `GtinConflict`/409 (or is idempotent), never a 500 | V `test_two_binds_*`, `test_conflicting_concurrent_binds_*` (fixed in d6f3a26) |
| AC4 | Unlisted item needs a reason | reason None, "", spaces, tab, newline; over HTTP incl. browser `required` and whitespace-only; 501 chars refused, 500 ok | U + E | `ReasonRequired` / 400, nothing created (not even the placeholder item) | Existing; V; E2E journey |
| AC4 | Recorded as 未建檔品項 | `UNREG-<GTIN>`, `registered=False`, name 未建檔品項, reason on the line, second unlisted scan reuses the placeholder, page and warehouse content show it | U + E | as stated | Existing; V; E2E journey |
| AC4 | Two first sightings of one unlisted GTIN at once | file DB, overlap on placeholder creation | U | both succeed, one placeholder | V `test_two_first_sightings_*` (fixed in d6f3a26) |
| AC5 | One scan = 1 piece | each scan is its own qty-1 line; a label carrying `(30)12` still adds 1 | U | qty 1 | Existing; V |
| AC5 | Quantity edit >= 1 | 1, 2, 99, 1,000,000 accepted; 0, -1, -100, 1,000,001, 1.5, "3", None, True/False, NaN refused (service); form: " 7 " ok; "0", "-1", "1.5", "1e3", "+5", "", "abc", full-width and Arabic digits, 50 digits, "0x10", "1 2", "1,000" refused; old value kept; browser shows error and keeps 5 | U + E | 303 / 400 | Existing; V; E2E journey |
| AC5 | Delete draft line | middle line, last remaining line (document becomes unsubmittable), second delete is 404, foreign/unknown line 404, deleted line never reaches stock | U + E | as stated | Existing; V; E2E journey |
| AC6 | Non-paired company warehouse: notice shown and recorded | both suppliers; flag persists after reload; explicit selection of the paired warehouse is not an override; browser shows notice incl. paired name | U + E | `pairing_overridden`; notice text | Existing; V; E2E |
| AC6 | Invalid warehouse choices | hospital/consumed/opening/unknown/empty as supplier; supplier/hospital/virtual as company | U | `InvalidInput` / 400; no number consumed | V |
| AC7 | Numbering `IN-0001` upward | 12 documents alternating suppliers; list newest first; continues after submit; failed creates burn no number | U | `IN-0001`..`IN-0012` | Existing; V |
| AC7 | Numbering under concurrency | two creates overlapping the count read; 8 simultaneous HTTP creates | U | distinct numbers, no 500 | V `test_two_overlapping_creates_*`, `test_eight_simultaneous_creates_*` (fixed in d6f3a26; was 4 of 8 requests 500) |
| AC7 | Submitted document is locked | add / unregistered add / set qty / delete / submit refused with `AlreadySubmitted` / 409 + Chinese message; ledger and lines unchanged; refused unregistered add creates no placeholder; submitted page has no forms or scan input; stale browser tabs refused for submit, qty edit, delete; replayed scan POST 409 | U + E | locked | Existing; V; E2E journey |
| AC7 | Double submit gives no duplicate movements | submit 5 more times sequentially; 3 more over HTTP; browser double-click; Back button + reload; 6 simultaneous HTTP submits; two service calls holding stale draft copies | U + E | stock = single submit; exactly one 303, rest 409; ledger rows unchanged | Existing; V; E2E |
| AC8 | Company warehouse content per item and lot | lots of one item as separate rows with dates; same lot over several scans/documents summed; lot-less line apart from numbered lots; item name shown; per-warehouse isolation (override puts stock in the chosen warehouse); browser table rows exact | U + E | e.g. `A1001 / 25M145 / 6`, `A1001 / LOT2 / 1` | Existing; V; E2E journey |
| AC8 | Content page only for company warehouses | supplier, hospital, 已使用, 期初, unknown, empty, NUL, 5,000-char name -> 404 (never 500); index lists only the two company warehouses | U | 404 | Existing; V |
| AC9 | Negative balances allowed | supplier side after inbound (-N); company warehouse driven negative by a hand-posted movement, shown red; further inbound on top works; nothing blocks | U | negative `qty` returned, no error | Existing; V |
| AC9 | Quantities in the ledger are positive | `post` with 0 / -3 | U | `ValueError`, nothing written | V |
| AC10 | Tests present: GS1 table, service layer, HTTP smoke incl. binding | n/a | – | present and green on the implementer's side (checked, not duplicated) | Existing |

## 2. Spec #1 user stories

| Story | Case | Type | Expected |
|-------|------|------|----------|
| 11 scan gives GTIN, lot, mfg/expiry | AC1/AC2 cases; browser scans | U + E | fields in table |
| 12 prefix / newline / separator variants | AC1 variant matrix; page accepts `]C1...\r\n`; browser types `]C1` raw and spaced bracket forms | U + E | same line each time |
| 13 manual paste / typed bracket format | bracket and spaced bracket via the same input; `\n`-separated fields | U + E | parsed |
| 14 bind on first scan, recognised afterwards | AC3 cases | U + E | no panel the second time |
| 15 GTIN/item one-to-one | AC3 cases | U | conflict refused |
| 16 unlisted item needs reason | AC4 cases | U + E | see AC4 |
| 17 one scan = 1, quantity editable | AC5 cases | U + E | see AC5 |
| 18 quantities positive integers | AC5 + ledger positivity | U | see AC5/AC9 |
| 20 supplier warehouse selected -> paired company warehouse | both suppliers, default and explicit choice; browser select shows "自動帶出配對倉庫" | U + E | `to_wh` = pair |
| 21 override with notice and record | AC6 | U + E | flag + notice |
| 22 scan item by item, submit once | nothing in stock before submit, everything after; browser checks warehouse is empty before submit and filled after | U + E | as stated |
| 25 edit/delete drafts, locked after submit | AC5, AC7 | U + E | as stated |
| 26 double click / network resend does not submit twice | AC7 double submit incl. concurrent | U + E | single stock |
| 51 negative sums allowed, no blocking | AC9 | U | as stated |
| 52 correction by reversing movement, not editing | ledger only appends (below); `inventory.reverse` does not exist yet (story belongs to a later ticket) so that one test is skipped | U | see 3 |
| 3 (shared) operator recorded | each movement stores `document_id` and `created_by`; document stores `created_by` | U | ids match |
| 7 (shared) Chinese UI | `<html lang="zh-Hant">` on all four pages, nav entry 入庫, every error message from the services/parser contains CJK, headings and labels in browser | U + E | as stated |
| 1/2 (shared) login needed | every inbound/warehouse GET and POST anonymous -> 303 `/login` and nothing created; logged-out session loses access; in the browser too | U + E | as stated |

## 3. Global Constraints

| Constraint | Case | Type | Expected |
|-----------|------|------|----------|
| Movements append-only (ADR 0001) | `MovementRepo` public methods are exactly `add_many`, `get`, `sums`; no name containing update/delete/remove/edit/...; AST: no `update(Movement)`/`delete(Movement)`/`.delete(<movement>)` anywhere in `app/`; inventory service has no edit/delete function; after later submits and refused edits the earlier ledger rows are identical tuple for tuple and only new rows are appended; `inventory.reverse` (if present) appends | U | V |
| Layering | `app/gs1.py` imports nothing from app/sqlalchemy/fastapi; services `documents`, `inventory`, `catalog` import no `sqlalchemy` or repository submodules and never touch `.session/.execute/.scalars/.query`; every public service function takes `repos` first (pure helpers `parse_qty`, `check_qty`, `parse_ec_report` excepted); `inbound_routes.py` and `warehouse_routes.py` never reach `repos.<repo>` or use the session directly | U (AST) | V |
| Auth on pages | see section 2 | U + E | V; E2E |
| Origin/CSRF on POST | all 7 POST routes with 7 foreign/`null`/lookalike/port/scheme/foreign-with-good-Referer/foreign-Referer variants -> 403 and nothing created or bound; no Origin and no Referer -> 403; same-origin Referer fallback -> 303; browser cross-site POST refused | U + E | V; E2E |
| Traditional Chinese UI | see section 2 | U + E | V; E2E |
| HTML escaping | payload `"><img src=x onerror=...><script>` in scan lot (bind panel hidden inputs, GET `pending=`, lines table, warehouse page), in reason (lines table and re-rendered form after a refusal), in master item name/spec (bind results, lines, warehouse page), in `q`, in unknown warehouse name (404 page); browser: no `img[src=x]`, no `main script`, no dialog, title unchanged | U + E | V; E2E |
| Robustness | scan text 0 / 201 / 1 MB; missing form fields; JSON or binary bodies; document ids 0, -1, abc, 1.5, 99999999999999999999, unknown; line ids likewise; huge `q` / `pending` query strings; two quick creates; 12,000 parser fuzz cases | U | no 500 (see defects for those that do) |
| Concurrency | simultaneous submits (6 clients), simultaneous scans into one document (4 devices x 5), simultaneous creates (8), overlapping binds, overlapping unlisted placeholder creation | U | one winner / no lost lines / no 500 |
| Tests use in-memory SQLite where possible, no repository mocks | race tests only wrap a repository method to make two threads meet after a read (no behaviour replaced); E2E uses a fresh SQLite file per test | – | by construction |

## 4. E2E journey (real Chromium, `tests/e2e/test_ticket04_e2e.py`)

1. Log in, upload the real EC fixture on 品項, open 入庫 from the nav; select options 冠亞倉/天誠倉 and 自動帶出配對倉庫/冠亞暫存倉/天誠寄存倉, no documents yet.
2. Create: `IN-0001 草稿`, `冠亞倉 → 冠亞暫存倉`, no notice, scan input focused.
3. Typed garbage -> 「無法辨識條碼格式」; typed real label -> bind panel (GTIN, lot shown, nothing added); search with no hit, then with 「脊椎」 -> bind A1001 -> row `A1001 / 脊椎椎弓根螺釘 / 25M145 / 2026-02-04`, qty 1, input focused again.
4. `]C1`+raw scan, spaced bracket scan with expiry, a LOT3 scan -> lines appear without a panel.
5. Unlisted GTIN: empty reason blocked by the browser, whitespace reason refused by the server (「請填寫原因」), real reason -> `UNREG-... / 未建檔品項 / X9`.
6. Edit qty 1 -> 5; 0, -2, 1.5, abc refused with 「數量必須是 1 到…」 and 5 kept; delete the LOT3 row.
7. Three stale tabs opened while still a draft; warehouse page shows 「尚無庫存。」 before submit.
8. Submit: `已送出`, no submit/edit/delete buttons, no scan input; stale tabs: submit, qty edit, delete each give 「單據已送出…」; a replayed scan POST gets 409; line count unchanged.
9. Company warehouse page: rows `25M145 -> 6`, `LOT2 (exp 2030-12-31) -> 1`, `UNREG... X9 -> 1`; 天誠寄存倉 empty.
10. Override: 冠亞倉 + 天誠寄存倉 -> `IN-0002`, notice with 「配對倉庫是「冠亞暫存倉」」, kept after reload and submit; scan of the bound GTIN adds directly; 天誠寄存倉 now holds 25M145 = 1, 冠亞暫存倉 unchanged; document list shows IN-0002 then IN-0001, both 已送出.
11. Separate tests: 天誠倉 default pairing (and explicit pairing without notice, override with notice); double-click submit moves stock once and Back + reload shows the locked page; HTML payload inert in a real browser; anonymous/logged-out redirects; cross-site POST 403.

## 5. Defects

### 5a. First round (commit eccf5b3), all fixed in d6f3a26 and now passing

1. GS1 bracket reader silently dropped unsupported 3-digit AIs and non-AI bracket text and cut lots at `(`. Fixed: bracket text must be fully consumed by supported `(AI)value` groups.
2. Document numbering race (`count + 1`) gave 500s (4 of 8 simultaneous creates). Fixed: `DocumentRepo.add_numbered` retries on a unique clash.
3. Bind race raised `IntegrityError` (500). Fixed: `bind_gtin` is idempotent for the same pair, `GtinConflict` (409) otherwise.
4. Unlisted-placeholder race (500). Fixed in `get_or_create_unregistered`.
5. NUL bytes accepted into lot and reason. Fixed: control characters in values are `GS1Error`, in reasons `InvalidInput`.
6. (Observation promoted) A bind to a submitted document returned 409 but kept the binding. Fixed: `documents.bind_and_add_line` checks the draft lock first.

### 5b. Re-verification (commit d6f3a26)

7. A raw scanner string whose lot contains `(` was refused, because `parse_gs1` chose the bracket reader whenever `"(" in text`. Fixed in 4ae2521: the bracket reader is used only when the text starts with `(` after the optional `]Cx`/`]dx`/`]Qx` prefix and whitespace. Tests `test_a_raw_scanner_lot_with_parentheses_is_still_accepted` (6 params) now pass.

### 5c. Re-verification cases added for d6f3a26

| Case | Type | Expected | Result |
|------|------|----------|--------|
| every C0/C1 control character (U+0000-001F except the trimmed `\x1d`, U+007F-009F) inside a lot, bracket and raw, with and without a following field | U | `GS1Error` with Chinese message | pass |
| whitespace-style characters at the edges of a scan or value (`\x1d`, newline, tab, space, `\x0b`, `\x0c`, `\x1c`, `\x1e`, `\x1f`, `\x85`) | U | trimmed exactly, or a clean refusal | pass |
| control character in GTIN, dates, qty, AI position | U | `GS1Error` only | pass |
| 6,000 fuzz inputs seeded with control characters | U | never crash; no accepted lot contains a control character | pass |
| each control character in a reason (HTTP and service); in supplier/company names; in `item_code`, `qty`, warehouse path, `q`, `pending` | U | 400 / 404 / 200, never 500, nothing stored | pass |
| item search ignores control characters in the query | U | same result as the clean query | pass |
| `bind_and_add_line` on a submitted document | U | `AlreadySubmitted`, no binding, no line | pass |
| bind happy path, conflicts (GTIN taken, item taken), unknown item, garbage scan | U | line added only on success; nothing half-done | pass |
| same pair bound twice from two documents | U | idempotent, both lines added | pass |
| `POST /bind` on a submitted document, over HTTP and from a file-backed second client | U | 409, no binding on either side, no line | pass |
| stale browser tab binds after the other tab submitted | E | error 「單據已送出」, GTIN still unbound; the next scan offers the bind panel again | pass |
| strict bracket reading: junk before the first group, dangling `(`, empty/odd AIs, `( 01 )`, `(a0)` | U | clean `GS1Error` | pass |
| bracket form rejects a lot with `(` | U | `GS1Error` | pass |
| lots without `(` (including `)`) parse identically in both forms | U | equal | pass |
| raw form accepts a lot with `(` | U | lot kept verbatim | pass after 4ae2521 (failed on d6f3a26, defect 7) |
| 3 overlapping creates; 16 simultaneous HTTP creates; document fields intact after a numbering retry | U | distinct numbers, all 303, correct fields | pass |
| racing binds over HTTP: same GTIN to two items; same pair twice; first sightings of one unlisted GTIN | U | one 303 + one 409 with only the winner's line; two 303; one placeholder, two lines | pass |

### 5d. Re-verification of the reader choice (commit 4ae2521), no open defects

| Case | Type | Expected | Result |
|------|------|----------|--------|
| bracket reader after every prefix (none, `]C1`, `]d2`, `]Q3`, `]e0`, prefix + space/newline) and every leading whitespace (space, newline, tab/CRLF, `\x1d`), also between prefix and `(` | U | same data | pass |
| raw reader after the same prefixes and leading whitespace, lot `A(B)C` followed by `\x1d17271231` and CRLF | U | lot kept verbatim, expiry read | pass |
| raw lot that starts or ends with a bracket or consists only of brackets (`)AB`, `)`, `))`, `)(`, `(`, `()`, `AB(`, `(AB`, `A(01)B`, `A(10)B`, `(17)271231`, `A)B(C`, `((())`), as last field, followed by `\x1d` + field, and after a fixed field | U | lot verbatim | pass |
| a raw lot containing `(17)271231` or `(30)5` cannot smuggle an expiry or quantity | U | stays inside the lot, `exp_date`/`qty` None | pass |
| 3,000 random lots over the GS1 character set (with brackets) round-trip through the raw form; where the lot has no `(` the bracket form gives the identical `GS1Data` | U | equal | pass |
| hybrids and misplaced text (`01<GTIN>(10)L1`, `(01)<GTIN>10L1`, `abc(01)...`, doubled prefix, `)(01)...`, `0(01)...`, `x01...`) | U | clean `GS1Error`, or verbatim lot; never a crash or invented field | pass |
| whitespace-only or empty lot in raw and bracket form | U | `GS1Error` | pass |
| a raw lot with brackets through the page: panel shows it, bind, add, submit, warehouse page | U | stock `AB(C)D` and `X)Y(Z` | pass |

## 6. Observations (not asserted as failures)

- (Fixed in d6f3a26) a bind request for a submitted document used to keep the binding.
- Scanning an unbound GTIN on a submitted document returns 200 with no panel and no clear message (the panel is only rendered for drafts).
- An unbound scan renders the panel at `POST /inbound/<id>/scan`; reloading that page re-posts the scan.
- `(30)` quantity is parsed but ignored on the page (always 1 piece, as the AC says); AI 21 is accepted and dropped (implementer test documents it).
- (Fixed in d6f3a26) control characters are now refused. Side effect: a multi-line reason is refused too (a single-line input cannot produce one).
- A bracket-form lot may no longer contain `(`, by design of the strict reader.
- No GTIN check-digit validation; a lot is trimmed; the same lot with different dates is listed as separate rows.
- Every scan is its own draft line (30 scans = 30 rows), by design of "一次掃描算 1 件".
- Quantity cap is 1,000,000 (not in the spec).
- 404 page is rendered without the nav (`user: None`); malformed ids (`/inbound/abc`, ids over 2^31) answer with FastAPI's English JSON 422.
- `inventory.reverse` (story 52, Global Constraints) is not implemented in this ticket; one verification test skips for that reason.
- A scan that arrives while a submit is in flight could in principle be accepted after the status flipped (check-then-write on the in-memory status); not reproducible deterministically, not tested.
- Web modules import `app.models` classes for type hints only.

## 7. Notes

- Race tests make two threads meet right after a repository read (`rendezvous` helper); the 8-simultaneous-creates and 6-simultaneous-submits tests use no instrumentation.
- Browser E2E needs `uv run playwright install chromium`; each E2E test starts its own uvicorn on a free port with a fresh migrated SQLite file.
