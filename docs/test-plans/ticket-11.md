# Test plan: ticket #11「對帳」 (spec #1)

Independent verification of branch `feat/11-reconcile` (implementation commits 65a658c, 2b870e1, 56bf153; guard-test edits 2595f11). U = Unit (service-level on in-memory SQLite, HTTP-level via TestClient, race tests on a migrated SQLite file with one session per request), E = E2E (real uvicorn + migrated SQLite file + headless Chromium via Playwright, `pytest -m e2e`).
"Existing" = implementer's tests (`tests/test_svc_reconcile.py`, `tests/test_web_reconcile.py`, `tests/test_reconcile_races.py`, `tests/e2e/test_ticket11_e2e.py::test_upload_an_ec_report_and_read_only_the_differences`); "V" = `tests/verification/test_ticket11_unit.py` (238 cases); "E2E" = the six verification tests appended to `tests/e2e/test_ticket11_e2e.py`.
Every report is built in memory (unit) or in pytest `tmp_path` (E2E): no xlsx or `photos/` is written into the repository. The E2E journeys compare a dump of every table (except `activity_log`, which records each request by design) before and after the uploads, read straight from the SQLite file the server uses.
Out of scope for #11 (belong to later tickets): lot trace page `/lots` (still a 404), README and Render/Supabase set-up, the exchange page (nav link 換貨 is still a dead link).

## 1. Acceptance criteria of #11

| # | Criterion | Case | Type | Expected | Where |
|---|-----------|------|------|----------|-------|
| AC1 | PoC quantity = item's sum over all lots and all trays in that warehouse | loose + tray S1 + tray S2, several lots: sum matches, one less EC is listed with exact numbers | U | `Diff(A1, 冠亞暫存倉, 6, 7)` | Existing; V `test_the_poc_quantity_is_loose_stock_plus_every_tray_minus_what_left` |
| AC1 | Whole journey lands in the right warehouse | inbound, baseline trays, two loans to two hospitals, a return with one piece used, an exchange back to the supplier: company, hospital figures after each step | U | `[]` against hand-computed EC; exchange gives `6 vs 5` | V `test_a_full_journey_...` |
| AC1 | Both company warehouses and all three hospitals | 天誠寄存倉 loose + tray loaned to 基隆長庚; EC off by one at 天誠寄存倉 and 台北長庚 | U | three diffs in tracked order | V `test_the_second_company_warehouse_and_the_other_hospitals_are_each_compared` |
| AC1 | Model check, 6 seeded random journeys (30 steps each of inbound / baseline / loan with borrowed piece / return with random used / exchange; two items) | PoC figures equal (a) the `sums` query summed per item, (b) a plain Python replay of every movement row; an EC report copied from them has no diff; no EC row lists every non-zero cell with EC 0; one perturbed cell gives exactly one diff; the run must have done >= 10 of every operation | U | exact | V `test_the_poc_total_equals_three_independent_ways_over_random_journeys` |
| AC1 | Lot-level offsets cancel inside the warehouse sum | lot X at -1 and lot Y at +1 in the same warehouse | U | no diff (spec: sum over all lots) | V `test_lots_netting_to_zero_...` (see observation 1) |
| AC1 | Negative PoC balance is a difference like any other; a negative EC can equal it | loan of a never-stocked lot: company -1 | U | `0 vs -1`; `-1` matches; `-2 vs -1` | V `test_a_negative_poc_balance_...` |
| AC1 | Removed-from-loan and returned/used pieces | loan with a removed prefilled line (goes loose); return with everything used leaves 0 at the hospital | U | counted where they are | V (2 tests) |
| AC2 | Only unequal pairs, zero vs zero never listed | equal rows, all-zero rows, item with no stock | U + E | `[]` / 「全部一致」 | Existing; V; E2E journey (the agreeing 林口長庚 3 = 3 row is absent) |
| AC2 | Columns 品項編碼, 品項名稱, 倉庫, EC 數量, PoC 數量 in this order, one row per difference, summary 「報表共 N 個品項，M 筆差異。」 | `<th>` texts, row cells, `Diff` dataclass field order | U + E | exact | Existing; V; E2E (`thead th` and rows read in Chromium) |
| AC2 | Name shown: master name wins for items the PoC knows; report name for EC-only; blank stays blank | master name vs a different EC name; EC-only item | U | as stated | V |
| AC2 | Deterministic order: item code (text order, case-sensitive) then 冠亞暫存倉, 天誠寄存倉, 林口長庚, 台北長庚, 基隆長庚 | `A10 < A2 < B < a1`; warehouse order | U | exact list | Existing; V |
| AC2 | 「全部一致」 when nothing differs, no table | matching CSV, xlsx, cp950 CSV | U + E | `.success` text 「報表共 2 個品項，全部一致。」 | Existing; V; E2E journey |
| AC3 | EC has it, PoC does not (known to master / unknown to master) | `B2` 林口長庚 3, `C3` 天誠寄存倉 1 | U + E | listed with PoC 0 | Existing; V; E2E (B2002 row) |
| AC3 | PoC has it, EC does not (item missing from the report altogether; item with EC all zeros) | report without A1; `UNREG-<gtin>` placeholder item scanned in with a reason | U + E | listed with EC 0 and the master/placeholder name | Existing; V; E2E report 2 |
| AC4 | Supplier warehouses (冠亞倉, 天誠倉) and virtual locations (已使用, 期初) are never compared | report carries 999 / -5 / 77 / -2 in those keys; ledger has -1 in 冠亞倉, -1 at 期初, +1 at 已使用; garbage text in those columns | U + E | no row; no error | Existing; V; E2E (冠亞倉 999 and 已使用 8 in report 1 are ignored) |
| AC4 | Only the five tracked warehouses are ever shown | every tracked cell wrong at once | U | exactly the five names | V |
| AC5 | Operation-layer tests: only differences, PoC-only items | present and green (checked, not duplicated) | U | | Existing |
| AC5 | HTTP smoke: upload shows the difference table | present and green; plus the V HTTP cases below | U | | Existing; V |

