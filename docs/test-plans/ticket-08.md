# Test plan: ticket #8「退回與補貨清單」 (spec #1)

Independent verification of branch `feat/08-return-restock` (implementation commits eef7807, 6224979, 1599818, db363c7). U = Unit (service-level on in-memory SQLite, HTTP-level via TestClient, migration and race tests on migrated SQLite files with one session per thread), E = E2E (real uvicorn + migrated SQLite file + headless Chromium via Playwright, `pytest -m e2e`).
"Existing" = implementer's tests (`tests/test_svc_returns.py`, `test_web_returns.py`, `test_return_races.py`); "V" = `tests/verification/test_ticket08_unit.py`; "E2E" = `tests/e2e/test_ticket08_e2e.py` (4 browser tests: the full journey, nothing-used / everything-used, visitors and foreign sites, HTML inertness).
The scanner gun is emulated as keyboard wedge where a scan is needed (baseline); the real GTIN `04719886972191` is used. Return pages themselves have no scan box: they are typed forms.
Out of scope for #8 (they belong to later tickets): photos on the return page (story 41, ticket #9), reconciliation and lot trace (#11/#12), the access log and feedback button (#10). The loan/baseline setup that every return needs uses the shipped #4-#7 services and pages.

## 1. Acceptance criteria of #8

