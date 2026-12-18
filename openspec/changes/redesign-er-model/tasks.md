# Tasks

## 1. 領域文件

- [ ] 1.1 新增 `docs/adr/0002-單據明細為庫存唯一來源.md`（取代 0001：已送出明細加總、直接編輯加修訂紀錄、不沖銷），並在 0001 開頭標註「已由 0002 取代」。驗證：兩份 ADR 互相連結。
- [ ] 1.2 更新 `GLOSSARY.md`：新增調撥單、消耗單、換貨單、期初單、範本版本、實體盤、散貨、修訂紀錄；列立軒倉為公司倉（即訪談紀錄的「勵萱倉」）；刪除「異動紀錄」或改指向單據明細。驗證：spec 中的中文詞彙在 GLOSSARY 都查得到。

## 2. 資料結構與 migration

- [ ] 2.1 依 design D1 改寫 `app/models.py`：刪除 `Movement`、`GtinBinding`、`Warehouse.paired_with`；新增 `Lot`、`TrayTemplate`、`TemplateVersion`、`TemplateLine`、`Tray`、`DocumentLineRevision`；以 `polymorphic_on=kind` 定義 7 種單據子類別。驗證：`uv run python -c "import app.models"` 成功。
- [ ] 2.2 刪除 `alembic/versions/0001`~`0005`，新增 `0001_initial` 建立全部表、索引（`documents(status)`、`document_lines(document_id)`、`document_lines(item_code, lot_no)`、`items(gtin)`、退回單一來源單的 partial unique index）與 10 個倉。改寫 `tests/test_migration.py`、`tests/test_seed.py`。驗證：兩個測試在 SQLite 通過，`alembic upgrade head` 後 `alembic check` 無差異。
- [ ] 2.3 更新 `app/seed.py`（新增立軒倉、移除配對）。刪除 `repositories/movements.py`、`repositories/gtins.py`，以及只測舊異動帳與沖銷的測試（`tests/test_reverse_races.py`，及 `tests/verification/`、`tests/e2e/` 中 ticket 12 的沖銷部分）。驗證：`grep -rn "Movement\|GtinBinding\|reverses_id" app tests` 無結果。

## 3. 品項與批號（spec: item-catalog）

- [ ] 3.1 `ItemRepo`、`LotRepo`：品項 CRUD、GTIN 選填且可重複（`items.gtin` 不設 UNIQUE）、原廠只能是原廠倉、批號首次建立後效期不可變。先寫 `tests/test_svc_catalog.py` 的對應 scenario。驗證：測試通過。
- [ ] 3.2 改寫 `services/catalog.py`：`resolve_scan` 改依 `items.gtin` 查詢，回傳零到多個品項；查不到時由倉管手選並可記下 GTIN（移除 `UNREG-` 暫存品項）；同批號不同效期時拒絕；EC 匯入的新品項原廠留空。改寫 `tests/test_svc_scan.py`。驗證：測試通過，`tests/test_gs1.py` 不變且通過。
- [ ] 3.3 品項頁：設定原廠、編輯 GTIN、標示原廠待補。改寫 `tests/test_web_items.py`。驗證：測試通過。

## 4. 範本與實體盤（spec: tray-templates）

- [ ] 4.1 `TemplateRepo`、`TrayRepo` 與 service：建立範本、新增版本（舊版不可修改、已設定原廠的品項須同一原廠、未設定者自動帶入）、依日期取得有效版本、建立實體盤（範本、所屬公司倉）。驗證：新的 `tests/test_svc_templates.py` 通過。
- [ ] 4.2 範本與實體盤管理頁（手動建立，Excel 匯入待使用者提供範例檔）。驗證：新的 `tests/test_web_templates.py` 走完「建範本 → 加版本 → 建盤」。

## 5. 庫存計算（spec: stock-ledger）

- [ ] 5.1 依 design D3 實作 `StockRepo`：取得 v_stock 查詢、依倉查、依盤查（含所在倉）、依批號查分佈，負數照列。改寫 `services/inventory.py` 改用 `StockRepo`。驗證：新的 `tests/test_svc_stock.py` 以手建的已送出單據，涵蓋 spec 的所有 scenario（含草稿與丟棄單據不計入）。
- [ ] 5.2 範本比對：依版本列出盤的缺件與多出，含歷史時點。驗證：`tests/test_svc_templates.py` 新增的比對 scenario 通過。
- [ ] 5.3 倉庫庫存頁與盤內容頁（`web/warehouse_routes.py`、`web/tray_routes.py`），負數加標示。驗證：web 測試通過。

## 6. 單據核心（spec: stock-documents）

