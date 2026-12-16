# Test plan: ticket #12「批號追溯與換貨」 (spec #1)

Independent verification of branch `feat/12-trace-exchange` (implementation commits 8e7c252 exchange, 156e698 lot trace and reversal, e0ec07e `trace_lot` re-export; first verification a89ae15 found three defects, fixed in 4b2c9de and re-verified below). U = Unit (service level on in-memory SQLite, HTTP via TestClient, race and migration tests on a migrated SQLite file), E = E2E (real uvicorn + migrated SQLite file + headless Chromium via Playwright, `pytest -m e2e`).
"Existing" = implementer's tests (`tests/test_svc_trace.py`, `tests/test_web_lots.py`, `tests/test_svc_exchange.py`, `tests/test_web_exchange.py`, `tests/test_reverse_races.py`, `tests/e2e/test_ticket12_e2e.py` first three tests). "V" = `tests/verification/test_ticket12_unit.py` (166 cases). "E2E" = the six verification tests appended to `tests/e2e/test_ticket12_e2e.py`.
Nothing is written into the repository by the tests: databases live in pytest `tmp_path`, no xlsx, no `photos/`.
Tests named `test_defect_*` assert what the spec asks for and FAIL while the defect is open (see section 8).

## 1. Acceptance criteria of #12