| # | Criterion | Case | Type | Expected | Where |
|---|-----------|------|------|----------|-------|
| AC1 | 退回單關聯原借出單，編號 `RET-0001` 起 | first return is `RET-0001`, `kind=return`, `loan_id` = the loan, status draft; second return of another loan `RET-0002`; a refused attempt (second return, unknown loan) burns no number; loan series `OUT-` is separate; browser: heading 「RET-0001 草稿」, text 「…退回借出單 OUT-0001」, the return list's later draft is `RET-0002` | U + E | as stated | Existing; V; E2E |
| AC1 | 來源為醫院倉庫、目的為原借出的公司倉庫、出貨盤相同 | parametrised over (冠亞暫存倉, 林口/台北/基隆長庚) and (天誠寄存倉, 林口/基隆長庚): `from_wh` = the loan's hospital, `to_wh` = the loan's company warehouse, `tray_no` identical, the other company warehouse never receives the tray; browser: 「林口長庚 → 冠亞暫存倉・出貨盤 S-01」 | U + E | as stated | Existing (one pair); V; E2E |
| AC2 | 退回行由借出實際送到醫院的內容依品項＋批號彙總 | loan with a loose addition, a rescan confirmation and a prefilled tray -> lines are exactly what reached the hospital; pieces removed with 「移出此件」 are not lines (and stay loose, never join the tray); pieces borrowed from another tray are summed into the lines and come home to the loan tray, the source tray is not refilled; several scan lines of one lot (with a quantity edit) are one line; a piece without lot number; a near-expiry piece keeps its expiry date through the return and the next prefill; browser: three lines with lot, dates and loaned count | U + E | as stated | Existing; V; E2E |
| AC2 | 預設用掉 0 | every line starts at `used_qty = 0`; browser: all used boxes show 0; a return submitted untouched moves everything home and consumes nothing | U + E | as stated | Existing; V; E2E |
| AC3 | 用掉件數須介於 0 與借出數之間，否則拒絕 | service: per line 0, loaned, loaned+1, -1, 2^31, 2^63, 10^30 (a refused value changes nothing, lines independent); not a whole number whatever the type: `"1"`, full-width `"１"`, None, 1.0, 0.5, True/False, list, tuple, bytes, NaN; `parse_used` takes ASCII digits (`0`, `01`, `000000002`, 9 digits) and refuses `""`, `" "`, `-1`, `+1`, `1.0`, `1,0`, `1e1`, `0x1`, `abc`, full-width and Arabic-Indic digits, superscript, `"1 "`, `" 1"`, tab/newline/NUL, 10 and 40 digits, 「一」, in Chinese; HTTP: 21 inputs, accepted = 303 and stored, refused = 400 with a Chinese message and the old value kept, missing field = 400 (not 422/500); error text 「用掉件數必須是 0 到 2 的整數」 and the old value stays in the box; browser: `3`, `-1`, `abc`, `１`, `1.5` each refused with the exact message, box shows 0 again; an empty box is held back by the browser (`:invalid`); Enter in the box saves | U + E | as stated | Existing; V; E2E |
| AC4 | 可按「需要實物核對」並必須填原因 | blank in every kind (None, "", spaces, U+3000, NBSP, em space, tab/newline) -> `ReasonRequired`, nothing flagged; NUL, newline, tab, CR, DEL, NEL, 501 ASCII and 501 CJK -> `InvalidInput`; 500 characters, emoji, an HTML payload kept as typed (trimmed); flagging twice replaces the reason; the flag does not change what the return moves (same movements as an unflagged return); it survives the submit; flagging a submitted return -> `AlreadySubmitted`, reason kept; HTTP: 400 in Chinese for blank/NUL/501, missing field 400; browser: the empty box is held back by the browser, spaces only are refused with 「請填寫需要實物核對的原因」, a real reason shows 「需要實物核對：…」 before and after the submit, the used counts stay | U + E | as stated | Existing; V; E2E |
| AC5 | 送出後：公司倉庫的該出貨盤內容＝借出－消耗 | all 12 combinations of used counts for a tray of L1 x2, L2 x1, M1 x1 (each on its own tray): company tray = loaned - used per lot, hospital tray empty, world total (every warehouse + 已使用) unchanged; browser: LOTA 2 -> 1 back, LOTB 1 back, LOTC used up; second scenario nothing used (tray whole) and everything used (tray empty) | U + E | as stated | Existing; V; E2E |
| AC5 | 醫院倉庫該盤清空 | hospital tray content empty after every split; `/trays` shows the tray at the company warehouse with the right piece count; browser: hospital tray page 「尚無內容。」 | U + E | as stated | Existing; V; E2E |
| AC5 | 「已使用」增加消耗量 | 已使用 equals the sum of the used counts over several returns (three returns, two trays, one tray twice) and the sum over concurrent returns; movement shape: used -> (hospital, tray) -> (已使用, none), unused -> (hospital, tray) -> (company, tray), nothing written for a zero part, operator and document recorded, no reversal row | U | V (+ Existing for one return) |
| AC5 | nothing moves before the submit | drafting, used counts and flagging write no movement; the submit only appends (earlier rows identical) | U + E | as stated | Existing; V; E2E (hospital tray unchanged before submit) |
| AC6 | 補貨清單列出品項編碼、品項名稱、批號、數量 | list = (code, name, lot, qty) per item and lot; three returns of three trays: each list has only its own return's consumption and the lists add up to 已使用; the list is the return's own movements, not what the tray lacks today (a later use of a piece does not enter it); two scan lines of one lot and two date sets of one lot are one row; empty when nothing was used; refused for a draft (`NotSubmitted`, Chinese; HTTP 409); order = item code, then lot (no lot first, `L1 < L10 < L2 < a`); page headers 品項編碼／品項名稱／批號／數量, rows as stated; browser: `LOTA 1, LOTC 1` and the empty-case sentence 「這次退回沒有消耗，不需要補貨。」 | U + E | as stated | Existing; V; E2E |
| AC7 | 同一借出單只能建一張退回單 | draft -> `ReturnExists` 「此借出單已建立退回單」, submitted -> same, even after the tray went out again on a newer loan (the newer loan gets its own `RET-0002`); HTTP 409 with the message and a link 「繼續退回單 RET-0001」 to the draft; after the submit still 409; the unique index refuses a second return row for one loan on a migrated database while many NULL `loan_id` rows are fine; browser: a tab left open from before the return presses 建立退回單 -> 409 with the message; a second stale tab after `RET-0002` was made gets the message and the link to the draft | U + E | as stated | Existing; V; E2E |
| AC7 | 重複送出被拒絕 | second `submit_return` -> `AlreadySubmitted` three times, ledger and tray unchanged; HTTP second submit 409; browser: direct second submit post 409 「單據已送出」; used count / flag / submit on a submitted return all refused without a write | U + E | as stated | Existing; V; E2E |
| AC7 | 退回後該借出單不再出現在未退回列表 | a loan stays in the open list while its return is a draft and leaves it at the submit; `returns.open_loans` and `loans.open_loans` agree; HTTP: `/returns` and `/loans` both; the draft row shows 「繼續退回單」 instead of the button; browser: both pages say 「目前沒有尚未退回的借出單。」, the return is listed as submitted with its 補貨清單 link | U + E | as stated | Existing; V; E2E |
| AC8 | 下次借出同一出貨盤時，帶入內容等於退回後的盤內容 | after a partial return the next loan's prefill = the tray (item, lot, count, dates); an untouched return -> full prefill, four loan/return cycles in a row end where they began; everything used -> empty prefill and `EmptyDocument` on submit; a draft return does not free the tray (`TrayAtHospital` with the hospital name, then allowed after the submit); the next loan's 「此盤比上次出貨少了」 block equals the replenishment list; browser: prefill has LOTA 1 and LOTB 1 (no LOTC) and the block shows LOTA 1 / LOTC 1; a loan for the tray is refused 「出貨盤 S-01 目前在 台北長庚」 while it is out again | U + E | as stated | Existing; V; E2E |
| AC9 | 測試：業務操作層（拆分退回與消耗、全數未用、越界、第二張退回、需實物核對原因、重複送出、再借出帶入）；HTTP 冒煙測試（填用量到補貨清單） | every case in that list exists at service level and at HTTP level, plus the browser journey | U + E | Existing; V; E2E |