- [ ] 6.1 `services/documents.py`：建立草稿時驗證種類與方向、草稿明細 CRUD、丟棄、送出只成功一次（送出時鎖盤）。暫時的單號產生器格式為 `<種類>-<YYYYMMDD>-<流水號>`，集中在單一函式；`ec_number` 可選填與查詢。改寫 `tests/test_svc_*_drafts.py`、`tests/test_document_races.py`。驗證：測試通過，含並行送出的情境。
- [ ] 6.2 修訂紀錄：已送出單據的明細新增、修改、移除時，寫入 `document_line_revisions`，理由必填。依 design D5 實作鎖定判斷。驗證：新的 `tests/test_svc_revisions.py` 涵蓋各種鎖定 scenario（含借出單有退回單仍可編輯、退回後再借出則鎖定） 與並行編輯。

## 7. 各種單據流程（spec: stock-documents）

- [ ] 7.1 入庫單：來源原廠、目的公司倉由倉管選擇；首次入庫自動填入品項原廠，與既有原廠不同時提醒不阻擋。改寫 `tests/test_svc_inbound.py`、`tests/test_web_inbound.py`、入庫頁。驗證：測試通過。
- [ ] 7.2 借出單：盤不在所屬公司倉時拒絕、帶入盤內容、依效期建議散貨補件（限同一公司倉）、一年內到期需填理由、帶入內容過期時拒絕送出。改寫 `services/loans.py`、`tests/test_svc_loans.py`、`tests/test_loan_races.py`、`tests/test_loan_rule_races.py`、`tests/test_web_loans.py`。驗證：測試通過。
- [ ] 7.3 退回單與消耗單：綁定借出單或醫院倉的期初單（一對一，丟棄的除外；批號與來源單不同時不阻擋）、送出時自動產生消耗單、退回單或來源單編輯後重建消耗單（design D6）。改寫 `services/returns.py`、`tests/test_svc_returns.py`、`tests/test_return_races.py`。驗證：測試通過，含「全數退回不產生消耗單」的情境。
- [ ] 7.4 調撥單：盤到盤、限同一公司倉、兩盤都在倉內。新增調撥頁與 `tests/test_svc_transfer.py`、`tests/test_web_transfer.py`。驗證：測試通過。
- [ ] 7.5 換貨單（目的倉由倉管選擇，預設帶品項原廠）與期初單（可指定盤與醫院倉）。改寫 `tests/test_svc_exchange.py`、`tests/test_svc_baseline.py`、`tests/test_baseline_races.py` 與對應的 web 測試。驗證：測試通過。
- [ ] 7.6 已送出單據的編輯畫面：可編輯時顯示編輯按鈕與理由欄，鎖定時顯示原因；單據頁顯示修訂紀錄。驗證：web 測試涵蓋編輯成功與鎖定兩種情況。

## 8. 補貨（spec: replenishment）

- [ ] 8.1 `ReplenishmentRepo` 與 service：未下單消耗單依原廠與品項加總（含「原廠未設定」分組）、標記已下單、在清單上為未設定的品項指定原廠、重建時回傳與已下單數量的差異。驗證：新的 `tests/test_svc_replenishment.py` 通過。
- [ ] 8.2 補貨清單頁（依原廠分組，含「原廠未設定」、標記已下單），以及退回單編輯後的差異警告。驗證：web 測試通過。

## 9. 追溯、對帳與佐證（spec: stock-ledger、evidence）

- [ ] 9.1 批號追溯頁改為列出含該批號的已送出單據、時間、來源與目的、修訂紀錄與目前分佈，並移除沖銷 UI。改寫 `services/` 中的 trace、`tests/test_svc_trace.py`、`tests/test_web_lots.py`。驗證：測試通過。
- [ ] 9.2 EC 對帳改讀 `StockRepo`（各倉、各品項加總，不分盤與批號），行為不變。改寫 `tests/test_svc_reconcile.py`、`tests/test_reconcile_races.py`。驗證：測試通過。
- [ ] 9.3 照片可附在任何種類的單據、回饋與操作紀錄沿用、匯出包含新表（含修訂紀錄）。改寫 `tests/test_svc_photos.py`、`tests/test_photo_races.py`、`tests/test_svc_evidence.py`。驗證：測試通過。

## 10. 整合驗證與專案文件

- [ ] 10.1 依新流程重寫 `tests/verification/` 與 `tests/e2e/`，劇本為：入庫 → 建範本與盤 → 借出（帶入與補件）→ 醫院更正批號 → 退回 → 消耗與補貨 → 急件調撥 → 再次借出，並對照 `docs/acceptance-scenarios.md` 更新其中與舊模型衝突的段落。驗證：`uv run pytest -v` 全部通過。
- [ ] 10.2 更新 `CLAUDE.md` 的 Architecture 段落（庫存來源、單據種類、盤與範本、修訂紀錄）與 README 的上線步驟（清空資料庫、期初單）。驗證：文件內容與 `app/` 一致，`tests/test_deploy_files.py` 通過。

## Workflow follow-up

- 使用者提供單號格式後，替換 6.1 的單號產生器。
- 使用者提供範本 Excel 範例檔後，另開 change 實作範本匯入。
- 部署前依 design 的 Migration Plan 清空或重建 Supabase 資料庫。
- 實作與審查完成後，archive 此 change。