## 2. Report reading (shared hardened path) as it matters for reconciliation

| Area | Case | Type | Expected | Where |
|------|------|------|----------|-------|
| EC quantity, accepted | `5`, `1,234`, `12,345,678`, ` 7 `, `2.0`, `2.00`, `-3`, `-1,000`, blank, spaces, `007`, `-0`, ±999999999999 | U | whole numbers (blank = 0) | V (15) |
| EC quantity, refused | 37 shapes: letters, `1.5`, `0.5`, `1e3`, `0x10`, `+5`, `NaN`/`inf`/`1e999`, `1_000`, `1 000`, `5%`, `$5`, `(5)`, `=1+1`, `@A1`, full-width `１２`, Arabic-Indic `١٢`, `一二`, full-width comma, 13 digits, `1.`, `.5`, `--5`, `5.0.0`, `N/A`, `-` … | U | `ReportFormatError` 「數量欄位不是數字」, never read as 0 | V (37) |
| EC quantity over HTTP | `abc`, `１２`, `1.5`, `=1+1`, `1e999`, `inf`, 13 digits; hostile `<script>` in a quantity cell | U | 400, message in `.error`, no table, every table unchanged, markup escaped | V |
| EC quantity, xlsx | ints, floats `3.0`, numeric strings, blanks, `-0.0`; refused: 2.5, `True`, `#N/A`, 10**20, 1e15, 1e300, a date cell; formula cell with a cached value reads the cached value | U | as stated | V |
| Errors in untracked columns | garbage in 備註/合計/序號 and every other EC column | U | ignored | V |
| Item codes | blanks around a code (space, tab, NBSP, ideographic space) are trimmed and match; case differences, full-width letters, inner spaces, zero-width space are different items (listed on both sides); numeric xlsx codes have no `.0`; leading zeros kept; blank code skips the row | U | as stated | V |
| Duplicate rows | same item twice sums; two rows can cancel (including via a blank-padded code); first name wins | U | exact | Existing; V |
| Header variants | reordered columns, extra columns before/after, no 規格 column, the real 33-column EC header, title/blank rows above the header (CSV, xlsx), header at row 101 found / row 152 refused, merged title row, merged header cell swallowing the next warehouse (refused naming it), merged data cell, only the active sheet read (wrong active sheet refused), lying `<dimension>` tags | U | as stated | V |
| Warehouse column required | each of the 5 missing in turn (refused naming it); all missing names all five; padded/look-alike headers (`冠亞暫存倉 `, ideographic space, `冠亞暫存仓`, `林口長庚(實際)`, `品項編碼 `) refused rather than read as 0; the item import still accepts reports without warehouse columns | U | 400 and message | Existing; V |
| Encodings | UTF-8 BOM, UTF-8, cp950, CRLF and LF, xlsx all give the same table; UTF-16 and junk bytes refused | U + E | identical tables / 400 | V; E2E (xlsx with title rows, cp950) |
| Empty reports | empty bytes, blank lines, header only, rows whose codes are all blank (with quantities set), xlsx with no rows or no header | U + E | refused 「沒有任何品項」/「品項編碼」, nothing flagged | Existing; V; E2E |
| Control characters | NUL, BEL, ESC, DEL, NEL, VT in code or name: whole report refused (also when the bad row follows a good one); `\x1f` at the edge is trimmed by `strip()` | U + E | 400 「控制字元」, tables unchanged | Existing; V; E2E |

## 3. Upload hardening (Global Constraints)

