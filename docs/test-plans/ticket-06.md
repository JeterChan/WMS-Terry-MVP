# Test plan: ticket #6「借出（基本）」 (spec #1)

Independent verification of branch `feat/06-loan-basic` (implementation commits 5cefd88, 5dcfb1b, 82f361f; race fix de6c120, re-verified). U = Unit (service-level on in-memory SQLite, HTTP-level via TestClient, or race tests on a migrated SQLite file with one session per thread), E = E2E (real uvicorn + migrated SQLite file + headless Chromium via Playwright, `pytest -m e2e`).
"Existing" = implementer's tests (`tests/test_svc_loans.py`, `test_web_loans.py`, `test_loan_races.py`); "V" = `tests/verification/test_ticket06_unit.py`; "E2E" = `tests/e2e/test_ticket06_e2e.py`.
The scanner gun is emulated as keyboard wedge: characters typed into the autofocused input, then Enter. The real label `(01)04719886972191(11)260204(10)25M145` is used throughout.
Out of scope for #6 (they belong to #7「借出規則」 and later): expiry warning, wrong-source-warehouse refusal, 「移出此件」, cross-tray borrowing, shortfall hint, return and replenishment list. They are not tested here, only that #6 does not break the places they will plug into.

## 1. Acceptance criteria of #6

