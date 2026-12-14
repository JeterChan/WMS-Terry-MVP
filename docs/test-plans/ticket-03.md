# Test plan: ticket #3「品項主檔匯入」 (spec #1)

Independent verification. U = Unit (service-level on in-memory SQLite, or HTTP-level via TestClient), E = E2E (real uvicorn + migrated SQLite file + headless Chromium via Playwright, `pytest -m e2e`).
"Existing" = implementer's tests (`tests/test_svc_catalog.py`, `tests/test_web_items.py`); "V" = `tests/verification/test_ticket03_unit.py`; "E2E" = `tests/e2e/test_ticket03_e2e.py`.
Fixtures use the real EC header (33 columns, last column 序號, from `tests/fixtures/ec_report.csv`), built as cp950 CSV, UTF-8-BOM CSV, and xlsx with title rows above the header, thousands separators and blanks.

## 1. Acceptance criteria of #3

| # | Criterion | Case | Type | Expected | Where |
|---|-----------|------|------|----------|-------|
| AC1 | xlsx and CSV supported | real fixture CSV; xlsx with title rows; extension matching is case-insensitive; .xls/.txt/.pdf/no extension refused | U | parsed rows; refusal message 「只支援 xlsx 或 CSV 檔案」 | Existing; V |
| AC1 | CSV tries UTF-8 (BOM) first | UTF-8-BOM file; BOM not glued to first header cell; UTF-8 without BOM | U | same rows | Existing (real fixture); V |
| AC1 | cp950 fallback | full 33-col cp950 CSV equals the UTF-8 parse; bytes are not valid UTF-8 (fallback truly used) | U | identical rows | V |
| AC1 | Undecodable CSV (UTF-16, junk bytes) | parse | U | `ReportFormatError` 「CSV 編碼無法辨識」, no crash | V |
| AC1 | Quoted comma/newline in a field, CRLF | parse | U | field intact | V |
| AC2 | Header = row containing 品項編碼 | title/blank rows above header (xlsx); header at row 101 found, row 152 refused; no header | U | rows found / friendly 「找不到含「品項編碼」的表頭列」 | Existing; V |
| AC2 | Reads only code, name, spec and 5 tracked warehouse columns | `qty_by_warehouse` keys equal the 5 names; dataclass has only 4 fields | U | exact sets | Existing; V |
| AC2 | Other columns incl. 序號 ignored | garbage text in 序號/合計/冠亞倉/不合格品倉 | U | no error, values untouched | V |
| AC2 | 序號 never used as the code; rows with blank code skipped | blank-code row with 序號 set | U | skipped | V |
| AC2 | Missing tracked columns | header lacks warehouses | U | zeros | V |
| AC2 | Header must contain 品項名稱 (re-verification) | csv/xlsx/HTTP/browser without it | U + E | 「表頭缺少「品項名稱」欄」, 400, nothing changed | V; E2E |
| AC4 | Missing 規格 column keeps stored specs (re-verification) | csv/xlsx/HTTP/browser: name updates, existing spec kept, new item gets ''; present-but-blank 規格 column still blanks | U + E | as stated | V; E2E |
| AC1 | xlsx read completely whatever `<dimension>` says (re-verification) | ref = A1, A1:A1, A1:B2, absent, A1:XFD1048576, A1:ZZ99999; width cap 200 still enforced when tag lies small; exactly 200 cols with lying tag read | U | all rows, < 10 s | V |
| AC3 | Thousands separators read | "1,234", "12,345,678", "1,234.0", xlsx numbers/floats/strings, cp950 + commas on all 5 columns | U | ints | Existing; V |
| AC3 | Blank = 0 | "", "   ", None | U | 0 | Existing; V |
| AC3 | Non-numeric tracked quantity | 「很多」「12 pcs」 | U + E | friendly 「數量欄位不是數字」 (400), nothing imported | Existing; V; E2E |
| AC3 | Infinite-looking quantity ("inf", "1e999") | parse, HTTP, browser | U + E | friendly error 400 (not unhandled `OverflowError`/500); fixed in 5f10ae2 | V; E2E |
| AC3 | Quantities are whole numbers only (re-verification) | refused: "1.9", "1.5", "1_000", "1e3", "0x10", "inf", "nan", "+5", full-width/Arabic digits, >12 digits, xlsx floats 1.9/0.5; accepted: "1.0", "1,234.00", "-5", "007", xlsx 1000.0/1e3; garbage in untracked columns still ignored | U + E | `ReportFormatError` 「數量欄位不是數字」 / 400 | V; E2E |
| AC4 | 「新增 N、更新 M」 after upload | real CSV, cp950 CSV, xlsx via HTTP | U + E | 「匯入完成：新增 2、更新 0」 etc. | Existing; V; E2E journey |
| AC4 | Re-upload updates name and spec | service + HTTP + browser: changed name/spec, blanked spec, items absent from 2nd file untouched, identical re-import = all updates | U + E | counts and displayed values | Existing; V; E2E journey |
| AC4 | CSV and xlsx of the same report give same master | parse equality, import counts | U | (2,0) then (0,2) | V |
| AC4 | Code is the key | case-sensitive distinct, leading zeros kept, numeric xlsx codes → "12345" (no ".0"), duplicate code in one file does not crash (last wins) | U | as stated | V |
| AC4 | Bad file changes nothing, atomic | bad row late in the file after good rows | U + E | 400, previous items unchanged | V; E2E |
| AC4 | Persisted | commit roundtrip; fresh GET shows data | U + E | rows present | Existing; V; E2E |
| AC5 | Search by code or name | case-insensitive substring on code, on name; spec-only text does not match; empty/blank query lists all ordered by code; no match message 「找不到符合「…」的品項」 | U + E | exact code lists | Existing; V; E2E |
| AC5 | LIKE wildcards literal | "_", "%", "\\" | U | only literal matches | V |
| AC5 | Query echoed in the box; HTML-escaped | `<b>`, `<script>` in query and in item names | U + E | no live markup, no script run | V; E2E |
| AC5 | Page limit 200 does not hide items from search | 250 items | U | list 200, search finds #250 | V |
| AC6 | Service-layer tests cover cp950 + thousands, reimport update | see AC1, AC3, AC4 | U | | Existing; V |
| AC6 | HTTP smoke covers upload flow | login redirect, upload, search, errors | U | | Existing; V |

