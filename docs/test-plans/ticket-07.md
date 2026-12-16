# Test plan: ticket #7「借出規則」 (spec #1)

> **規則變更（2026-12-16，倉管確認）**：效期剩不到一年的材料**絕對不能借出**。掃描直接拒絕、不再接受原因；帶入行在送出時擋下，需先「移出此件」。本文件中「填原因即可加入」與「帶入行不檢查」的敘述是舊行為。`document_lines.expiry_reason` 欄位保留但不再寫入。

Independent verification of branch `feat/07-loan-rules` (implementation commits 88ea95d, 69f16c9, 157d519, 4e17f64, 9f86e41, 8541306, 1e3b38f, c6e7d10; fix 2235887 for the defect found in the first pass, re-verified). U = Unit (service-level on in-memory SQLite, HTTP-level via TestClient, migration and race tests on migrated SQLite files with one session per thread), E = E2E (real uvicorn + migrated SQLite file + headless Chromium via Playwright, `pytest -m e2e`).
"Existing" = implementer's tests (`tests/test_svc_loans.py`, `test_web_loans.py`, `test_loan_rule_races.py`, `tests/e2e/test_ticket07_e2e.py::test_expiry_prompt_remove_and_borrowing_in_one_loan`); "V" = `tests/verification/test_ticket07_unit.py`; "E2E" = the verification cases appended to `tests/e2e/test_ticket07_e2e.py`.
The scanner gun is emulated as keyboard wedge: characters typed into the focused input, then Enter. The real GTIN `04719886972191` is used throughout; "today" in the browser is the real Taiwan date, in unit tests it is passed in or frozen.
Out of scope for #7 (they belong to later tickets): the return document and the replenishment list (#8), reconciliation, photos. The "return" the shortfall tests need is a stand-in written with `inventory.post` (service layer in V, the same through the service layer into the e2e database in E2E).

## 1. Acceptance criteria of #7

