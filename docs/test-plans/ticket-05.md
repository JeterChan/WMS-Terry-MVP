# Test plan: ticket #5「期初：建立出貨盤起始內容」 (spec #1)

Independent verification of branch `feat/05-baseline` (implementation commits f5a70c8, ceda2d2, 205d2c6). U = Unit (service-level on in-memory SQLite, HTTP-level via TestClient, or race tests on a migrated SQLite file with one session per thread), E = E2E (real uvicorn + migrated SQLite file + headless Chromium via Playwright, `pytest -m e2e`).
"Existing" = implementer's tests (`tests/test_svc_baseline.py`, `test_baseline_races.py`, `test_web_baseline.py`); "V" = `tests/verification/test_ticket05_unit.py`; "E2E" = `tests/e2e/test_ticket05_e2e.py`.
The scanner gun is emulated as keyboard wedge: characters typed into the autofocused input, then Enter. The real label `(01)04719886972191(11)260204(10)25M145` is used throughout.

## 1. Acceptance criteria of #5

| # | Criterion | Case | Type | Expected | Where |
|---|-----------|------|------|----------|-------|
| AC1 | 期初單編號 `BASE-0001` 起 | first baseline is `BASE-0001`, also after 5 inbounds; 12 baselines give `BASE-0001`..`BASE-0012` (four digits), list newest first; interleaved IN/BASE give `IN-0001, BASE-0001, IN-0002, BASE-0002, BASE-0003, IN-0003`; failed creates (bad tray number or warehouse) burn no number | U | as listed | Existing; V |
| AC1 | numbering under concurrency | 8 simultaneous creates for one tray; 10 simultaneous creates mixing inbound and baseline | U | all 303, `BASE-0001..` and `IN-0001..` each unique and gap-free, no 500 | Existing; V |
| AC1 | 材料從「期初」移入（公司倉庫, 出貨盤） | submit three lines (two pieces of one lot with expiry, one qty-4 line of another item) into 天誠寄存倉 / `T9` | U | every movement `期初/None -> 天誠寄存倉/T9`, `document_id`, `created_by`, no `reverses_id`; lot, mfg, exp and qty kept; tray content `{A1 L1: 2, A2 L2: 4}`; 冠亞暫存倉 empty | V |
| AC1 | drafts write nothing; refused submit writes nothing | nothing in the ledger or in `trays()` before submit; empty baseline raises `EmptyDocument` and stays draft | U | ledger empty | V |
| AC1 | source is the 期初 location and may go negative | after two pieces the 期初 content is `-2` | U | negative balance, nothing blocks | Existing; V |
| AC1 | only company warehouses can receive | supplier, hospital, 已使用, 期初, unknown, empty, NUL in name; from-warehouse other than 期初 | U | `InvalidInput` / 400, no number consumed | Existing; V |
| AC1 | HTTP flow: nav 期初 -> form -> create -> scan -> edit -> submit | BASE-0001 `期初 -> 冠亞暫存倉・出貨盤 S-01`, scan focused, nothing in `/trays` before submit | U + E | as stated | V; E2E journey |
| AC2 | 出貨盤內容頁依品項、批號顯示數量 | rows ordered by item, lot; names, mfg/exp dates, quantities; same item+lot with different dates are separate rows; lot-less piece apart from numbered lots; unlisted item shows `UNREG-<GTIN>` / 未建檔品項; browser rows `A1001 / 25M145 / 2026-02-04 / 5`, `LOTB / 2030-12-31 / 1`, `B2002 / Y1 / 2`, `UNREG... / Z9 / 1` | U + E | exact | V; E2E journey |
| AC2 | 散貨不會混入 | the same item and lot held loose (3 pieces) and in tray S1 (2): tray shows 2, loose view shows 3; loose-only lot never appears on the tray page; a baseline leaves `content(wh, tray=None)` unchanged; browser: warehouse page keeps its `LOOSE1 = 2` row and the tray page has no `LOOSE1` | U + E | as stated | Existing; V; E2E journey |
| AC2 | other trays and other warehouses do not mix in | S1, S2 in 冠亞暫存倉, S1 in 天誠寄存倉, all with lot `L1` | U | each tray shows only its own pieces | V |
| AC2 | the same tray number in two warehouses | two separate trays; `trays("S1")` lists both with their own counts; page lookup `?q=S1` lists both; each link opens its own content | U + E | separate | Existing; V; E2E |
| AC2 | a second baseline for the same tray adds | `S1`: 2 pieces then 1+1: lot rows add up, earlier ledger rows untouched; two open drafts for one tray submit independently, content is the sum | U + E | `L1 = 3, L2 = 1`; listing `S1 / 冠亞暫存倉 / 2 lots / 3 pieces` in E2E | Existing; V; E2E |
| AC2 | content page only for company warehouses, sane tray numbers | hospital, supplier, 已使用, 期初, unknown, empty, NUL warehouse; empty, whitespace, control character, 51-char tray -> `NotFound`/404; a never-used tray is an empty page, not an error | U | 404 / 「尚無內容。」 | Existing; V |
| AC2 | a tray after later movements | hand-posted outflow larger than the content: tray shows `-2` in red (`class="error"`), nothing blocks; moved to a hospital: `/trays` shows it at 林口長庚; moved out to loose stock: tray disappears from `/trays` | U | as stated | V |
| AC2 | `/trays` listing and lookup | sorted by warehouse then tray; columns tray / where / lots / pieces; loose stock and drafts are not trays; empty state 「尚無出貨盤。」 with link to 期初; `?q=` finds one tray in every warehouse, trims, empty/blank q = all, unknown / case-different / partial / 51-char / NUL q -> 「找不到出貨盤」; browser: lookup and 「全部」 link | U + E | `S1 冠亞暫存倉 1 1`, `S2 冠亞暫存倉 2 3`, `T9 天誠寄存倉 1 1` | Existing; V; E2E |
| AC2 | every tray can be opened from its links | tray numbers with `/ ? # % & + ; \ space` (and `S1/`, `/S1`, `a//b`, `<b>`, CJK) through TestClient; browser: `A/B, a?b#c, 100%, 50%25, %2e%2e, S1/, a b, 冠亞#1, &amp;, a+b` from the finished document, the listing and the lookup box | U + E | heading `出貨盤 <no>`, one row | V; E2E |
| AC2 | dot segments and percent signs in tray numbers | `..`, `.`, `...`, `S1/../S2`, `./S1`, `a/./b`, `a/..`, `.%2e`, `%2e.`, `%2e`, `%2E%2E`, `S1.`, `..%2f`, `S1/..`, `/..`, `..\\`, `50%25`, `?no=..`; `tray_url` round trip (one percent-decoding gives the number back), no path segment a browser resolves away (`.`, `..`, `%2e`, `.%2e`, `%2e.`, `%2e%2e`, any case) after `urljoin`, no raw `"<>'` or space; fuzz of ~4,000 numbers over `. % / 2 e E ? # & + ; \\ a space`; all-dot numbers use `/trays/?no=…`, every other number the path form with `/` encoded as `%2F`; real browser opens each from the finished document, the listing and the lookup box | U + E | the tray's own page | V `test_tray_links_*`, `test_all_dot_numbers_use_the_query_form...`, `test_the_link_form_survives_a_fuzz...`, `test_the_pages_link_every_tray_with_the_safe_form`; E2E hand-typed x24 (defect 1, fixed in 5c7399c) |
| AC2 | `?no=` form of the route | `?no=..` shows tray `..`; `?no=Ｓ１` is cleaned; path and `?no=` both given: `no` wins; empty, blank, 5,000 chars, NUL, U+2028, zero-width, hospital / unknown warehouse, bare `/trays/` -> 404; `no` echoed escaped; anonymous -> `/login` | U + E | as stated | V; E2E `test_the_direct_tray_urls_work_on_a_real_server` |
| AC2 | canonical tray number (NFKC) | full-width letters / digits / punctuation, ligatures, circled digits, half-width kana, ideographic and no-break spaces, zero-width characters (U+200B-D, FEFF) become one canonical form, which is idempotent; `Ｓ１`, `S1` and `S\\u200b1` are one tray and add up; lookups (`inventory.trays`, `tray_content`, `?q=`, URL path, `?no=`) clean the same way; the length limit applies after normalisation (`㌀` x13 is 52 characters, refused); empty after cleaning, interior U+2028/2029 refused, edge U+2028/2029 trimmed; case still significant; browser: `Ｓ１`, `．．`, `．`, `S\\u200b9`, `　Ｔ－１　` open as `S1`, `..`, `.`, `S9`, `T-1` and a second baseline typed in the canonical form adds to the same tray | U + E | as stated | V; E2E `test_a_tray_number_is_stored_in_its_canonical_form...` x5 |
| AC1 | tray number on other kinds | `create_document` for `inbound` and `exchange_out` with `S1`, ` S1 `, empty, blank, `Ｓ１` -> `InvalidInput` (Chinese), nothing created, no number burned; with `None` fine; `baseline` still needs a non-blank tray; inbound movements carry no tray tag | U | V |
| AC3 | scan | one scan = 1 piece, a re-scan of the same piece adds another line (baseline has no prefill, so never a "confirm"), `(30)12` still adds 1; scanner variants (`]C1` prefix, CRLF, `\x1d`, spaced brackets) work through the page; 400 + Chinese error for `hello`, empty, `(10)ABC`, bad date, unknown AI, 201 and 1,000,000 characters | U + E | as stated | V; E2E journey |
| AC3 | bind | unbound GTIN: 200 with panel (GTIN, lot, search, bind and 未建檔 forms), nothing added; search by name; bind adds the line and binds; the next scan adds directly; conflicts (GTIN taken, item has a GTIN) 409; unknown item / garbage 400; nothing half-bound; browser: panel, search, bind to B2002 | U + E | as stated | V; E2E journey |
| AC3 | unlisted item | reason `None`, empty, spaces, tab, ideographic space, 501 chars refused, nothing created (not even the placeholder); with a reason it shows as 未建檔品項 with the reason and in the tray; browser: required, whitespace, then accepted | U + E | `ReasonRequired` / 400 | V; E2E journey |
| AC3 | edit quantity | 1, 2, 99, 1,000,000 accepted; 0, -1, -100, 1,000,001, 1.5, "3", None, bool, NaN refused (service); form: " 7 " ok, 14 bad forms 400 with 「數量必須是 1 到」; old value kept; browser: `0, -2, 1.5, abc` refused, then 4 | U + E | as stated | V; E2E journey |
| AC3 | delete line | removes only that line; last line gone -> submit refused as empty, then works with a new scan; foreign / unknown line ids 404; browser deletes `LOTC` | U + E | as stated | V; E2E journey |
| AC3 | submit lock | add, add-unlisted (no placeholder created), set qty, delete, bind (no binding created), submit x5 all `AlreadySubmitted`; over HTTP 409 + Chinese message for scan / qty / delete / submit / unregistered / bind; ledger and tray unchanged; submitted page has no forms or scan input and links to the tray page; stale browser tabs refused for submit, qty edit, delete; replayed scan POST 409 | U + E | locked | Existing; V; E2E journey |
| AC3 | double submit | 5 more service submits; 3 more over HTTP (409); two service calls holding stale draft copies on a file DB; 6 simultaneous HTTP submits (one 303, five 409, no 500); two different baselines for one tray submitted at once add up; browser double-click and Back + reload | U + E | one set of movements | Existing; V; E2E |
| AC4 | tests: service layer (tray content right after submit, loose stock untouched) and HTTP smoke | n/a | – | present and green on the implementer's side (checked, not duplicated) | Existing |