## 2. Spec #1 user stories

| Story | Case | Type | Expected |
|-------|------|------|----------|
| 40 從未退回的借出單清單選一張建立退回單 | the 退回 list shows the open loans with a 建立退回單 button; the button creates the return and goes to it; unknown, draft, non-loan and malformed ids refused without a 500 (400/404) | U + E | as AC1/AC7 |
| 41 退回畫面並列借出照片、退回照片與出貨內容清單 | photos belong to ticket #9; the content list (loaned count per line) is there | – | not testable here |
| 42 在清單上逐行填入用掉的件數 | one form per line, Enter or the button saves, other lines untouched | U + E | as AC3 |
| 43 用掉的件數不能小於 0 或大於借出數 | see AC3 | U + E | as AC3 |
| 44 照片判斷不了時按「需要實物核對」並填原因 | see AC4 | U + E | as AC4 |
| 45 沒用掉的回到公司倉庫的同一個出貨盤、用掉的記為消耗 | see AC5, including borrowed pieces and loose additions | U + E | as AC5 |
| 46 送出後看到依品項與批號列出的補貨清單 | see AC6; the submitted return page links to it | U + E | as AC6 |
| 47 一張借出單只能建一張退回單 | see AC7 | U + E | as AC7 |
| 3 每筆異動紀錄與單據都記下操作者 | return documents carry `created_by`, every return movement `created_by` = the submitter | U | V |
| 7 畫面全部是繁體中文、時間以台灣時間顯示 | every refusal of every return route (400 and 409) carries Chinese text; the submitted time on the return list is the stored UTC time + 8 hours | U + E | V; E2E |
| 25/26 送出後不能再改；雙擊或重送不會重複送出 | a submitted return refuses used count, flag and submit; 6-8 simultaneous submits move the tray once | U + E | as stated; Existing races; V races |
| 27 (related) 再借出自動帶入這盤目前內容 | see AC8 | U + E | as AC8 |
| 33 (related) 缺件提示 | after a real return the shortfall block of the next loan equals the replenishment list | U + E | as AC8 |
| 37 (related) 出貨盤還在醫院時不能再開借出單 | until the return is **submitted** the tray is at the hospital; a draft return does not free it | U + E | as AC8 |
| 51 庫存加總允許出現負數 | loose stock goes to -6 when six never-stocked pieces were loaned and used; an older draft shipped after a return leaves the company tray at -1 (observation 7.1) | U | V |
| 52 記錯時以新增一筆反向紀錄更正 | `inventory.reverse` is not implemented yet; the return only appends; no reversal rows | U | V |
| 1/2 登入 | every return route: anonymous -> 303 `/login`; a cookie copied before logout no longer opens return pages and cannot submit | U + E | V; E2E |