| # | Criterion | Case | Type | Expected | Where |
|---|-----------|------|------|----------|-------|
| AC1 | 一張借出單只有一個來源公司倉庫、一個目的醫院倉庫、一個出貨盤 | the document carries `from_wh` (company), `to_wh` (hospital), `tray_no` (canonical); every movement it writes goes from that company warehouse to that hospital and the tray tag is only that tray (or none for loose additions); all three hospitals and the second company warehouse work; only the chosen hospital receives | U + E | as stated | V; E2E journey |
| AC1 | 編號 `OUT-0001` 起 | first loan is `OUT-0001`; interleaved with IN/BASE gives `IN-0001, BASE-0001, OUT-0001, IN-0002, OUT-0002, BASE-0002, OUT-0003`; 12 loans give `OUT-0001`..`OUT-0012` (four digits), list newest first; refused openings (hospital, bad tray, bad warehouse) burn no number; 8 simultaneous creates give a gap-free set; 9 simultaneous creates mixing loan, baseline and inbound keep three independent sequences | U + E | as stated | Existing; V; E2E (`OUT-0001`, `OUT-0002` heading) |
| AC1 | warehouse kinds are validated | supplier / hospital / 已使用 / 期初 / unknown / empty / NUL as source; company / 已使用 / 期初 / unknown / empty / NUL as destination; empty, blank, tab, U+2028, 51-char, NUL tray -> 400 + Chinese error, nothing created, no number burned; 50 characters accepted; form values kept after refusal; a tray number is not a warehouse (`InvalidInput` / `NotFound`) | U | V (18 form variants) |
| AC1 | tray number is the canonical form | ` Ｓ１ ` opens as `S1` (NFKC, trimmed); the hospital check uses the same form (`Ｓ１`, ` S1 `, `S​1` refused when `S1` is out) | U | V; Existing |
| AC2 | 開單時依出貨盤目前內容建立帶入行（品項、批號、數量） | prefill lines equal `tray_content(from_wh, tray)` per item+lot: items, lots, quantities and mfg/exp dates; `source="prefill"`, `confirmed_qty=0`; one lot with three date variants gives three lines and ships as three rows with the dates kept; browser table `A1001 / 25M145 / 2026-02-04 / 2 / 帶入 / 0 / 2` and `LOTB / 2030-12-31 / 1 / 帶入 / 0 / 1` | U + E | exact | Existing; V; E2E |
| AC2 | prefill comes from the tray only | not loose stock, not another tray in the same warehouse, not the same tray number in the other company warehouse; zero or negative balances are not prefilled; a tray with only negative content or a never-used tray opens with no lines (empty submit refused, works once something is scanned) | U | V |
| AC2 | prefilled lines are fixed | quantity edit (1, 2, 99) and delete of a prefilled line -> `InvalidInput` / 400; no edit or delete controls in the page (browser: no button or input inside the prefilled rows); added lines can be edited and deleted | U + E | V; E2E |
| AC2 | nothing moves while a draft | the ledger is identical before and after opening, rescanning and adding lines; `/trays` still shows the tray in the company warehouse | U + E | V; E2E |
| AC3 | 重掃與帶入行相同品項＋批號、且尚未全數確認時，只增加確認數，不多加一件 | tray `L1 x2`: first rescan `1/2`, second `2/2`, line count stays 3, no `scan` line; the other prefilled lines are untouched; every prefilled line can be confirmed exactly to its quantity; confirming does not touch loose stock or the ledger; scan of the same lot name on another item, or another lot of the same item, is an addition and confirms nothing; two prefilled lines of one lot (different dates) are confirmed in turn, the third piece is an addition; browser: rescan real label twice -> `1 / 2`, `2 / 2`, still two rows; gun output with `]C1` + `\x1d` confirms `LOTB 1 / 1` | U + E | as stated | Existing; V; E2E |
| AC3 | the third scan of a fully confirmed lot | adds one piece taken from loose stock (`source="scan"`) -> hospital tray has 3 (not a silent drop), loose stock down by one | U | V |
| AC3 | unconfirmed prefill still ships | opening and submitting without scanning anything ships the whole tray (confirmation is a mark, not a gate) | U | V |
| AC3 | concurrent rescans | 5 simultaneous rescans of an `x2` line: confirmed stops at 2, the other 3 become real pieces, no 500 | U | V; Existing |
| AC4 | 掃描帶入行以外的材料時新增一行，送出時從公司倉庫散貨移出 | a new lot of the same item and another item become `source="scan"` lines (`qty 1`, `confirmed_qty 0`, no source tray); two scans of one lot ship two; qty change to 3 ships 3; loose stock untouched before submit and down by exactly the added pieces after; a lot found nowhere is shipped and loose stock goes to -1 (not blocked); browser: `EXTRA1` row with `補入`, quantity input 1, delete button | U + E | as stated | Existing; V; E2E |
| AC4 | binding and unlisted items on a loan | unbound GTIN: 200 + bind panel, nothing added; bind then adds as a new piece (placeholder item is another item, so no confirmation); unlisted item without reason refused and creates nothing, with reason is a `UNREG-` line | U | V; Existing |
| AC5 | 送出後：醫院倉庫的該出貨盤內容＝帶入＋補入 | hospital tray `{L1 2, L2 1, M1 1, L3 1}` after confirm + addition; company tray empty (`content(CO, "S1") == []`); `/trays` lists the tray once, at the hospital (`3 lots / 4 pieces`); browser: three rows incl. `EXTRA1`, 「尚無內容。」 for the company tray, `/trays` row `S-01 林口長庚 3 4`, loose stock row `EXTRA1 = 1` | U + E | as stated | Existing; V; E2E |
| AC5 | movements written on submit | prefill: `(CO, tray) -> (hospital, tray)`; additions: `(CO, None) -> (hospital, tray)`; one movement per line, no `reverses_id`, `created_by` = operator, lots/dates kept, `document_id` = the loan; `submitted_at` set, status `submitted` | U | V |
| AC5 | the prefill is a snapshot (observation) | content added to the company tray after opening is not shipped and stays in the company tray; asserted as current behaviour | U | V (observation) |
| AC6 | 出貨盤目前在某醫院倉庫時拒絕開單，提示「出貨盤 X 目前在 Y」 | exact message `出貨盤 S1 目前在 台北長庚` for each of the three hospitals; same hospital as destination also refused; HTTP 409 with `class="error"`, form kept (`value="S1"`, selected hospital), no document created; canonical-form spellings refused; the same tray number from the other company warehouse refused (a tray number names one physical tray); other trays unaffected (also to the same hospital); a hospital balance of zero or negative does not block (rule is about positive stock); browser: error text exactly `出貨盤 S-01 目前在 林口長庚`, stays on `/loans`, values kept | U + E | as stated | Existing; V; E2E |
| AC6 | a draft opened before the tray left | submitting it raises `TrayAtHospital` / 409 with the same text, stays `draft`, ledger unchanged, lines unchanged; browser: second draft `OUT-0002` refused at submit, still a draft afterwards | U + E | as stated | Existing; V; E2E |
| AC7 | 借出列表顯示尚未退回的借出單 | only submitted loans without a submitted return; drafts are in their own list; newest first; a refused loan never appears; a draft return does not remove a loan, a submitted one does; page shows number, warehouses, tray link (to the hospital tray page), submitted time in Taiwan time (`UTC + 8`); browser: one open row `OUT-0001 / 冠亞暫存倉 / 林口長庚 / S-01 / yyyy-mm-dd hh:mm`, draft row `OUT-0002`, tray link opens the hospital tray page | U + E | as stated | Existing; V; E2E |
| AC8 | 重複送出被拒絕 | five more service submits (`AlreadySubmitted`), three more over HTTP (409 + 「單據已送出」), ledger identical before and after; refused submit of another draft changes nothing; locked against scan (confirm and add), qty edit, delete; browser: stale tab submit -> 「單據已送出」, replayed scan POST 409, double-click submit ships once, Back + reload shows the locked page | U + E | as stated | Existing; V; E2E |
| AC8 | concurrent submits, same loan | 8 simultaneous submit POSTs, 3 rounds: exactly one 303, the rest 409, no 500, one movement of 2 | U | V; Existing |
| AC8 | concurrent submits, two or three loans for one tray (the security fix) | drafts for 林口 / 台北 / 基隆 submitted at the same moment, 5 rounds: exactly one 303, two 409 with 「出貨盤 S1 目前在」, the tray is at exactly one hospital, shipped once, the others stay drafts; 6 simultaneous posts (double submit of each of two drafts): one winner; two different trays together both ship; a submit racing 4 new openings never loses or duplicates stock | U | V; Existing |
| AC9 | tests: service layer and HTTP smoke | n/a | – | present and green on the implementer's side | Existing |