## 2. Spec #1 user stories

| Story | Case | Type | Expected |
|-------|------|------|----------|
| 23 first-day baseline of a chosen tray | AC1-AC3 cases; browser journey | U + E | tray holds exactly what was scanned |
| 11-14, 16-18 (shared scan flow) | AC3 cases | U + E | same behaviour as inbound |
| 19 fixed warehouse list | baseline form offers only the two company warehouses (select options in the browser too) | U + E | `冠亞暫存倉`, `天誠寄存倉` |
| 25 edit before submit, locked afterwards | AC3 | U + E | see AC3 |
| 26 double click / resend | AC3 | U + E | single movements |
| 50 (related) where a tray is | `/trays` where column; tray moved to a hospital shows there | U | warehouse of the tray |
| 51 negative sums allowed | 期初 goes negative; a tray driven negative is shown red and does not block | U | as stated |
| 52 correction by reversing movement | `inventory.reverse` is not implemented yet (belongs to a later ticket); nothing in #5 edits movements | U | see 3 |
| 3 (shared) operator recorded | documents and movements store `created_by` | U | ids match |
| 7 (shared) Chinese UI | `<html lang="zh-Hant">` on baseline index, document page, `/trays`, tray page, empty and not-found states; nav entry 期初; every refusal message contains CJK | U + E | as stated |
| 1/2 (shared) login needed | every baseline / tray GET and POST anonymous -> 303 `/login`, nothing created; logged-out session loses access; in the browser too | U + E | as stated |