| Constraint | Case | Type | Expected | Where |
|-----------|------|------|----------|-------|
| 10 MB cap | exactly 10 MiB accepted (padded with filler rows), +1 byte refused 「檔案超過 10 MB 上限」; the service refuses > 10 MB on its own; 11 MB in the browser | U + E | exact boundary | Existing; V; E2E |
| Streaming cut-off and Content-Length lies | declared 99 GB / 60 MB / cap + overhead + 1 refused before reading; declared 200 but 12 MB sent is cut off | U | 400 「10 MB」 | Existing; V |
| Extension / spoofing | `.xlsx` holding CSV, `.csv` holding xlsx, PDF/EXE/`PK` stubs, empty file, `.xls`, `.txt`, no extension, `.csv.exe`, `.csv.php`, `.csv.`; uppercase and path-like names accepted by extension only and never echoed | U + E | 400 with a Chinese message | Existing; V; E2E (`fake.xlsx`, `notes.txt`) |
| Zip bombs | 60 MB uncompressed total; one member over 10 MB with ratio over 100; a < 10 MB sheet of 100,000 rows stopped by the row cap in < 30 s | U | 400 | Existing; V |
| 20,000 rows / 200 columns | 20,000 accepted (< 60 s), 20,001 refused (CSV and xlsx); 200 columns accepted, 201 refused; 20,000 rows differing in all 5 warehouses (100,000 rows of HTML) answered in < 90 s; 2,000 rows / 4,000 diff rows in Chromium | U + E | as stated | Existing; V; E2E |
| defusedxml | XXE with `file:///etc/passwd` refused and not echoed; billion-laughs refused in < 10 s | U | 400 | V |
| Malformed requests never 500 | no body, urlencoded, JSON, `text/plain`, bare/truncated multipart, boundary missing, wrong field name, text field instead of a file | U | 400/422 with the page and form | Existing; V |
| Shared reader, item import unchanged | `/items/import` and `/reconcile` give the same status and message for nine upload-level failures; both routes use the same `read_report_upload`; the old private helpers are gone from `items_routes`; constants unchanged; the item import still creates/updates/refuses as before and does not need warehouse columns; `parse_ec_report(data, filename)` call shape unchanged; the full #3 verification suite still passes | U | equal answers | V; #3 suite |

## 4. Spec #1 user stories

| Story | Case | Type | Expected |
|-------|------|------|----------|
| 48 upload an EC report, compare the 5 warehouses | AC1/AC2 cases; E2E journey: inbound + baselines + loan through the UI, 對帳 from the nav, four report formats | U + E | rows as in §1 |
| 49 only differences, both EC-only and PoC-only | AC3 cases; E2E reports 1 and 2; after a second loan the same report differs in two other places | U + E | |
| 51 negative sums allowed and shown | AC1 negative case; borrowed piece from an empty warehouse | U | listed, operation was never blocked |
| 7 Traditional Chinese | `<html lang="zh-Hant">`, heading, labels and all 8 refusal messages contain Chinese on the page, 400 and 422 pages keep nav and 這裡不符合實際 | U + E | |
| 1/2 login | anonymous GET/POST → 303 `/login` and nothing computed; after logout the old session cannot reconcile | U + E | |
| 3 operator on every record | n/a: reconciliation writes no record | – | |
| 5 every page view recorded | GET 200, POST 200, POST 400 and POST 422 appear in `activity_log` with method, path, status code and no file name or content | U + E | |
| 51/52 append-only | see §5 | U | |

## 5. Global Constraints