## 3. Global Constraints

| Constraint | Case | Type | Expected |
|-----------|------|------|----------|
| Movements append-only (ADR 0001) | drafting writes nothing; submitting appends (4 rows for the 4 non-zero parts of a 3-line return), earlier rows identical; refused operations (second submit, second return, used count, flag on a submitted return) change neither ledger nor document count; no row has `reverses_id`; `MovementRepo` public methods are exactly `add_many`, `by_document`, `get`, `sums`, `trays`; its source has no `update(`/`delete(`/`insert(`/`.merge(`; `by_document` is a bare `select` with `where(Movement.document_id …)`; `services/returns.py` has none of those either | U | V |
| `by_document` returns only that document's movements in write order | own return, loan (3 movements), unknown id -> `[]` | U | V |
| 出貨盤 is a tag, not a location | warehouse table stays at 9 rows; every return movement's `from_wh`/`to_wh` is a seeded warehouse; the tray is only `from_tray`/`to_tray` | U | V |
| Layering | `services/returns.py` imports no `sqlalchemy` and no `app.repositories.<submodule>`, never touches `repos.session`, has no write verbs of its own; every operation takes `repos` first (`start_return`, `set_used`, `flag_physical_check`, `submit_return`, `replenishment_list`, `get_return`, `loan_of`, `open_loans`, `draft_returns`; the two pure parsers `parse_id`/`parse_used` take text, like `inventory.parse_qty`); `web/return_routes.py` never reaches `repos.<repo>`/`repos.session` nor a repository submodule | U (AST) | V |
| Locks: company warehouses, then draft | with `warehouses.lock`, `documents.lock_draft` and `lock_line` wrapped: `start_return` takes only the warehouse lock (both company warehouses, sorted); `set_used` the line lock (which takes the draft lock) and no warehouse lock; `flag_physical_check` the draft lock; `submit_return` warehouse lock, then draft lock; a submitted return is refused before any lock | U | V |
| Auth on pages | all 7 routes anonymous -> 303 `/login` (GET and POST); stale cookie after logout; browser: anonymous visitor and logged-out session redirected | U + E | Existing; V; E2E |
| Origin/CSRF on POST | all four return POSTs (`/returns`, used, physical-check, submit): foreign host, `null`, lookalike host (`testserver.evil.example`), other scheme, foreign Origin with a good Referer, no Origin and no Referer -> 403, return unchanged (draft, flag false, used 0, tray still at the hospital); browser: cross-site post refused, nothing created | U + E | V; E2E (Existing: `/returns` with a foreign Origin) |
| Traditional Chinese UI | see section 2 (story 7) | U + E | V; E2E |
| HTML escaping | tray number `<b>"T/1"</b>`, lot `<i>x"'&</i>`, item name `<script>…`, physical-check reason `"><img src=x onerror=…>` on the return list, draft page, submitted page, replenishment page; browser: no element injected, no handler ran, the replenishment cell shows the literal text | U + E | V; E2E |
| Robustness | return routes with ids `0`, `-1`, `abc`, `1.5`, `99999999999999999999`, `2147483648`, `%20`, full-width `１` on every id position -> 404/422; unknown line id 400/404; ids of loans on return routes and ids of returns on loan/inbound/baseline routes (`GET`, submit, scan, remove) -> 404/405 and the return is untouched; `POST /returns` with a draft loan, a baseline id, no field -> 400/404 | U | V (+ Existing) |
| Concurrency | see section 4 | U | V |
| Migrations | see section 5 | U | V |
| Tests use in-memory SQLite where possible, no repository mocks | race and migration tests use migrated files; the only wrapping is the lock-call recorder in the lock-order test | – | by construction |

