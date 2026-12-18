# Proposal: 重新設計 ER model

## Why

現行 PoC 的資料模型是為了驗證批號追蹤而設計：批號只是單據行與異動紀錄上的字串欄位，出貨盤只是標籤，出貨盤範本（套）不存在，異動紀錄只能新增、記錯就沖銷。和倉管討論後發現，這個模型撐不起正式版，例如範本改版、急件跨盤調撥、醫院點收後修改特材單、補貨向哪個原廠下單。PoC 要作為正式版的基礎，所以趁還沒有正式資料的時候，把 ER model 從頭重訂一次，避免日後大改資料庫。

## What Changes

- **BREAKING** 整個資料庫結構重訂，舊資料表（`movements`、`gtin_bindings` 等）移除，Alembic migration 鏈重新起算。舊資料不搬移。
- 品項主檔：`items` 新增 `gtin`（選填的查詢用條碼，一個品項最多一個，不檢查重複）與 `supplier_wh`（進貨原廠，選填，首次入庫自動填入）。新增 `lots`（品項＋批號為複合主鍵，記錄效期與製造日期）。序號品把序號記在批號欄，數量恆為 1。
- 新增出貨盤範本與實體盤：範本（`tray_templates`）可以改版（`template_versions`、`template_lines`）。實體盤（`trays`）指向一個範本，並屬於一個公司倉（`home_wh`）。
- 單據統一成一張 `documents` 表，用 `kind` 區分 7 種：入庫、借出、退回、消耗、調撥、換貨、期初。明細行記錄來源盤與目的盤。
- **BREAKING** 庫存的唯一來源，從「只能新增的異動紀錄」改成「已送出單據的明細」。`v_stock` 依倉＋盤＋品項＋批號加總。記錯不再開沖銷單，而是直接編輯已送出的單據，並寫入修訂紀錄（`document_line_revisions`）。
- 編輯期限：同一個盤有後續單據送出後，前一張單鎖定。借出單有退回單時仍可更正，並重建消耗單。
- 消耗單在退回單送出或編輯、或其來源單被編輯時，由系統自動產生或重建。補貨清單由消耗單算出，依原廠分組，並可在消耗單上標記已下單。
- 倉庫主檔：新增立軒倉（公司倉，即訪談紀錄的勵萱倉），移除原廠倉與公司倉的配對（`paired_with`）。入庫的目的倉由倉管選擇。
- `documents` 新增 `ec_number`，用來和 EC 逐單對帳。`users` 新增 `role`。
- 照片、回饋、操作紀錄沿用，並保留寫入這三張表的功能。

## Capabilities

### New Capabilities

- `item-catalog`：品項、GTIN、原廠與批號主檔，以及掃描 GS1 條碼解析到品項與批號。
- `tray-templates`：出貨盤範本與版本、實體盤，以及實體盤和範本的差異比對。
- `stock-documents`：7 種單據的種類、倉與盤的方向、草稿到送出的生命週期、送出後編輯與鎖定、修訂紀錄、自動產生的消耗單，以及 EC 單號。
- `stock-ledger`：倉庫主檔、`v_stock` 庫存計算，以及依盤、依倉、依批號的查詢與追溯。
- `replenishment`：由消耗單算出補貨清單，依原廠分組，並標記已下單。
- `evidence`：照片、回饋、操作紀錄的保存與匯出。

### Modified Capabilities

（目前 `openspec/specs/` 下沒有既有 spec。）

## Impact

- `app/models.py`、`app/seed.py`、`alembic/versions/` 全部重寫。
- `app/repositories/`：`movements.py`、`gtins.py` 移除。新增 lots、trays、templates、revisions 相關 repository。
- `app/services/`：`inventory.py`（改成讀 `v_stock`）、`documents.py`、`loans.py`、`returns.py`、`catalog.py`、`reconcile.py` 大幅修改。`reverse()` 移除。
- `app/web/`：`lot_routes.py`（沖銷 UI 移除）、`tray_routes.py`、`baseline_routes.py`、`exchange_routes.py` 隨單據模型修改。新增範本與實體盤管理頁、調撥單頁、補貨清單頁。
- 測試：大部分 `tests/test_svc_*.py`、`tests/test_*_races.py`、`tests/verification/`、`tests/e2e/` 需要依新模型重寫。`tests/test_gs1.py`、`tests/test_deploy_files.py`、`tests/test_auth.py` 大致不變。
- 文件：ADR 0001 改由新的 ADR 取代，`GLOSSARY.md` 新增調撥單、消耗單、範本版本、修訂紀錄等詞彙，並註明立軒倉即訪談紀錄的勵萱倉。`CLAUDE.md` 的架構段落也要更新。
- 部署：Render 與 Supabase 若已經有試用資料，上線新版前要清空資料庫，或另建新的 Supabase 專案。