## 2. Spec #1 user stories

| Story | Case | Type | Expected |
|-------|------|------|----------|
| 8 Upload EC report to build master (code, name, spec) | AC2/AC4 cases | U + E | items listed after upload |
| 9 Re-upload updates existing name/spec | AC4 cases | U + E | updated values, counts |
| 10 xlsx/CSV (UTF-8 or cp950), thousands separators, blanks | AC1/AC3 cases | U + E | all readable; cp950 CSV uploaded in browser lists decoded Chinese |
| 7 (shared) Chinese UI | `<html lang="zh-Hant">`, labels, errors in Chinese | U + E | |
| 1/2 (shared) page needs login | anonymous GET/POST `/items`, `/items/import` | U + E | 303 → `/login`; anonymous POST creates nothing; logged-out session loses access |
| Nav 「品項」 | nav link `/items` on home; click from nav in browser | U + E | page opens |

## 3. Global Constraints

| Constraint | Case | Type | Expected |
|-----------|------|------|----------|
| Layering: only `app/repositories/` queries | AST: no sqlalchemy query names/`.execute` outside repositories (shared ticket-02 scan also covers new files); `catalog.py` imports no sqlalchemy/repo submodules and never touches `.session` | U | V |
| Services take `repos` first | `import_items`, `search_items`; `parse_ec_report(data, filename)` is the pure parser (no data access) | U | V |
| Page layer only calls services | `items_routes.py` makes no `repos.<repo>.…` call, does not import `Item`, calls `catalog.search_items/parse_ec_report/import_items` | U | V |
| Repository exposes no delete for items | `ItemRepo` has no `delete*/remove*` | U | V |
| Auth on pages | see §2 | U + E | |
| Origin/CSRF on POST | `/items/import` with foreign, `null`, lookalike, missing Origin → 403 and nothing imported; same-origin Referer fallback → 200 | U | V |
| Upload cap 10 MB | exactly 10 MiB accepted (HTTP), +1 byte refused 「檔案超過 10 MB 上限」; parser boundary; 11 MB in browser; Content-Length lie / streaming cut-off | U + E | Existing; V; E2E |
| Zip-bomb checks | genuine compressed bombs: total uncompressed > 50 MB, ratio > 100 for a > 10 MB member; sub-10 MB sheet not falsely flagged; forged central directory sizes | U | Existing; V (HTTP too) |
| 20,000 rows / 200 columns | 20,000 ok / 20,001 refused (CSV, xlsx; blank rows count); 200 cols ok / 201 refused (header, data row, xlsx); trailing empty columns ignored; 20,000-row import + re-import completes < 60 s | U | Existing; V |
| defusedxml | `openpyxl.xml.DEFUSEDXML` is True; XXE with `file://` refused and does not leak content; billion-laughs refused < 5 s | U | V |
| Garbage input never 500 | junk/truncated bytes for .csv and .xlsx, empty file, no file part, wrong field name, non-multipart | U | 400/422 with Chinese message, nav intact | V |
| Tests use in-memory SQLite, no repo mocks, no movement-count assertions | all tests | – | by construction |

## 4. Known observations (not asserted as failures)

- Only the workbook's active sheet is read.
- A NUL character in a code is accepted (SQLite fine; PostgreSQL text rejects NUL, untestable here).
- Items page lists at most 200 rows with no truncation notice.
- Quantities above 12 digits are refused; xlsx cannot store `inf` (openpyxl writes it empty), so that case is tested only via CSV.
- Resolved after commit 5f10ae2: `inf`/`1e999` 500, wrong `<dimension>` truncation, missing 品項名稱 silently blanking names, fractional/underscore quantities accepted.

## 5. Notes

- Browser E2E needs `uv run playwright install chromium`; `fresh_server` gives an empty DB for exact counts, `live_server` is shared and tests use unique code tags.