## 4. Concurrency (file-backed SQLite, one session per thread, all requests released together on a barrier)

| Probe | Case | Result |
|-------|------|--------|
| everything at once on four returns | `test_everything_at_once_on_four_returns_never_500s_and_lines_equal_movements` x3: 4 trays (A1 and A2 items, loaned 1-4 pieces) shipped to three hospitals; per return four used-count posts (`1`, the loaned count, loaned+1, `0`), a physical-check, two submits, two creates -> 36 requests; only 303/400/409, no 500, no exception; exactly one submit per return wins, every create is 409, a count above the loaned count is never accepted; afterwards each line has `0 <= used <= qty`, home pieces = loaned - used and consumed pieces = used per lot (lines equal movements), the flag is stored exactly when its post answered 303, the world total is unchanged, 已使用 total equals the sum of the final used counts, all four hospital trays are empty | passes |
| returns racing new loans and older drafts | `test_returns_racing_new_loans_and_older_drafts_of_the_same_trays_keep_every_piece_in_one_place` x3: four return submits (used counts set beforehand) racing eight `POST /loans` for the same trays to two other hospitals; submits 303, new-loan posts only 303/409; world total unchanged; any new draft that was opened holds exactly what the return left in the tray | passes |
| creates for many loans | `test_returns_for_many_loans_created_at_once_get_unique_numbers_and_one_return_each`: 8 posts for 4 loans -> four 303 and four 409, `RET-0001..0004`, one per loan | passes |
| implementer's own races | simultaneous creates for one loan (x3), for two loans, submits of one return (x3), used count vs submit (x4), flag vs submit (x3), older loan draft vs return submit (x4), new loan vs return submit (x4), movements balance the shipment | passes |

## 5. Migration 0003 (`uq_documents_loan_id`, unique index on `documents.loan_id`)

| Case | Result |
|------|--------|
| single head `0003`, down revision `0002` (and `0002 -> 0001` unchanged) | passes |
| `0002 -> head` on a fresh file: index appears, unique, on `loan_id` only; `compare_metadata` of the migrated schema against the ORM models: no difference; 9 warehouses intact | passes |
| the index refuses a second return row for one loan (`IntegrityError`) but accepts many documents with NULL `loan_id` (SQLite and, by SQL semantics, Postgres) | passes |
| upgrade `0002 -> head` on a database with a loan and one return of it: both rows kept untouched | passes |
| downgrade `head -> 0002`: only the index goes (rows kept, version `0002`); below 0003 a second return per loan is possible again; upgrade again restores the unique index; `head -> 0001` and back works with the 9 warehouses intact | passes |
| upgrade on a database that already holds two returns of one loan: `IntegrityError`, version stays `0002`, no index, no row lost (observation 7.2: no repair step) | passes (pinned) |
| the database backstop: bypassing the service check with `create_document("return", loan_id=…)` stores no second return (observation 7.3: the error surfaces as `RuntimeError`) | passes (pinned) |
| Postgres | not run here (SQLite only); `create_index(unique=True)` and `drop_index` are portable |

## 6. Defects

None.

## 7. Observations (not asserted as failures)