## 2. Spec #1 user stories

| Story | Case | Type | Expected |
|-------|------|------|----------|
| 27 open with a tray number, prefilled | AC1, AC2 | U + E | as AC2 |
| 28 one source company warehouse, one destination hospital | AC1 | U + E | as AC1 |
| 29 scan only what is added | AC4; browser: only one scan for the extra piece | U + E | as AC4 |
| 30 rescan marks 「已確認」, never adds | AC3 | U + E | as AC3 |
| 37 tray at a hospital: no new loan, shows which | AC6 | U + E | as AC6 |
| 22/25/26 (shared flow) edit before submit, locked afterwards, double click | AC4, AC8 | U + E | as stated |
| 19 fixed warehouse list | form offers exactly the two company warehouses as source and the three hospitals as destination (option texts in the browser too) | U + E | `冠亞暫存倉` / `天誠寄存倉`; `台北長庚`, `基隆長庚`, `林口長庚` |
| 16 unlisted item with a reason | AC4 | U | `ReasonRequired` without reason, `UNREG-` line with one |
| 11-14, 17 (shared scan flow) | gun variants (`]C1`, `\x1d`), bind panel, quantity edit through the same routes | U + E | same behaviour as inbound and baseline |
| 3 operator recorded | document and every movement store `created_by` | U | ids match |
| 7 Chinese UI, Taiwan time | `<html lang="zh-Hant">` on `/loans`, loan page, hospital tray page; nav 借出; every refusal message (400 and 409) contains CJK; list time = `submitted_at + 8h` | U + E | as stated |
| 1/2 login needed | every loan GET and POST anonymous -> 303 `/login`, nothing created or changed; logged-out session loses access; in the browser too | U + E | as stated |
| 50 (related) where a tray is | after a loan the tray is listed at the hospital only; hospital tray page opens from the loan page (both ways), the loan list, `/trays` and the lookup | U + E | hospital warehouse |
| 51 negative sums allowed | loose stock goes negative for a lot found nowhere; negative company or hospital balance does not block (prefill skips it) | U | as stated |
| 52 correction by reversing movement | `inventory.reverse` is not implemented yet; the loan flow only ever appends | U | see 3 |

## 3. Global Constraints