| # | Criterion | Case | Type | Expected | Where |
|---|-----------|------|------|----------|-------|
| AC1 | The lot page shows every movement of the lot with time, document, from, to, quantity, operator | one lot through inbound, two baselines, loan (prefill removed, loose addition, borrowed from another tray), return with 1 used, exchange: ten movements, document kinds in order, number of the last = EXC-0001 | U | list equals the ledger rows of that lot | V `test_the_trace_follows_a_whole_journey_...`, `..._page_lists_the_same_movements_as_the_service` |
| AC1 | Oldest first, ties stable | `(created_at, id)` sorted; ids ascending | U | exact | V |
| AC1 | Time is Taipei time | a movement stamped 23:30 UTC shows 07:30 next day; in Chromium every time matches `YYYY-MM-DD HH:MM` and is ascending | U + E | exact | V; E2E |
| AC1 | Document is a link to the document | link on OUT-0001 opens the loan page; a movement with no document still renders | U + E | page opens | V; E2E |
| AC1 | From / to include the tray; tray links open that very tray | awkward tray `A%2Fb ?#`: link href is the encoded tray URL, opens the tray in Chromium; the single-encoded cousin `A/b ?#` is a different, empty tray | U + E | exact | Existing; V (18 awkward lot texts with tray `T/1 ?#`); E2E |
| AC1 | Operator shown | display name of the user who posted; reversal shows the reverser, original still shows the original operator | U + E | exact | V (alice reverses bob's) ; E2E |
| AC1 | Current location (warehouse, tray, quantity) | hand-computed after the journey: company loose 1, company tray 1, 已使用 1, 冠亞倉 -1, 期初 -2; sum of all places 0 | U + E | exact | V; E2E (hand-computed table) |
| AC1 | Current location = ledger | equals (a) plain Python replay of every row and (b) the `sums` query of every warehouse and tray, over the journey, after reversing a random half, over six seeded random journeys of inbound / baseline / exchange | U | equal | V (8 cases) |
| AC1 | Supplier, 期初 and 已使用 are included | the 3 places appear with labels （原廠倉） （期初的對沖） （已用掉） | U + E | exact | Existing; V; E2E |
| AC1 | Negative places shown, zero places hidden | 期初 -2 in red; all-zero lot says 「各處加總都是 0」 | U + E | exact | V; E2E |
| AC1 | Same lot under two items | two items, same lot: both listed with their names, reversing one leaves the other | U | exact | V |
| AC1 | Exact match only | `ab12`, `AB12`, prefix, suffix, `%`, `_`, `A%`, full-width twin all miss; zero-width characters typed inside are dropped | U + E | 「找不到」 | V; E2E (upper-case lot misses) |
| AC1 | Awkward lot texts: HTML, `%`, `/`, `#`, `?`, spaces, CJK, full-width, `&amp;`, quotes, backslash, 50 characters | 18 lots: found by encoded query, no raw `<script>`/`<img>`, reverse redirect returns to exactly `/lots?lot=<encoded>`, page still 200 | U + E | exact | V; E2E (`a/b#1?%2F x` in Chromium) |
| AC1 | 400 for control characters, > 50, blank, empty value | NUL, 0x1f, 0x7f, 0x85, U+2028/2029, tab, ideographic space, zero-width only, 51 characters; message names 批號 | U | 400 + Chinese | Existing; V (10 + 2) |
| AC1 | Empty parameter | `/lots?lot=` is a 400 「請輸入批號」; no parameter at all is the 200 landing form (changed in 4b2c9de) | U | exact | V; Existing |
| AC1 | Read-only | SQL spy: only `activity_log` is written while viewing; session not dirty; verb check (`POST/PUT/DELETE /lots` 405) | U | no other write | Existing; V |
| AC1 | Big history | 1,500 movements of one lot render, one reverse form per row | U | 200 | V |
| AC2 | `EXC-0001` onward, own series | inbound documents do not use the series; two company warehouses give EXC-0001, EXC-0002; ten concurrent form posts give EXC-0001..0010 | U | exact | Existing; V; V race |
| AC2 | Moves from the company warehouse's loose stock to the paired supplier warehouse | 冠亞暫存倉 → 冠亞倉, 天誠寄存倉 → 天誠倉; from tray None, to tray None | U + E | exact | Existing; V; E2E |
| AC2 | Only company warehouses accepted | supplier, hospital, 已使用, 期初, unknown, empty, padded, newline, NUL, 250 characters, None; HTTP posts with `<b>x</b>` and 5,000 characters give 400 with the markup escaped | U | InvalidInput / 400 | Existing; V |
| AC2 | Loose stock vs tray | exchanging a lot that exists loose and in a tray: only the loose piece leaves, the tray keeps its piece; a lot only in a tray leaves loose stock at -1 and the tray untouched | U | exact (observation 3) | V |
| AC2 | Draft and submit rules | empty refused, double submit refused, no edits after submit; six simultaneous submits of one draft give one 303 and five 409, one movement; a second submit in HTTP gives 409 | U | exact | Existing; V |
| AC2 | After the exchange the new material goes through inbound | exchange then inbound of the replacement lot: both lots trace correctly | U | exact | V |
| AC2 | Reconcile after an exchange | company figure drops, supplier warehouses never compared | U | `[(CO, 2, 1)]` | V |
| AC2 | Expiry and other-warehouse rules | no expiry check and no other-company check for exchanges | U | allowed (observations 3 and 4) | V |
| AC2 | UI end to end | choose 天誠寄存倉 on 換貨 (option labels 「（退回 天誠倉）」), draft EXC-0001, scan, delete one line, submit, list shows 已送出, lot page shows IN then EXC, 各處加總都是 0, next exchange is EXC-0002 | E | exact | E2E |
| AC3 | A reversal is a movement running the other way, same item, lot, dates, quantity, document, pointing at the original | every movement of the whole journey (inbound, baseline, loan prefill/removal/addition/borrow, return unused/used, exchange) reversed in turn: from/to swapped, balances shift by exactly the quantity | U | exact | V `test_every_movement_...` |
| AC3 | The original is never modified | full snapshot of all columns of all rows before and after four reversals; AST scan of `inventory.reverse` finds no attribute assignment | U | identical | V |
| AC3 | A movement cannot be reversed twice | every journey movement a second time; chain original → R1 → R2 → R3 → R4 (each link once); six simultaneous requests: one 303, five 409; two waves (movement, then its reversal) | U | AlreadyReversed / 409 | Existing; V (3 race runs) |
| AC3 | The database backstop | `add_reversal` of a duplicate returns None; unique index exists on migrated and `create_all` schemas | U | exact | Existing; V |
| AC3 | Invalid ids | 0, -1, huge, `True`, `None`, `"1"`, float, list, dict, object, 999999 | U | NotFound, nothing written | V; Existing HTTP 404/422 |
| AC3 | UI: button per row, stale tab refused | in Chromium: reverse the exchange, history grows to 8 rows, current location gets the loose piece and the 冠亞倉 debt, button gone on that row; a second tab that still shows the button gets 「這筆異動已經沖銷過，不能再沖銷」 and nothing is added; reversing the reversal makes 9 rows and the original picture | E | exact | E2E |
| AC4 | Business-layer tests | trace result and current location, exchange flow, reversal and double reversal | U | present and green | Existing (checked, not duplicated) |
| AC4 | HTTP smoke of the lot page | present and green | U | | Existing; V |

## 2. Effects of a reversal on the other features

| Area | Case | Type | Expected | Where |
|------|------|------|----------|-------|
| Tray contents | reversing the loan puts the tray back in the company warehouse, `/trays` shows it there, a new loan to another hospital is allowed and prefills the restored content | U + E | exact | V; E2E (`/trays` before and after) |
| Tray contents | reversing one loan movement leaves a split tray; the next loan is refused because the other lot is still at the hospital | U | TrayAtHospital naming 林口長庚 | V |
| Loans' prefill | prefill after reversals shows the company tray content | U | exact | V |
| Shortfall (story 33) | a reversed return movement makes the lot a shortfall of the next loan | U | `[(J2, 1)]` | V |
| Reconcile | PoC figure drops after reversing an inbound movement, matches again after reversing the reversal; tray ↔ loose reversal leaves every warehouse total unchanged | U | exact | V |
| Returns | a return started after the loan's movements were reversed must not offer them | U | no lines | V `test_defect_a_return_started...` (D1, fixed in 4b2c9de) |
| Returns | a loan reversed and reversed back is delivered once, not twice | U | return lines equal the hospital tray | V `test_defect_a_loan_whose_movements...` (D2, fixed) |
| Replenishment list | a consumption that was reversed leaves the list | U | J2 not listed | V `test_defect_the_replenishment_list...` (D3, fixed) |
| Partial reversal of a loan | tray of J1, J2, J3 loaned, only J2's movement reversed: return lines J1, J3; used 1 of J1 and submit leaves the hospital tray empty (not negative), J2 and J3 in the company tray | U | exact | V |
| Partial reversal inside one lot | prefill J1 and one borrowed J1 in one loan, the borrowed movement reversed: return line J1 x1 | U | exact | V |
| Partial reversal of consumption | three lots consumed, J2's movement reversed: list = J1, J3 and the J2 piece is back at the hospital; reversing the reversal lists it again, never twice | U + E | exact | V; E2E (replenishment page in Chromium) |
| Property | 8 seeded runs: random loan-movement reversals, random used counts, random reversals of the return's own movements: the replenishment list per lot equals the net 已使用 stock | U | equal | V |
| Fully reversed loan | return has no lines and cannot be submitted (EmptyDocument); in Chromium the return page lists nothing | U + E | exact | V; E2E |
| Reader audit | after nine random reversals over inbound, baseline, loan, return, exchange: `warehouse_item_totals`, `sums` of six warehouses, `trays`, `content` and the trace all equal a plain replay of the rows; shortfall and open-loan list after reversing a whole loan and return | U | equal | V |
| Race: reversal vs return submit | six requests (3 submits + 3 reversals of the loan movement), 4 runs: only 303/409, ledger sums to 0, no movement reversed twice, the return writes 0 or 2 movements (all or nothing) | U | exact | V |
| Race: reversal vs replenishment page / second reversal | 3 runs: one 303, two 409, three 200 pages, list empty at the end | U | exact | V |
| Race: reversal vs return creation | return lines are either the stale snapshot or empty, hospital tray 2 or 0, ledger valid | U | exact | V |
| Stale drafts | see observation 5 and 11 | U | current behaviour | V |
| Draft return made before a reversal | still submittable; ledger equals its rows (hospital -1) | U | observation 5 | V |
| Export | `reverses_id` column present, reversal row points at the original | U | exact | V |

## 3. Who may reverse, CSRF, auth (spec stories 1, 3)

| Constraint | Case | Type | Expected | Where |
|-----------|------|------|----------|-------|
| Login | anonymous `GET /lots`, `/exchange`, `POST /exchange`, `/exchange/1/submit`, `POST /movements/1/reverse` → 303 `/login` | U | exact | Existing; V |
| Stale session | cookie copied before logout cannot reverse | U | 303 `/login`, nothing written | V |
| Roles | no role levels (spec: out of scope): any logged-in user may reverse another's movement; the reversal's operator is the reverser, the original keeps its operator | U | exact | V |
| CSRF | foreign, `null`, other scheme, other port, look-alike host, empty Origin on `POST /movements/{id}/reverse` and `POST /exchange` → 403, nothing written; no Origin → 403; same-origin Referer → 303, foreign Referer → 403 | U | exact | Existing; V |
| Verbs | `GET/PUT/PATCH/DELETE /movements/{id}/reverse` and `POST/PUT/DELETE /lots` → 405 | U | exact | V |
| Bad ids | 0, -1, text, 2^40 → 422; unknown id → 404 | U | exact | Existing |
| Activity log (story 5) | `GET /lots` 200 and the 303 and 409 of two reversals are recorded with method, path, status | U | exact | V |
| No 500 | 19 raw query strings (`lot=a&lot=b`, `lot[]=`, bad UTF-8, `%00`, 20,000 characters, RTL override, CRLF) | U | status < 500 | V |

## 4. Global Constraints

| Constraint | Case | Type | Where |
|-----------|------|------|-------|
| Append-only, reversal entries (ADR 0001, story 52) | `MovementRepo` public methods are exactly the nine expected; the new read methods have no write verbs; `add_reversal` has one `add(` and nothing else; whole file free of update/delete/insert/merge; a reversal inserts a new row only | U | V |
| Layering | `inventory.py` and `documents.py` import no sqlalchemy and never touch `.session`; `lot_routes.py` and `exchange_routes.py` import only `sqlalchemy.orm.Session`, call no `repos.<repo>.` and have no `select(`/`execute(`; service functions take `repos` first; `clean_lot` takes `text` only | U | V |
| Re-export | `reconcile.trace_lot is inventory.trace_lot` (the plan lists it there) | U | V |
| Negative sums not blocked | exchange of a tray-only piece, loan of unstocked lot, reversals driving a tray negative: nothing refused | U | V |
| Quantities positive integers | reversal copies the positive quantity; no negative movement is ever written (replay equals sums) | U | V |
| Traditional Chinese, Taipei time | `lang="zh-Hant"`, headings 批號查詢 / 換貨, 這裡不符合實際 and nav links on both pages; all words in the two new templates are Chinese (no ASCII word of 4+ letters) | U | V |
| Escaping | hostile lot in the search box and every message; 18 awkward lot texts; page is never given a raw `<script>` | U + E | V; E2E |
| Migrations (story 54) | head is `0004`, single head; unique index appears on upgrade and disappears on downgrade, all rows and warehouse seed kept, NULLs repeat freely, a second reversal row is refused by the database; with a duplicate reversal already present the upgrade fails (nothing deleted, index absent) until the duplicate is removed; no schema drift between `Base.metadata` and the migrated database (`compare_metadata`); `create_all` makes the same unique index | U | V (4 cases) |
| Concurrency | six simultaneous reversals × 3 runs, two waves, reversals racing a loan submit of the same tray (no 500, no movement reversed twice, ledger sums to 0), six simultaneous exchange submits, ten simultaneous exchange creations | U | Existing; V (6 cases) |
| Environment | the whole existing suite still passes (3510 passed, 1 xfailed, 1 xpassed before this ticket's verification tests were added) | U + E | full run |

## 5. Spec user stories

| Story | Case | Type |
|-------|------|------|
| 24 exchange of material with less than a year left | AC2 cases (flow, both company warehouses, UI) | U + E |
| 50 type a lot, see the full flow and where it is now | AC1 cases, Chromium history built through the UI | U + E |
| 51 negative sums allowed, not blocking | section 4 | U |
| 52 corrections are a new reversing record, not an edit | AC3 cases, ledger snapshot, AST check, UI | U + E |
| 3 operator on every record | AC1 operator, reversal operator | U + E |
| 7 Traditional Chinese, Taipei time | AC1 time, section 4 | U + E |
| 1, 2 login | section 3 | U |
| 5 every request logged | section 3 | U |

## 6. Review of the implementer's edits to earlier guard tests (156e698, 8e7c252)

| File | Edit | Judgement |
|------|------|-----------|
| tickets 04, 05, 06, 07, 08, 11 | `MovementRepo` public set gains `by_lot`, `reversals_of`, `add_reversal` | Legitimate. The set is still compared exactly and the banned-name loops and source scans (`update(`, `delete(`, `insert(`, `.merge(`) still run and pass; `add_reversal` is an append (one `session.add`, savepoint on conflict). Ticket 12 adds its own checks for the new methods. |
| tickets 07, 08 | migration head `0003` → `0004`, chain asserted | Legitimate; still asserts a single head and every link back to 0001. |
| ticket 10 | `/exchange` and `/lots` removed from the must-be-404 list, replaced by `/exchange/999999` and `/inbound/999999` | Legitimate: both are real pages now. The 404 screen (nav, button) is still guarded by the other entries. |
| ticket 04 | `submit_simple` unsupported kind: `exchange_out` → `loan` | Legitimate: exchange is a supported kind now; a loan is still unsupported there and still raises InvalidInput. The check "an unsupported kind is refused" is preserved. |
| ticket 04 | `clean_lot` added to the "pure functions" list | Legitimate: it takes text only, touches no repository, and the test still demands every other public service function take `repos` first. |
| ticket 04 | previously skipped reverse test (`test_a_correction_is_a_new_reversing_movement_if_a_reverse_operation_exists`) now runs | Correct; it is the story 52 test it was written to become, and it passes. |
| ticket 02 | `test_anonymous_any_nav_target_redirects_to_login` XPASS | That xfail said nav targets of later tickets 404 for anonymous visitors; with `/lots` and `/exchange` live, every nav target redirects. The xfail is non-strict, so the XPASS is harmless and correct; the marker can be removed. |

Edit made after verification (4b2c9de): `test_an_empty_lot_parameter_is_just_the_search_form` (mine) was rewritten to `test_an_empty_lot_parameter_is_a_400_...`; it now asserts `/lots?lot=` is 400 with a Chinese 批號 message and `/lots` without the parameter is the 200 form. Judgement: faithful to the requested rule (an empty value is an input error like blank text, the landing page is still reachable) and nothing was weakened; the implementer also added `""` to its own malformed-lot parametrisation. The `xfail` marker on `test_anonymous_any_nav_target_redirects_to_login` was removed, which is right: it passes (it XPASSed in the first run).

## 7. Notes

- Browser E2E needs `uv run playwright install chromium`; `fresh_server` gives an empty database per test.
- The `%2F` tray claim: verified on a real uvicorn server (`test_the_tray_percent_2f_claim_holds_on_a_real_uvicorn_server`). The lot page's link is `.../trays/A%252Fb%20%3F%23`; the server serves the tray named `A%2Fb ?#` (heading and lot content), while the single-encoded `.../A%2Fb%20%3F%23` is a different, empty tray named `A/b ?#`. A bare FastAPI route under `TestClient` decodes `%252F` straight to `/` (checked with a one-route probe), so the earlier double decode is a TestClient artefact. Chromium also follows the link correctly in the E2E journeys.

## 8. Defects and observations

Defects D1-D3 (found in a89ae15, fixed in 4b2c9de, tests now pass): `returns._shipped` ignored reversals (a reversed loan still offered its lines; a reversed-back loan doubled them) and `returns.replenishment_list` never netted a reversed consumption. The fix nets movements into against out of the hospital tray (and into against out of 已使用) over the document's movements and drops non-positive lines. Re-audit of the other readers of `movements` (grep over app/): the only `by_document` readers are those two; `reconcile`, `inventory.content/tray_content/trays/lot_qty`, `loans.shortfall` (document lines minus ledger tray content), `open_loans` (documents only), the trace and the export read sums or raw rows and need no change; the probes in section 2 confirm it.

No open defects. Observations (asserted as current behaviour, not failures):

1. A reversal carries the original's document id, so the trace shows it under the corrected document. Any new reader that sums a document's movements must net opposite directions (the root cause of D1-D3).
2. `/lots` without the parameter is the landing form, `/lots?lot=` is a 400 (since 4b2c9de).
3. An exchange does not check that the piece is loose stock; a piece held only in a tray leaves loose stock at -1 and the tray keeps its piece. Allowed by "negative sums are not blocked".
4. An exchange has no expiry check (story 24 says "can") and no other-company-warehouse check (the loan has WrongSourceWarehouse).
5. Stale draft return (judged medium-low, not a defect against the acceptance criteria): a draft return made before the loan's movements were reversed keeps its old lines. A loan takes one return only, so the draft cannot be recreated (「此借出單已建立退回單」), and submitting it is accepted and drives the hospital tray to -1 per line. The books stay a valid ledger, the lot page shows it and the submit's movements can themselves be reversed (tested), so it is recoverable. It needs a rare order of events (correct a loan after the return was opened) and the warehouse staff would see the negative on the tray page; a guard in `submit_return` (compare lines with `_shipped`) or a way to discard a draft return would close it.
6. The same snapshot effect for a draft loan: reversing a baseline movement after the loan draft was created lets the loan ship a piece the company tray no longer has (company tray -1).
7. Lot search is exact and case-sensitive. Full-width `ＡＢＣ１` does not match `ABC1`, unlike tray numbers which are NFKC-normalised.
8. Movements without a lot (a scan without AI 10) cannot be found on the lot page, so they cannot be reversed from the UI.
9. The lot page loads each movement's document and operator by lazy loading from the template; 1,500 movements of one lot render without an error.
10. Migration 0004 fails on a database that already holds a duplicate reversal; none can exist before this ticket and the failure deletes nothing.
11. Any logged-in user may reverse any movement; the reversal records the reverser, the original keeps its operator.

Questions for the warehouse staff: should a stale draft return or loan be refused or refreshed after a correction, and how should a clerk throw a draft return away? Is a whole-document reverse needed (a loan of 40 lots is 40 clicks)? Should an exchange warn when the piece is not loose stock or has more than a year left? Do the staff type lots with a Chinese IME (full-width)? Who corrects a movement whose lot was never scanned?