1. **An older draft loan can still ship stale content after a return.** A second draft of the tray opened while the tray was home still lists L1 x2; if a return used one piece and the draft is submitted afterwards, 2 pieces ship from a tray holding 1 and the company tray shows -1 (hospital 2, 已使用 1: the lot total is right). This is the #7 note 「prefill is a snapshot」, now with a real return; the submit only refuses a tray that is still at a hospital. Pinned by `test_an_older_draft_loan_of_the_tray_that_ships_after_the_return_ships_its_stale_content_observation`. Product question: should the submit re-check the prefilled lines against the tray, or should opening a second draft of a tray be refused?
2. **Migration 0003 has no data-repair step.** If two returns of one loan already exist (nothing could create one before #8, so only hand-made data), the upgrade stops with an `IntegrityError` and changes nothing. Acceptable for a PoC deployment with an empty return table; mentioned because Render runs `alembic upgrade head` on every deploy.
3. **`documents.create_document` hides a unique-index violation.** `add_numbered` retries on any `IntegrityError` as a number clash and ends in `RuntimeError("could not allocate a document number")`. Not reachable from the pages (the service check under the warehouse locks refuses first), so no user-visible effect.
4. **Return lines are summed per item + lot + dates, not per item + lot.** A lot delivered with two date sets (a hand-typed label next to a scanned one) gives two return lines; the replenishment list does sum per item and lot. Real labels carry identical dates, so this only appears with damaged or hand-typed labels. The line-per-date split is what lets each piece go back to the tray with its own expiry date.
5. **`parse_used` is stricter than `parse_qty`.** It does not trim spaces (`"1 "` and `" 1"` are refused with the Chinese message), full-width digits (`１`) are refused. Fine for a number typed by a clerk; a pasted value with a trailing space needs retyping. Leading zeros are accepted (`01`, up to 9 digits).
6. **A draft return keeps its loan in the open list and the tray at the hospital** (the loan row shows 「繼續退回單 RET-…」 instead of the button). Matches the criterion (the loan leaves the list when it is returned = submitted) and the plan's `open_loans`.
7. **Borrowed pieces come home to the loan tray.** A piece borrowed from tray S2 and used/returned joins S1 on return; S2 is not refilled (its shortfall hint stays). Consistent with 「回到公司倉庫的同一個出貨盤」 (the tray of the return).
8. **Removed pieces (「移出此件」) stay loose.** They are not return lines and do not rejoin the tray after the return; the next prefill omits them.
9. **The 退回 list shows the 20 latest return documents and 200 open loans at most** (`list_documents(..., 20)`, `open_loans(limit=200)`); irrelevant at PoC volumes.
10. **The shortfall block is the first table on the next loan page** (above the lines), which matters only to test code.
11. Photos on the return page (story 41) are ticket #9.

## 8. Review of the implementer's edits to earlier assertions

| Edit | Verdict |
|------|---------|
| `tests/verification/test_ticket04_unit.py`, `…05…`, `…06…`, `…07…`: the `MovementRepo` public-method pin is now `{add_many, by_document, get, sums, trays}` | Legitimate. `by_document` is a read-only `select` added for #8 (the plan names it in Task 3: `repos.movements.by_document`); the pins still reject every mutating method and every source check (`update(`, `delete(`, `insert(`, `.merge(`) is unchanged and passes. The tests were not loosened, one name was added to the allowed set with a comment. V re-pins the same set and additionally inspects the source of `by_document` for write verbs. |
| `tests/verification/test_ticket07_unit.py`: migration head test renamed to `test_migration_0002_follows_0001_and_ticket_8_adds_0003_as_the_single_head` and now expects `["0003"]` | Legitimate. The head moved because #8 adds migration 0003; the chain assertions (`0003 -> 0002`, `0002 -> 0001`) are kept, so the test still proves the migrations form one line. No other #7 assertion changed. |

## 9. Notes

- Race tests make requests meet on a `threading.Barrier`; no repository method is wrapped.
- Helpers (`baseline`, `inbound`, `sc`, `start`, fixtures `s1`/`s2`/`master`) come from the #7 verification, the file-backed fixture and thread runner from #6.
- "Today" for loan scans in unit tests is passed explicitly (`TODAY`), so the expiry rule does not depend on the real date.
- Browser E2E needs `uv run playwright install chromium`; each E2E test starts its own uvicorn on a free port with a fresh migrated SQLite file.
- Run: `uv run pytest -v` (everything), `uv run pytest tests/verification/test_ticket08_unit.py`, `uv run pytest -m e2e tests/e2e/test_ticket08_e2e.py`.