| Constraint | Case | Type | Expected |
|-----------|------|------|----------|
| Movements append-only (ADR 0001) | `MovementRepo` public methods are still exactly `add_many`, `get`, `sums`, `trays`; no `update(` / `delete(` / `insert(` in the module; opening, submitting, refused submits and refused openings leave earlier rows identical tuple for tuple and only append (3 new rows for a 3-line loan); no `reverses_id` | U | V |
| 出貨盤 is a tag, not a location | the warehouse table is unchanged (9 rows) after a loan; every movement's `from_wh` / `to_wh` is a seeded warehouse; the tray is stored only in `from_tray` / `to_tray`; a tray number is rejected as a warehouse; the hospital tray page and `/trays` read the tag; the new hospital tray page serves only company and hospital warehouses (404 for supplier, 已使用, 期初, unknown), `/warehouses` still lists only the two company warehouses, `/warehouses/林口長庚` is 404 | U | V |
| Layering | `start_loan`, `add_loan_scan`, `submit_loan`, `open_loans`, `draft_loans` take `repos` first; `loans`, `documents`, `inventory` import no `sqlalchemy` or repository submodules and never reach `repos.session`; `loan_routes`, `document_flow`, `tray_routes` never reach `repos.<repo>` or the session | U (AST) | V |
| Auth on pages | see section 2 (9 routes, anonymous and logged out) | U + E | V; E2E |
| Origin/CSRF on POST | all 7 loan POST routes with 7 foreign / `null` / lookalike / port / scheme / foreign-with-good-Referer / foreign-Referer variants -> 403 and nothing created or changed; no Origin and no Referer -> 403; same-origin Referer fallback -> 303; browser cross-site POST refused (evil origin and `null`), nothing created | U + E | V; E2E |
| Traditional Chinese UI | see section 2 | U + E | V; E2E |
| HTML escaping | payload `"><img src=x onerror=...>` as tray number and lot: loan page heading and rows, the 409 message echo, loan list, `/trays` and `?q=` echo, hospital tray page (`?no=`), unlisted-item reason on the loan page; browser: no `img[src=x]`, no `main script`, no dialog, the title is not overwritten, heading shows the literal text | U + E | V; E2E |
| Robustness | loan ids `0`, `-1`, `abc`, `1.5`, `99999999999999999999`, `2147483648`, unknown on GET and all 6 id POST routes; lines of another loan cannot be reached through this loan; odd scan text (empty, blanks, `0`, 201 and 1,000,000 characters, NUL, partial brackets) | U | no 500 |
| Concurrency | see AC1 numbering and AC8; plus the two probes below | U | V |
| Inbound / baseline unchanged | inbound still lands in loose stock with no tray tag (and refuses a tray), baseline still goes only into company warehouses and keeps `BASE-` numbering; `/inbound/<loan>` and `/baseline/<loan>` and `/loans/<inbound or baseline id>` are 404 for GET and all POST routes; `loans.submit_loan` refuses other kinds, `submit_simple` refuses loans; baseline page has no loan columns; `inventory.company_warehouse_content` still company-only; `inventory.tray_content` serves company and hospital only | U + E | V; E2E |
| Tests use in-memory SQLite where possible, no repository mocks | race tests use a migrated file DB and no instrumentation; E2E uses a fresh SQLite file per test | – | by construction |

## 4. Probes

| Probe | Case | Result |
|-------|------|--------|
| a scan racing a submit | 1 submit + 6 scanners x 6 scans released together (`test_scans_racing_a_submit_never_leave_a_line_that_was_not_shipped`), and one scan against one submit (`test_one_scan_racing_one_submit_is_either_shipped_or_refused`): every scan answered 303 must be in the movements, one not shipped must be answered 409 | failed before de6c120 (defect 1, fixed); passes now, 5 repeat runs |
| a quantity edit racing a submit | one edit against one submit (`test_a_quantity_edit_racing_a_submit_is_either_shipped_or_refused`) and a deterministic stale-session variant (`test_a_stale_view_cannot_edit_a_line_of_a_loan_submitted_elsewhere`) | failed before de6c120 (defect 2, fixed); passes now, 5 repeat runs |
| lock-order deadlock | two loans for different trays: 2 submits + 4 scanning clients (confirm and add) + qty edit and delete of an added line on each loan, all released together, 3 rounds: no hang, no 500, both loans ship, lines equal movements (`test_two_loans_for_different_trays_with_scans_edits_and_submits_all_at_once_do_not_deadlock`) | passes |
| delete racing quantity edit | 2 deletes + 2 qty edits of one line at once, 6 rounds: only 303/400/404/409, the line is gone, the draft still submits and ships the prefill only | passes |
| a refused action leaves no lock | after a refused submit (tray at hospital, empty loan, stale submit) and refused stale add / confirm / qty edit / delete, with the refusing session still open, a write from another session completes in under 1.5 s and the same session can carry on with another draft | passes |
| bind-then-409 gap | a stale view binds a GTIN to an item, then the add is refused with `AlreadySubmitted`: loan lines and movements untouched; the binding is kept (`xfail` test documents the strict expectation) | observation, see 7 |
| a stale view of a loan submitted elsewhere | confirm, add and submit through a session that loaded the draft before the other session submitted: all `AlreadySubmitted`, nothing shipped twice | passes |
| a tray with negative or zero content | company tray with one lot at -3, one at 0, one positive: only the positive one is prefilled; a tray with only negative content opens empty and is refused at submit; a hospital tray at zero or negative no longer blocks a new loan | passes |
| an empty tray | never-used tray opens with no lines, submit refused as empty, works once a loose piece is scanned | passes |
| hospital tray page links | trays `S/1`, `..`, `a b`, `冠亞#1`, `50%` (TestClient), `A/B`, `a?b#c`, `100%`, `..`, `冠亞#1` (browser): links from the loan page (both sides), the loan list, `/trays` and the lookup open the right tray | passes |