| # | Criterion | Case | Type | Expected | Where |
|---|-----------|------|------|----------|-------|
| AC1 | 效期早於「今天加一年」時跳出「效期剩不到一年，請填原因」，填原因才能加入 | scan with expiry one day short, today, a year ago, DD=00 month-end label: `ExpiryReasonRequired` with exact text, nothing added, ledger and lines unchanged; same scan with a reason joins the loan; HTTP: 400 + prompt panel (hidden `raw` echoed, required reason input, form posts back to `/scan`), then 303; browser: error text exact, panel heading 「效期剩不到一年」, the reason box has the focus, reason typed and sent with the keyboard only, the scan box has the focus again afterwards | U + E | as stated | Existing; V; E2E |
| AC1 | 原因保存在該行 | stored trimmed in `document_lines.expiry_reason` (read back with raw SQL), separate from `reason` (the unlisted-item reason); stays on its own line only; survives submit; shown on the loan page and still after submit; reason kept for a rescan-confirmed prefilled line; every scan of a near-expiry piece needs its own reason; browser: 「效期原因：…」 in the row, before and after submit | U + E | as stated | V; E2E |
| AC1 | reason validation | blank forms (None, "", spaces, U+3000, NBSP, em space) -> not accepted; NUL, tab, newline, CR, DEL, NEL, 501 ASCII and 501 CJK characters -> `InvalidInput`; 500 characters, CJK, emoji, HTML payload accepted and stored as typed, escaped on every page; browser: spaces only is refused by the server and the prompt stays | U + E | as stated | Existing; V; E2E |
| AC1 | 剛好一年不警告 | `expiry_warning(today+1y)` False and `today+1y-1d` True, for 12 different "today" values (ordinary, year ends, leap day, day before a leap day, 2100-02-28 (not a leap year), 2096-02-29, 2099-12-31); the same through `add_loan_scan(today=…)` for 13 (today, expiry) pairs; independent oracle compared with `add_one_year` for every day of 2024-2029; browser: today+1y and +1y+1d join without a prompt | U + E | as stated | Existing; V; E2E |
| AC1 | 2/29 加一年取 2/28 | `add_one_year` of 2028-02-29, 2024-02-29, 2096-02-29 -> Feb 28; 2027-02-28 -> 2028-02-28 (not Feb 29); a loan on 2028-02-29: expiry 2029-02-27 prompts, 2029-02-28 and 2029-03-01 do not; on 2027-02-28: 2028-02-27 prompts, 2028-02-28 and 2028-02-29 do not | U | V |
| AC1 | "today" is Taiwan time | `taipei_today()` with the clock frozen at 15:59:59 / 16:00:00 UTC (23:59:59 / 00:00:00 Taiwan), at year end and before a leap day; `add_loan_scan` without `today` follows it (exp 2027-12-15 warns at 16:30 UTC on 12/15 and does not at 15:59 UTC); the HTTP scan route follows it too; compared with `zoneinfo` `Asia/Taipei` | U | V |
| AC1 | expired items | an item that expired a year ago, yesterday, today still only needs a reason (no block); browser: expired piece with `]C1`+`\x1d` gun output prompts, then joins | U + E | as stated | V; E2E |
| AC2 | 只有製造日期、沒有效期的材料不檢查效期 | label with only `(11)` dated year 2000, no date at all, a stray reason for such a piece is dropped; a label with both dates is judged on its expiry; browser: `MFGONLY` and `NODATE` join without a prompt | U + E | as stated | Existing; V; E2E |
| AC3 | 某批號在來源公司倉庫加總 ≤ 0、且在另一個公司倉庫 > 0 時拒絕加入 | truth table (source, other): (0,0) (1,0) (-1,0) (5,-1) (0,-1) (-1,-1) (1,1) allowed; (0,1) (0,7) (-1,1) (-5,2) refused; lot in a tray of the other warehouse counts; lot at a hospital or in 已使用 does not; same lot name of another item does not; lot names compared exactly (`lx` is not `LX`); date variants of one lot count as one lot; symmetric for a loan out of 天誠寄存倉; borrowing scan is checked too; a refused scan leaves lines and ledger untouched, a later scan is judged again (allowed once the source received it) | U | V |
| AC3 | 提示「此材料不在 X」 | `WrongSourceWarehouse` text `此材料不在 冠亞暫存倉，目前在 天誠寄存倉` (and the mirrored one); HTTP 409, `<p class="error">` with exactly that text, scan box present again, nothing added; browser: exact error text, rows unchanged, the scan box still has the focus, a second refused scan, then a piece found nowhere joins | U + E | as stated | Existing; V; E2E |
| AC3 | 兩處都查不到則放行 | found nowhere -> `source="scan"` line, ships, loose stock goes -1; a lot without a lot number cannot be judged and is let through; a rescan of a prefilled line is never refused; a refused unlisted piece leaves no placeholder item behind | U + E | as stated | Existing; V; E2E |
| AC4 | 帶入行可按「移出此件」，原因限：效期換貨、破損、挪到其他出貨盤、其他 | exactly the four reasons in that order (`REMOVE_REASONS`, the page's `<option>` list, browser select options); each one stored on the line (raw SQL) and shown 「已移出：…」; anything else (None, "", spaces, English, trailing space, simplified variant, 600 characters, NUL, newline) -> `InvalidInput` in Chinese, line unchanged; HTTP 400, a missing reason 400; only prefilled lines have the control, the added row has none; a removed row has no control any more | U + E | as stated | Existing; V; E2E |
| AC4 | 送出後該材料留在公司倉庫散貨 | removed line leaves its tray as `(CO, tray) -> (CO, None)` (one movement, line quantity, no reversal, operator and document recorded), the hospital tray lacks it, loose stock gains it; browser: four lots removed with the four reasons, the loose stock page lists exactly those, the hospital tray the rest; remove then rescan then submit: the rescanned piece ships from loose stock (lot total conserved); confirm then remove ships nothing and keeps the mark; remove-all then submit refused (`EmptyDocument`) until one scan is added | U + E | as stated | Existing; V; E2E |
| AC4 | removal guards | not twice (first reason stands), not on added lines, not on a submitted loan (`AlreadySubmitted`, HTTP 409), not on baseline lines, not for lines of another loan (400/404), removed line cannot be edited or deleted; a removed piece can ride later as loose stock | U | V |
| AC5 | 掃描時可註明來源出貨盤 | scan with `source_tray`: line `source="scan"`, `source_tray` canonical; blank forms (None, "", spaces, U+3000, tab) mean loose stock; invalid (NUL, newline, U+2028, 51 characters) refused, 50 accepted; the loan's own tray refused in any spelling (`S1`, ` S1 `, full-width, zero-width) with 「來源出貨盤不能是這張借出單的出貨盤」, kept in the field after the refusal; `s1` is another tray; borrowing never confirms a prefilled line of the same lot | U + E | as stated | Existing; V; E2E |
| AC5 | 送出後來源盤內容減少 | `(CO, source) -> (hospital, tray)` for the borrowed piece, loose stock untouched; several pieces from several trays in one loan; quantity edit and delete of a borrowed line move the source accordingly; near-expiry borrowed piece needs the reason and keeps both; `/trays` listing consistent; browser: two pieces from `S-02`, the source page shows only the third, the source link in the row opens it | U + E | as stated | Existing; V; E2E |
| AC5 | the source-tray field keeps the scanner focus | Enter in the field returns the keyboard to the scan box, value kept for this scan, the next gun scan lands in the scan box, a successful scan clears the field (observation), a refused scan keeps it | E | as stated | E2E |
| AC5 | the source tray survives the panel for an unbound GTIN (was a defect, fixed in 2235887) | unlisted item (placeholder `UNREG-…`) piece sitting in tray S2: scan with source tray `S2` -> panel; the panel's three forms (search GET, `/bind`, `/unregistered`) carry `source_tray`; the added line keeps it and the piece leaves S2; chains: search round trip then bind (line `A2`, source `S2`), bind then expiry prompt (the prompt form carries `source_tray` and `raw`, reason stored), unlisted then expiry prompt (`reason`, `source_tray`, `expiry_reason` all kept), own tray through the panel refused 400 with the panel's data unchanged, hostile `source_tray` in the panel URL is escaped and inert, an invalid one refused 400; browser: search round trip keeps all hidden `source_tray` inputs at `S-02`, row 「取自出貨盤 S-02」, S-02 empty after submit | U + E | line `source_tray == "S2"`, S2 empty | V (7 tests); E2E (2 tests); pass |
| AC5 | borrowing named trays that do not hold the piece (observation) | tray of the other warehouse, tray out at a hospital, tray that does not exist: accepted (negative sums are allowed, story 51); the source warehouse shows that tray at -1, the real tray is untouched | U | V (observation) |
| AC6 | 開某盤借出單時，顯示「此盤比上次出貨少了哪些批號、各幾件」 | after borrowing: exactly the borrowed lots and counts, per item and lot, sorted; after a partial return (consumed pieces) counts the consumed ones, plus borrowed ones; loose stock of the lot does not hide it; restocking by a baseline clears it; date variants of a lot are summed on both sides; lot without lot number no crash; per company warehouse; unusable or unknown tray number -> empty; page: heading, last loan number, rows (item, name, lot, dates, count) escaped, absent for a never-shipped or complete tray, absent after submit; browser: block with `B1 1 / B2 1`, prefill beside it holds only what the tray has now | U + E | as stated | Existing; V; E2E |
| AC6 | the last shipment, not a removed line (observation) | a line removed with 「移出此件」 was not shipped, so it is not reported missing and the next prefill does not offer it | U | V (observation) |
| AC7 | 測試：業務操作層涵蓋上述每條規則與邊界 | every rule above has service-level cases | U | Existing; V |

## 2. Spec #1 user stories

| Story | Case | Type | Expected |
|-------|------|------|----------|
| 31 「移出此件」 with four reasons | AC4 | U + E | as AC4 |
| 32 borrow from another tray, source noted, source loses a piece | AC5 | U + E | as AC5 (unlisted-item panel fails) |
| 33 shortfall on opening | AC6 | U + E | as AC6 |
| 34 near-expiry warning, reason to continue | AC1 | U + E | as AC1 |
| 35 manufacture date only: no check | AC2 | U + E | as AC2 |
| 36 material of another company warehouse is blocked | AC3 | U + E | as AC3 |
| 30 (related) rescan confirms, never adds | rescan of a near-expiry prefilled piece needs the reason and confirms the same line; a removed line is not confirmed (the piece is an addition); a borrowed piece never confirms | U + E | as stated |
| 16 (related) unlisted item needs a reason | order of checks: expiry reason -> unlisted reason -> source warehouse; both reasons kept on the line | U | V |
| 25/26 (shared flow) edits locked after submit, double submit | every rule refuses on a submitted loan: scan, removal; one submit wins | U + E | as stated |
| 51 negative sums allowed | not-in-stock pieces go negative in loose stock (browser: `NEAR` at -1); borrowing from a tray that does not hold the piece shows a negative tray | U + E | as stated |
| 52 correction by reversing movement | `inventory.reverse` is not implemented yet; every rule only appends; no row has `reverses_id` | U | see 3 |
| 7 Chinese UI, Taiwan time | every new refusal message contains CJK (400 and 409); "today" is Taiwan time | U | V |
| 1/2 login | the remove route and the new fields: anonymous POST -> 303 `/login`; logged-out session loses access (shared with #6) | U | V |

## 3. Global Constraints

| Constraint | Case | Type | Expected |
|-----------|------|------|----------|
| Movements append-only (ADR 0001) | drafting writes nothing to the ledger; submitting only appends (4 rows for a 4-line loan), earlier rows identical; refused submit and refused removal change nothing; no row has `reverses_id`; `MovementRepo` public methods are still exactly `add_many`, `get`, `sums`, `trays`, and its source has no `update(`, `delete(`, `insert(`, `.merge(`; `services/loans.py` has no `update(`/`delete(` | U | V |
| 出貨盤 is a tag, not a location | the warehouse table stays at 9 rows; every movement's `from_wh`/`to_wh` is a seeded warehouse; the source tray and the removed piece's destination are only `from_tray`/`to_tray` tags; `/trays` and the tray pages read the tags | U | V |
| Layering | `services/loans`, `documents`, `inventory`, `reasons` import no `sqlalchemy` and no repository submodule; no `repos.session` in `loans`, `documents`, `reasons`; the new service functions take `repos` first; `loan_routes`, `document_flow`, `tray_routes` never reach `repos.<repo>` or the session; the new `last_submitted_loan` lives in `DocumentRepo` | U (AST) | V |
| `lock_draft` for every new draft write | every step (confirm, add, borrow, expiry, remove, submit) takes the document lock (counted on a wrapped `lock_draft`); source text of `remove_line`, `add_loan_scan`, `submit_loan`, `add_line` calls `lock_line`/`lock_draft`; races below | U | V |
| Auth on pages | remove route anonymous -> 303 `/login` | U | V (the other routes in #6) |
| Origin/CSRF on POST | remove route: foreign, `null`, lookalike host, other scheme, foreign Origin with a good Referer -> 403; no Origin and no Referer -> 403; nothing changed | U | V |
| Traditional Chinese UI | see section 2 | U + E | V; E2E |
| HTML escaping | expiry reason `"><img src=x onerror=…>` + `<script>` on loan page before and after submit; echoed scan in the prompt panel (lot `<b>x"`), source tray `"><img…>` in the prompt, row, source link (link works), `/trays`; shortfall block with an HTML lot | U | V |
| Robustness | remove route ids `0`, `-1`, `abc`, `1.5`, `99999999999999999999`, `2147483648` on both id positions -> 404/422; an unknown but valid line id -> 400 (observation: the qty and delete routes answer 404); line of another loan, line of an inbound/baseline document -> 400/404 | U | V |
| Concurrency | see AC1-AC5 and section 4 | U | V |
| Migrations | see section 5 | U | V |
| Inbound / baseline unchanged | their pages have no scan-form `source_tray` field, no remove control, no shortfall block; posting `source_tray` or `expiry_reason` to them -> 400; remove route on an inbound document -> 404/405; their bind and unlisted panels now carry an empty hidden `source_tray`, which is ignored (document gets the line, 303), while a filled one (crafted post, or echoed through the GET `?source_tray=`) is refused 400 in Chinese and adds nothing | U | V |
| Tests use in-memory SQLite where possible, no repository mocks | race and migration tests use migrated files; the only wrapping is a call counter on `lock_draft` | – | by construction |

## 4. Concurrency (file-backed SQLite, one session per thread, all requests released together on a barrier)

| Probe | Case | Result |
|-------|------|--------|
| removal racing a submit | `test_a_removal_racing_a_submit_either_ships_without_the_line_or_is_refused` x6: the submit always wins 303; a removal answered 303 is in the shipment (line removed, piece loose, hospital tray lacks it), one answered 409 is not; lines equal movements; no 500 | passes |
| everything at once | `test_removals_scans_borrowing_and_submits_all_at_once_never_500_and_lines_equal_movements` x4: 3 removals, 3 borrowing scans, a near-expiry scan with and one without a reason, a wrong-source scan, an own-tray scan, 2 submits; only 303/400/409; exactly one submit 303; the refused scans always refused; lines equal movements one for one (item, lot, quantity, from tray, to hospital tray / loose); borrowed lines = answered 303; removed lines = answered 303; source tray lost exactly the borrowed pieces; each lot is in exactly one place | passes |
| two loans borrowing from one tray | `test_two_loans_borrowing_from_one_tray_at_once_take_each_piece_exactly_once` x3: both submit, pieces taken = accepted scans, source tray = 4 - taken | passes |
| implementer's own races | removal vs submit, removals of one line, rescans vs removal, borrowing vs submit, expiry prompts arriving together (`tests/test_loan_rule_races.py`) | passes |

## 5. Migration 0002

| Case | Result |
|------|--------|
| single head `0002`, down revision `0001` | passes |
| upgrade `0001 -> head` on a database that already has a loan line: column `expiry_reason` appears, nullable TEXT, the old row keeps every value and gets NULL | passes |
| downgrade `head -> 0001`: only the column goes (row, other columns, 9 warehouses intact); upgrade again works and the dropped values are gone | passes |
| `compare_metadata` of a fresh `upgrade head` against the ORM models: no difference for any table | passes |
| the migrated file database runs the whole rule flow and reads the reason back | passes |
| Postgres (`DROP COLUMN`) | not run here (SQLite only); the batch operation is portable |

## 6. Defects

None open.

1. (Fixed in 2235887, re-verified) The source tray was lost when the scan went through the unbound-GTIN panel: `_bind.html` posted `/bind` and `/unregistered` without `source_tray`, so the piece came from loose stock and the source tray kept it. The fix adds a hidden `source_tray` to all three panel forms and `source_tray` to the document GET route (so the search round trip keeps it). The three formerly failing tests now pass: `test_the_http_unlisted_piece_borrowed_from_a_tray_keeps_the_source_tray_through_the_panel`, `test_the_http_every_panel_form_carries_the_source_tray_forward`, `test_an_unlisted_item_borrowed_through_the_panel_keeps_its_source_tray`. New probes: panel search round trip then bind, bind then expiry prompt, unlisted then expiry prompt, own tray / hostile / invalid source tray through the panel, inbound and baseline panels.

## 7. Observations (not asserted as failures)

- **Prefilled near-expiry lines are not checked.** The rule is on scanning (story 34 and the criterion 「加入」); a tray whose content already expires within a year ships without any reason unless the lot is rescanned. Pinned by `test_prefilled_near_expiry_lines_that_are_not_rescanned_ship_without_a_reason_observation`. The glossary says such items 「不得借出」; whether a prefilled line should prompt at submit is a product question.
- **Source tray is only a tag on the source warehouse.** Naming a tray that is at a hospital, in the other warehouse or that does not exist is accepted; the source warehouse shows it at a negative balance (story 51 says negatives are tolerated and reconciliation reveals them). The criterion's 「同一公司倉庫內」 is not enforced.
- **Date sets must match for a piece to net out of a tray.** Balances are per item, lot and dates; a label that carries another date set than the tray's record leaves a +1/-1 pair (lot total right). Real labels are identical, so this only bites hand-typed or damaged labels.
- **Prefill is a snapshot, now also for borrowing.** A draft of tray S2 opened before another loan borrows from S2 still ships the borrowed piece; S2 then shows -1 in the company warehouse.
- **「移出此件」 works per line (item + lot), not per piece.** A line of 2 comes out whole; to keep one, rescan one (an addition from loose stock).
- **The source-tray field is cleared after each successful scan**; for three pieces from one tray the clerk types it three times. Enter in the field returns the keyboard to the scan box (works). A refusal keeps the value.
- **Removed lines are not part of the last shipment**, so 「此盤比上次出貨少了」 does not mention them and the next prefill does not offer them (consistent with the spec text 「上一張已送出借出單的出貨內容」).
- The remove route answers an unknown or foreign line id with 400, the qty and delete routes with 404 (no 500 anywhere).
- The reason is validated before the "needs a reason" test, so an invalid reason (NUL, 501 characters) is refused even for a piece that needs none.
- The expiry check ignores the dates of the prefilled line when a rescan confirms it: the scanned label's expiry decides.
- The shortfall hint appears on the draft page only (not on the opening form and not after submit); it is computed against the company warehouse of the loan.

## 8. Review of the implementer's edits to earlier assertions

| Edit | Verdict |
|------|---------|
| `tests/e2e/test_ticket06_e2e.py` (c6e7d10): the two prefilled rows now end with `REMOVE_CELL` (the select's four options plus 「移出此件」) instead of an empty cell; `expect(table tbody tr button).to_have_count(0)` became "exactly 2 buttons, both 「移出此件」"; the check that no `input` exists in the table is unchanged | Legitimate scope change, not weakened. #7 puts the 移出此件 control on prefilled rows (AC4). The test still proves there is no quantity edit (`改數量` button, qty input) and no delete (`刪除` button) on prefilled lines: only two buttons exist and both are 移出此件, and no `<input>` exists in any row. The added `REMOVE_CELL` literal pins the four reasons and their order. |

## 9. Flaky #4 test

`tests/e2e/test_ticket04_e2e.py::test_full_inbound_journey_with_a_scanner_gun` is a test timing issue, not a product defect. The scan at the pairing-override step ended its text with `"\r"`: `keyboard.type` types `\r` as Enter (submitting the form), then `scan()` presses Enter again, so two submits are sent. Under CPU load the second Enter aborts the first navigation and `expect_navigation` fails with `net::ERR_ABORTED` (4 of 8 runs failed with 8 parallel runs plus 6 busy loops; 0 of 12 failed sequentially). The terminator is already the Enter pressed by `scan()`; the `"\r"` was removed (commit 0874fc3); the same stress run then passed 8 of 8.

## 10. Notes

- Race tests make requests meet on a `threading.Barrier`; no repository method is wrapped.
- The #8 return does not exist yet; `give_back` (V) and `stand_in_return` (E2E) write a return document and its movements through the service layer.
- Browser E2E needs `uv run playwright install chromium`; each E2E test starts its own uvicorn on a free port with a fresh migrated SQLite file.
- Run: `uv run pytest -v` (everything), `uv run pytest tests/verification/test_ticket07_unit.py`, `uv run pytest -m e2e tests/e2e/test_ticket07_e2e.py`.