| Constraint | Case | Type | Expected | Where |
|-----------|------|------|----------|-------|
| Reconciliation is read-only | dump of every table (except the activity log) before and after: GET, good POST (with an unknown item and a different name/spec for a known one), bad POSTs; an SQL spy on the engine sees no INSERT/UPDATE/DELETE other than into `activity_log` while a SELECT on `movements` does occur; the session has no new/dirty/deleted objects; reconciling twice gives the same answer; in Chromium every table is identical after 7 uploads | U + E | identical | V; E2E |
| `MovementRepo` stays append-only | public methods are exactly `add_many, by_document, get, sums, trays, warehouse_item_totals`; the new method's source has no update/delete/insert/merge/add/flush/commit; the repository file has none either; returns only non-zero sums for the asked warehouses and does not change the session | U | | V (plus tickets 4–8 guards) |
| Layering | `reconcile.py` imports no sqlalchemy/repository module and never touches `.session`; accesses data only via `repos.movements.warehouse_item_totals`; functions take `repos` first; `reconcile_routes.py` makes no `repos.<repo>.` call and only calls `reconcile.reconcile_report`; `report_upload.py` has no data access; the shared #2 scan (only repositories query) covers the new files | U | | V; #2 suite |
| `parse_ec_report` stays pure | signature `(data, filename, require_warehouses=False)`; default off | U | | V; #3 guard |
| Origin/CSRF on POST | foreign, `null`, look-alike host, other port/scheme, missing Origin → 403 and nothing computed; same-origin Referer fallback → 200, foreign Referer → 403; E2E request from another origin 403 | U + E | | Existing; V; E2E |
| Verbs | `PUT`/`PATCH`/`DELETE /reconcile` → 405; `GET /reconcile?file=…` computes nothing | U | | V |
| Output escaping | hostile names and codes (`<script>`, `"><img onerror>`, `</td></tr></table><h1>`, `{{ 7*7 }}`, `{% for %}`, `&amp;`, RTL override): HTML tag set parsed, no img/svg/extra h1/on-handlers, text round-trips; in Chromium no image, no script run, no dialog, `window.__ran` undefined | U + E | | Existing; V; E2E |
| Formula strings stay text | `=HYPERLINK(...)`, `+cmd|...`, `-2+3`, `@SUM(...)`, `=1+1` as names are shown verbatim; no link is created | U + E | | Existing; V; E2E |
| Nav and feedback button | 對帳 link on every page; `/reconcile` is a live page (not the 404 screen) with the button pointing at itself | U + E | | V; E2E |
| Concurrency | four clients reconcile eight times each while four 6-piece inbound documents are submitted: every answer is 200, the PoC figure is a multiple of 6 and never falls; three loans submitted while three clients reconcile ten times: the total over the five warehouses is always 6; ten different uploads at once each get their own table; eight identical uploads give identical pages and write nothing | U | | Existing (one race); V (5) |

## 6. Review of the implementer's edits to earlier guard tests (2595f11)

| File | Edit | Judgement |
|------|------|-----------|
| tickets 04, 05, 06, 07, 08 | `MovementRepo` public set gains `warehouse_item_totals` | Intent kept: the set is still compared exactly, the banned-name loops (update/delete/remove/set/edit/…) and source scans (`update(`, `delete(`, `insert(`, `.merge(`) still run and the new method passes them. Ticket 11 adds its own check that the method is read-only. |
| ticket 03 | `parse_ec_report` parameters become `["data", "filename", "require_warehouses"]` | Intent kept ("pure function: no repos, no I/O"): the exact parameter list is still asserted; a boolean flag adds neither data access nor I/O. |
| ticket 10 | `/reconcile` removed from the must-be-404 list | Correct: the page now exists. The remaining entries (`/lots`, `/exchange`, …) still guard the 404 screen; ticket 11 asserts `/reconcile` is a live page with the nav and the button. |

## 7. Observations (not asserted as failures)

1. The PoC quantity is a per-warehouse sum, so a lot at -1 and another lot at +1 of the same item in the same warehouse show no difference, although lot-level data is wrong. This follows the spec ("該品項在該倉庫所有批號、所有出貨盤的加總"); a lot-level view would need the 批號查詢 page.
2. Item codes are compared exactly (case-sensitive, full-width letters and inner spaces differ); only blanks at both ends are trimmed. A code typed `a1001` in EC would appear as two lines (EC-only `a1001`, PoC-only `A1001`).
3. Only the active sheet of an xlsx is read; if the EC export saves another sheet as active the upload is refused (no header found) rather than answered wrongly.
4. Header cells are matched exactly: a padded header (`冠亞暫存倉 `) is refused with the missing-column message instead of being guessed. If a warehouse header appears twice, the last column wins silently.
5. A formula cell without a cached value (a file written by a program that never calculated it) reads as blank = 0, same as the item import; Excel-saved files carry cached values and are read correctly.
6. Duplicate item rows in the report are summed (decided by the implementer); a per-lot or per-batch EC export would therefore reconcile correctly, one that repeats the same total on several rows would not.
7. A name or code that only has control characters at its edges (`\x1f`, tab) is trimmed by `str.strip()` before the control-character check, so it is accepted; anything inside is refused for the whole report.
8. A CSV cell larger than 128 KB (Python csv field limit) is refused with 「無法讀取 CSV 檔案」; a 20,000-row report whose rows all differ produces a ~100,000-row page (answered in about a second here, 10+ MB of HTML).
9. The compared PoC figure for an item the PoC knows always shows the master name, even when EC uses another; EC-only items show the report's name.
10. `/lots` is still a dead link (404), as it was before this ticket.

## 8. Notes

- Browser E2E needs `uv run playwright install chromium`; `fresh_server` gives an empty database per test so quantities are exact.
- Mutation check done once by hand on a copy of `app/` (not committed): 16 deliberate faults (`!=` to `>`, outflow dropped, empty report allowed, warehouse columns not required, report name wins, suppliers compared, duplicates not summed, parser size cap removed, unescaped name, PoC-only or EC-only dropped, control characters allowed, a write added, tray moves not cancelling, upload caps removed, login removed) were each caught by at least one V test.