## 5. E2E (real Chromium, `tests/e2e/test_ticket06_e2e.py`)

1. `test_full_loan_journey_with_a_scanner_gun`: log in, upload the EC fixture, inbound with two loose pieces of `EXTRA1` (binds the real GTIN through the panel), baseline `S-01` in 冠亞暫存倉 (real label x2 and `LOTB` with expiry through raw gun output). Open 借出 from the nav: heading, select options (`冠亞暫存倉` / `天誠寄存倉`; the three hospitals), both empty states; blank tray number blocked by the browser and refused by the server (「請輸入出貨盤編號」). Open ` S-01 ` to 林口長庚: `OUT-0001 草稿`, `冠亞暫存倉 → 林口長庚・出貨盤 S-01`, scan focused, prefilled rows exact, no button or input in them. A second draft `OUT-0002` for 台北長庚 from another tab and a stale tab on `OUT-0001`. Rescan real label twice (`1 / 2`, `2 / 2`, still two rows), rescan `LOTB` (`1 / 1`), scan `EXTRA1` (new row `補入`, qty input, delete button). Before submit `/trays` shows the tray in the company warehouse. Submit: `已送出`, no submit / edit / delete / scan input. Hospital tray page rows `25M145 2`, `EXTRA1 1`, `LOTB 1`; company tray 「尚無內容。」; `/trays` `S-01 林口長庚 3 4`; warehouse page `EXTRA1 = 1` and no `25M145` / `LOTB`. Stale tab submit -> 「單據已送出」; replayed scan POST 409. `OUT-0002` submit -> 「出貨盤 S-01 目前在 林口長庚」, still a draft. Opening a third loan for S-01 -> the same text on `/loans`, tray and hospital values kept. Loan list: one open row (`OUT-0001`, time `yyyy-mm-dd hh:mm`), draft table has only `OUT-0002`; tray link opens the hospital tray page; the 期初 and 入庫 lists are unchanged.
2. `test_double_clicking_submit_ships_the_tray_once`: dblclick submit, tray holds each lot once at the hospital, Back + reload shows the locked page, one open loan.
3. `test_a_second_tray_is_unaffected_by_the_first_one_being_at_a_hospital`: two trays to the same hospital, both then refused with the right hospital.
4. `test_a_loaned_tray_with_an_awkward_number_opens_at_the_hospital_from_every_link` x5 (`A/B`, `a?b#c`, `100%`, `..`, `冠亞#1`): finished loan (both links), loan list, `/trays`, lookup, and the refusal message echoes the number literally.
5. `test_html_in_the_tray_number_and_lots_is_inert_on_the_loan_pages`.
6. `test_anonymous_visitors_and_a_logged_out_session_are_sent_to_login`, `test_a_cross_site_post_to_loans_is_refused_by_the_server`, `test_the_other_pages_still_work_beside_the_loans` (baseline page unchanged, empty tray loan cannot be submitted).

## 6. Defects

None open. Two defects found in the first verification pass were fixed in de6c120 (`DocumentRepo.lock_draft`, a no-op conditional UPDATE taken by add, confirm, qty edit, delete and both submits; `submit_loan` takes the company warehouses first, then the loan) and re-verified: all 12 formerly failing tests pass, five repeat rounds of every race test were green.

1. (Fixed in de6c120) A scan accepted while a submit was running could be stored on the submitted loan without being shipped: `test_scans_racing_a_submit_never_leave_a_line_that_was_not_shipped`, `test_one_scan_racing_one_submit_is_either_shipped_or_refused`.
2. (Fixed in de6c120) A quantity edit or delete of an added line racing a submit changed a submitted loan: `test_a_quantity_edit_racing_a_submit_is_either_shipped_or_refused`, `test_a_stale_view_cannot_edit_a_line_of_a_loan_submitted_elsewhere`.

## 7. Observations (not asserted as failures)