## 3. Global Constraints

| Constraint | Case | Type | Expected |
|-----------|------|------|----------|
| Movements append-only (ADR 0001) | `MovementRepo` public methods are exactly `add_many`, `get`, `sums`, `trays`; none named update/delete/remove/edit/modify/set/merge/clear; `trays()` and `tray_content()` called repeatedly leave the ledger identical; no `update(`/`delete(`/`insert(` in `repositories/movements.py`; later baselines, drafts and refused edits leave earlier rows identical tuple for tuple and only append; all new movements have no `reverses_id` | U | V |
| 出貨盤 is a tag, not a location | the warehouse table is unchanged (9 rows) after baselines; every movement's `from_wh` / `to_wh` is a seeded warehouse; the tray number is stored in `from_tray` / `to_tray`; a tray number is not accepted as a warehouse (`NotFound`); `/warehouses` still lists only the two company warehouses | U | V |
| Layering | `create_baseline`, `inventory.trays`, `inventory.tray_content` take `repos` first; `documents` and `inventory` import no `sqlalchemy` or repository submodules; `baseline_routes`, `tray_routes`, `document_flow` never reach `repos.<repo>` or the session | U (AST) | V (plus the extended #4 layering tests) |
| Auth on pages | see section 2 | U + E | V; E2E |
| Origin/CSRF on POST | all 7 baseline POST routes with 7 foreign / `null` / lookalike / port / scheme / foreign-with-good-Referer / foreign-Referer variants -> 403 and nothing created; no Origin and no Referer -> 403; same-origin Referer fallback -> 303; browser cross-site POST refused | U + E | V; E2E |
| Traditional Chinese UI | see section 2 | U + E | V; E2E |
| HTML escaping | payload `"><img src=x onerror=...>` as tray number on the index, document page (title and header), `/trays` (link and row), `?q=` echo and input, tray page (title, heading), refused-form re-render (value attribute); in lots, reasons and master names on the document and tray pages; browser: no `img[src=x]`, no `main script`, no dialog, title kept, heading shows the literal text | U + E | V; E2E |
| Robustness | document ids 0, -1, abc, 1.5, 99999999999999999999, unknown on all 7 POST routes and GET; JSON / binary / missing bodies; scan text 0 / 201 / 1 MB; tray path `/trays/`, `%00`, 5,000 chars, `%0A`, bad percent encoding, unknown warehouse; `q` 30,000 chars, `%00`, repeated, missing | U | no 500 |
| Concurrency | see AC1 numbering and AC3 double submit; plus 4 devices x 5 simultaneous scans into one baseline (20 lines, no loss); 6 submits + 6 readers of `/trays`, tray page and warehouse page at once (all 200, six trays) | U | V |
| Inbound unchanged | inbound documents still land in loose stock with no tray tag, show no 出貨盤 text, keep the override notice and the 查看 庫存 link; `/inbound/<baseline id>` and `/baseline/<inbound id>` are 404 for GET and all six POST routes; shared flow code did not change inbound numbering | U + E | V; E2E |
| Tests use in-memory SQLite where possible, no repository mocks | race tests use a migrated file DB and no instrumentation; E2E uses a fresh SQLite file per test | – | by construction |

## 4. E2E (real Chromium, `tests/e2e/test_ticket05_e2e.py`)

1. `test_full_baseline_journey_with_a_scanner_gun`: log in, upload the EC fixture, make two loose pieces of `LOOSE1` through a normal inbound (binding the real GTIN on the way). Open 期初 from the nav: heading, select options `冠亞暫存倉` / `天誠寄存倉`, 「尚無期初單。」. Empty tray number blocked by the browser; blank one refused by the server (「請輸入出貨盤編號」). Create ` S-01 ` for 冠亞暫存倉: `BASE-0001 草稿`, `期初 → 冠亞暫存倉・出貨盤 S-01`, scan input focused. Scan the real label twice (two rows), a raw `]C1`-style scan with `\x1d` and expiry, a spaced bracket scan; an unbound GTIN through the binding panel (search 「人工」, bind B2002) then recognised; an unlisted GTIN (browser `required`, whitespace refused, real reason -> 未建檔品項); edit quantity (`0, -2, 1.5, abc` refused, then 4); delete the `LOTC` row; open three stale tabs. Before submit: `/trays` 「尚無出貨盤。」 and the tray page 「尚無內容。」. Submit: `已送出`, no submit / edit / delete buttons, no scan input; stale tabs refused for submit, qty edit and delete; replayed scan POST 409. Tray content page rows `A1001 25M145 5`, `LOTB 1`, `B2002 Y1 2`, `UNREG... Z9 1`, no `LOOSE1`, no `LOTC`. `/trays` row `S-01 / 冠亞暫存倉 / 4 / 9`, link back, lookup `S-01` (trimmed), `S-99` -> 「找不到出貨盤 S-99。」. Warehouse page: `LOOSE1 = 2` row exactly as the inbound made it; the tray's stock is part of the warehouse; 天誠寄存倉 empty. 期初 list shows `BASE-0001 / 冠亞暫存倉 / S-01 / 已送出`.
2. `test_a_second_baseline_adds_and_the_same_number_in_another_warehouse_is_a_separate_tray`: `S1` filled twice in 冠亞暫存倉 (2 + 1 pieces) and once in 天誠寄存倉; `/trays` lists `S1` twice with their own counts, lookup `S1` lists both, each link shows its own rows; 期初 list newest first.
3. `test_double_clicking_submit_fills_the_tray_once`: dblclick submit, tray holds each lot once, Back + reload shows the locked page.
4. `test_html_in_the_tray_number_lots_and_reasons_is_inert_in_a_real_browser`.
5. `test_every_hand_typed_tray_number_can_be_opened_from_the_listing_in_a_real_browser` x24 (see AC2 rows); now 24 numbers incl. hybrids `...`, `.%2e`, `%2e.`, `%2e`, `%2E%2E`, `S1.`, `..%2f`, `S1/..`, `/..`, `..\\`; plus `test_a_tray_number_is_stored_in_its_canonical_form...` x5 and `test_the_direct_tray_urls_work_on_a_real_server`.
6. `test_anonymous_visitors_and_a_logged_out_session_are_sent_to_login`, `test_a_cross_site_post_to_baseline_is_refused_by_the_server`, `test_the_pages_are_traditional_chinese_and_the_nav_leads_to_baseline_and_inbound_still_works`.

## 5. Defects

1. **(Fixed in 5c7399c, re-verified: unit and E2E all pass.) A tray number made of dot segments cannot be opened from any link, and `S1/../S2` opens another tray.** Tray numbers `..`, `.`, `S1/../S2`, `./S1`, `a/./b`, `a/..` pass `clean_tray_no` (any text up to 50 characters without control characters is accepted), but the templates build `/warehouses/<wh>/trays/<tray_no | urlencode>` and Jinja's `urlencode` keeps `/` and `.`. A browser resolves `/warehouses/冠亞暫存倉/trays/..` to the warehouse page `/warehouses/冠亞暫存倉/`, `.` to `/warehouses/冠亞暫存倉/trays/`, and `S1/../S2` to the content page of tray S2, so the tray's own content page is unreachable from the finished document, from `/trays` and from the `?q=` lookup. Spec: 「之後可查看任一出貨盤目前在哪、裝了哪些批號各幾件」. Failed before the fix: unit `test_tray_links_never_contain_dot_segments_a_browser_would_resolve_away` (6 cases), E2E `..`, `.`, `S1/../S2`, `./S1`. Fix: `tray_url` filter (whole number percent-encoded including `/`; all-dot numbers go to `/trays/?no=…`). Location: `app/templates/tray.html` / `trays.html` / `documents/detail.html` (the three `urlencode` links) and the `{tray_no:path}` route in `app/web/tray_routes.py`; either encode `.`-only segments and `/` (`urlencode` with a custom filter, or `quote(safe="")`), reject such numbers in `inventory.clean_tray_no`, or link to the page with `?tray=`. Severity: low (tray numbers are physical labels like `S-01`), but silent wrong-tray display for `x/../y` is the worst case.

## 6. Observations (not asserted as failures)

- The warehouse page `/warehouses/<company>` shows the whole warehouse (loose stock plus every tray's stock), unchanged from #4; there is no marker for which part sits in a tray. The loose-stock view (`content(wh, tray=None)`) is untouched by baselines. Tests assert this explicit behaviour.
- (Closed in 5c7399c) `create_document("inbound", ..., tray_no="X")` used to be able to submit an inbound into a tray; it is now refused for inbound and exchange_out.
- Tray numbers are NFKC-normalised, zero-width characters (U+200B-D, FEFF) removed and trimmed since 5c7399c; case is still significant (`S1` and `s1` are different trays) and inner double spaces are kept. Soft hyphen, word joiner, LRM and RLO are still accepted verbatim (asserted as current behaviour in `test_other_invisible_characters_are_not_stripped_observation`); a tray `S1` + RLO would display like `S1` but be another tray.
- Stored tray numbers written before the normalisation (none in a fresh PoC database) would not match lookups; irrelevant for this throw-away PoC.
- If a URL carries both a path tail and `?no=`, `?no=` wins.
- The same tray number can be baselined in two warehouses (and `/trays` then shows the one tray in two places); there is no warning, and the spec has no rule yet (ticket #6/#7 introduce the loan checks).
- A tray exists only through its stock: a tray whose lots net to zero vanishes from `/trays`; its content page is then 「尚無內容。」.
- Double-clicking 開立期初單 creates two documents (the spec only requires idempotent submit).
- Lookup `?q=` is an exact, case-sensitive match on the trimmed number.
- The document list shows the newest 50 documents only.
- 期初 is a source location, so its content goes negative as baselines are submitted; by design (stories 23, 51).
- TestClient decodes the request path twice, so tray numbers with percent sequences (`50%25`, `%2e%2e`) cannot be followed with it; the browser E2E (one decode, as uvicorn does) covers them and they pass.
- Malformed ids (`/baseline/abc`, ids over 2^31) answer with FastAPI's English JSON 422; the 404 page is rendered without the nav (as in #4).
- `inventory.reverse` (story 52) does not exist yet, so no reversal test is possible for baselines.

## 7. Review of the implementer's edits to the #4 verification tests (commit f5a70c8 and following)

| Edit | Verdict |
|------|---------|
| `test_only_inbound_documents_can_be_submitted_with_submit_simple` renamed `..._inbound_and_baseline_...`, now builds an `exchange_out` document | Legitimate. #5 makes `baseline` a submittable kind, so using it as the "unsupported kind" example was no longer valid; the test still proves that other kinds are refused with `InvalidInput`. |
| `MovementRepo` public method set `{"add_many","get","sums"}` -> adds `"trays"` | Legitimate and not weakened: the banned-name loop (update/delete/remove/set/edit/modify/merge/clear/truncate) is kept; `trays` is a read-only `select`; the new V tests additionally prove it leaves the ledger untouched and that the module contains no `update(`/`delete(`/`insert(`. |
| `pure` helper set gains `clean_tray_no` | Legitimate: it is a pure text validator like `parse_qty`; the "repos first" rule still applies to the new `trays`, `tray_content` and `create_baseline` (checked again in V). |
| `test_pages_only_call_services` parametrised over `baseline_routes`, `document_flow`, `tray_routes` as well | A strengthening: the shared flow module and both new routers are held to the same layering rules. |
| (5c7399c) `("１２３", "１２３")` -> `("１２３", "123")` in `test_tray_numbers_are_trimmed_and_otherwise_kept_verbatim` | Legitimate. It is the direct consequence of the NFKC rule the coordinator asked for (full-width digits are the same tray as ASCII); the other 13 rows still assert that trimming leaves everything else verbatim, and the new tests cover NFKC itself and that the old spelling still finds the tray. The test name is now a little inexact, nothing else. |

No assertion about numbering, locking, append-only behaviour or escaping was removed or loosened. The inbound templates were moved to `documents/detail.html`; the unchanged #4 tests (`test_web_inbound.py`, the #4 verification and E2E suites) all still pass.

## 8. Notes

- Race tests make requests meet on a `threading.Barrier`; no repository method is wrapped.
- Browser E2E needs `uv run playwright install chromium`; each E2E test starts its own uvicorn on a free port with a fresh migrated SQLite file.
- Run: `uv run pytest -v` (everything), `uv run pytest tests/verification/test_ticket05_unit.py`, `uv run pytest -m e2e tests/e2e/test_ticket05_e2e.py`.