- **bind-then-409 gap (low, not a defect).** `documents.bind_and_add_line` commits the GTIN binding before the locked add, so a stale view of an already submitted document can create a binding and then be told 「單據已送出」. The loan is untouched. The binding is what the user chose in the panel and is one-to-one master data that the next scan would have created anyway, so no stock or document state is wrong. Strict test `test_binding_through_a_stale_view_should_not_bind_when_the_scan_is_refused` is `xfail(strict=False)`; if it is fixed it will XPASS.
- The lock expires every object the session loaded (`expire_all`), so callers must not rely on pending attribute changes across `lock_draft`; no current caller does.

- The prefill is a snapshot taken when the loan is opened: content added to the company tray afterwards is neither shipped nor cleared (asserted as current behaviour in `test_the_prefill_is_a_snapshot_taken_when_the_loan_is_opened_observation`).
- A tray number names one physical tray across warehouses for loans: `S1` at 林口長庚 also blocks opening `S1` from the other company warehouse. The spec text 「出貨盤還在醫院時不能再開借出單」 can be read this way; baseline still lets one number exist in two warehouses (see ticket 5 observations).
- A draft loan for a tray can be opened many times for one tray; the first to be submitted wins, the others are refused at submit. Opening has no lock (by design, nothing moves).
- Rescanning an unlisted item (`UNREG-`) needs the reason again, because its GTIN has no binding; it then confirms the prefilled placeholder line.
- A GTIN bound while the loan is open does not confirm a prefilled `UNREG-` line (the bound item is a different item); it adds a new piece.
- The confirmation matches item + lot only, not the dates: a rescan with a different expiry still confirms.
- The third scan of a fully confirmed lot silently adds a piece; there is no hint that the tray was already complete. The spec says exactly this (「尚未全數確認時」).
- Hospitals have no stock page (`/warehouses/林口長庚` is 404); the only view is the tray page and `/trays`. Loose stock cannot exist at a hospital in #6.
- Submitting a loan never needs a confirmed line; an empty loan is refused (`EmptyDocument`, 400).
- The loan list shows the newest 200 only and the draft list 50.
- `add_loan_scan` has no `today` / `source_tray` parameters: expiry, source-tray handling and `remove_line` of the plan's Task 6 are #7 work.
- Hospital option order in the form is by code (`台北長庚`, `基隆長庚`, `林口長庚`).

## 8. Review of the implementer's edits to earlier assertions (commit 5cefd88)

| Edit | Verdict |
|------|---------|
| `tests/test_svc_baseline.py`: `("冠亞倉", "林口長庚", "不存在")` -> `("冠亞倉", "已使用", "不存在")` in the tray-content refusal list | Legitimate scope change, not weakened. #6 puts loaned trays in hospital warehouses, so `inventory.tray_content` must serve them. The list still refuses a supplier, a virtual and an unknown warehouse; V now also asserts that company and hospital warehouses are served and 冠亞倉, 天誠倉, 已使用, 期初, unknown, empty and NUL are refused. |
| `tests/test_web_baseline.py`: `/warehouses/林口長庚/trays/S1` 404 -> `/warehouses/冠亞倉/trays/S1` 404 | Legitimate for the same reason; the 404 check is kept for a supplier warehouse and `不存在`. V asserts hospital 200 and 404 for 冠亞倉, 天誠倉, 已使用, 期初, 不存在. |
| `tests/verification/test_ticket05_unit.py`: `"林口長庚"` removed from the refusal tuple of `test_the_tray_content_function_only_serves_company_warehouses...` | Legitimate; the tuple still holds 冠亞倉, 天誠倉, 已使用, 期初, 不存在 and the other invalid forms. |
| `tests/verification/test_ticket05_unit.py`: `/warehouses/林口長庚/trays/` 404 -> `/warehouses/冠亞倉/trays/` 404 | Legitimate; same reasoning. |

No assertion about numbering, locking, append-only behaviour, escaping, CSRF or login was removed or loosened. The company warehouse page `/warehouses/<code>` is still company-only (`company_warehouse_content` unchanged and checked in V).

## 9. Notes

- Race tests make requests meet on a `threading.Barrier`; no repository method is wrapped.
- Browser E2E needs `uv run playwright install chromium`; each E2E test starts its own uvicorn on a free port with a fresh migrated SQLite file.
- Run: `uv run pytest -v` (everything), `uv run pytest tests/verification/test_ticket06_unit.py`, `uv run pytest -m e2e tests/e2e/test_ticket06_e2e.py`.
