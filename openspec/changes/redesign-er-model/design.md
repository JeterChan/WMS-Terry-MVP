# Design

## Context

現行 PoC（見 proposal.md「Why」）的模型：`movements` 是只能新增的異動帳（ADR 0001），`documents` 單表加 `kind`，批號與效期以字串散落在 `document_lines` 與 `movements`，出貨盤只是 `tray_no` 字串，GTIN 在獨立的 `gtin_bindings`。分層規則不變：`web -> services -> repositories -> DB`，只有 repositories 寫 SQL。正式環境是 Supabase Postgres，開發與測試用 SQLite，兩者都要支援。

本系統與 EC 雙軌並行，不取代 EC。帳務與請款以 EC 為準，本系統追求的是「實物在哪裡」的真相。

## Goals / Non-Goals

**Goals:**
- 一次訂出可作為正式版基礎的 ER，日後的擴充都是加表或加欄，不必重構既有表。
- 庫存只有一個來源，不會出現兩處數量不一致。
- 記錯時可以直接修正，修正歷史可查。

**Non-Goals:**
- 舊 PoC 資料搬移。
- 實體儲位（貨架）、組（手術情境組合）、多角色權限控管、EC 自動串接。
- 庫存彙總表或快取（等效能真的不足再做）。

## Decisions

### D1. ER 總覽

```
warehouses(code PK, kind)                       kind: supplier/company/hospital/consumed/opening
users(id PK, username UQ, display_name, password_hash, session_version, role DEFAULT 'warehouse')

items(item_code PK, name, spec, gtin NULL, supplier_wh FK->warehouses NULL)   -- supplier_wh NULL：EC 匯入後待補，首次入庫自動填入；gtin 有一般索引
lots(item_code FK, lot_no, exp_date NULL, mfg_date NULL, PK(item_code, lot_no))

tray_templates(template_code PK, name)
template_versions(template_code FK, version, effective_from, note, PK(template_code, version))
template_lines(template_code, version, item_code FK, qty>0, PK(template_code, version, item_code))
trays(tray_no PK, template_code FK, home_wh FK->warehouses, active)

documents(id PK, kind, number UQ, status, from_wh FK, to_wh FK, tray_no FK NULL,
          ref_doc_id FK->documents NULL, ec_number NULL,
          replenish_ordered_at NULL, replenish_ordered_by NULL,
          created_by, created_at, submitted_at NULL)
document_lines(id PK, document_id FK, item_code, lot_no, FK(item_code, lot_no)->lots,
               qty>0, from_tray FK NULL, to_tray FK NULL,
               source (prefill/scan/manual), expiry_reason NULL, created_at)
document_line_revisions(id PK, document_id FK, line_id NULL, action (add/update/remove),
               before JSON NULL, after JSON NULL, reason, edited_by, edited_at)

photos / feedback / activity_log：欄位沿用現行
```

`tray_no IS NULL` 代表散貨。`kind` 的 7 個值與各自的方向，見 `specs/stock-documents`。

### D2. 單表加 `kind`（Single Table Inheritance）

7 種單據的共同欄位佔絕大多數，專屬欄位只有 `ref_doc_id`（退回單、消耗單）與 `replenish_ordered_*`（消耗單）。程式端以 SQLAlchemy `polymorphic_on=kind` 對應各子類別。

替代做法是每種單據一張表，或共同表頭加子表（Class Table Inheritance）。每種一張表會讓 `v_stock` 需要 UNION 7 張表；子表在專屬欄位這麼少時是多餘的 JOIN。日後某種單據的專屬欄位變多時，再為它加一對一子表，不必改 `documents`。

### D3. 庫存由已送出明細加總，取代 ADR 0001 的異動帳

```sql
SELECT wh, tray_no, item_code, lot_no, SUM(delta) AS qty FROM (
  SELECT d.to_wh   AS wh, l.to_tray   AS tray_no, l.item_code, l.lot_no,  l.qty AS delta
    FROM document_lines l JOIN documents d ON d.id = l.document_id WHERE d.status = 'submitted'
  UNION ALL
  SELECT d.from_wh, l.from_tray, l.item_code, l.lot_no, -l.qty
    FROM document_lines l JOIN documents d ON d.id = l.document_id WHERE d.status = 'submitted'
) x GROUP BY wh, tray_no, item_code, lot_no HAVING SUM(delta) <> 0
```

這段查詢放在 repository（`StockRepo`），以 SQLAlchemy Core 撰寫，SQLite 與 Postgres 共用同一份。不建資料庫 VIEW，以免同一個定義在 migration 與程式碼中各寫一份。日後若需要彙總表，只替換 `StockRepo` 的內部實作。

替代做法是另存 `stock` 數量表：查詢快，但數量與單據兩處要同步，而且無法追溯。保留 `movements` 異動帳也可以，但會與明細重複，記錯時需要沖銷，追溯結果也會偏離實物（見下一節）。

### D4. 送出後直接編輯，加上修訂紀錄，不開沖銷單或更正單

醫院點收時發現特材單不符，代表實物從一開始就是 X124。直接修改明細，追溯查詢會回答「X124 自借出日起就在醫院」，與實物一致。沖銷或更正單會回答「X124 在更正日才出去」，與實物不符。誰、何時、改了什麼，由 `document_line_revisions` 回答。

編輯、刪除、新增明細時，在同一個 transaction 內寫一筆修訂紀錄，`before` 與 `after` 存明細的快照（品項、批號、數量、來源盤、目的盤）。

### D5. 鎖定規則與並行控制：以 `trays` 的資料列當作鎖

會改變某個盤內容的操作，都先鎖住該盤在 `trays` 的資料列：送出、編輯已送出單據、重建消耗單。Postgres 用 `SELECT ... FOR UPDATE`，SQLite 本來就只允許一個寫入者。鎖住後才檢查「是否已有後續單據」與「借出單帶入的內容是否過期」。這樣可以防止兩個並行操作同時讀到「沒有後續單據」而都成功。

各單據可否編輯的判斷規則：

- 借出單、期初單：有退回單仍可編輯，編輯後重建消耗單；同一盤有晚於其退回單（含該退回單衍生的消耗單除外）的其他已送出單據時，不可編輯。
- 其他帶盤的單據：同一盤有 `submitted_at` 更晚的已送出單據時，不可編輯。
- 消耗單：不可直接編輯。
- 不帶盤的單據（入庫、換貨、散貨期初）：一律可編輯。造成的負數庫存，由庫存查詢的負數標示揭露。

### D6. 消耗單由退回單衍生，在同一個 transaction 內產生或重建

退回單（來源為借出單或醫院倉的期初單）送出或編輯時，或其來源單被編輯時：先鎖盤，算出該盤在醫院倉的剩餘量，只取大於零的批號，再刪除舊消耗單的明細並重寫。退回批號與借出不同時不阻擋，負數的批號由庫存查詢的負數標示揭露。消耗單的編號與 `replenish_ordered_*` 保留不變，若數量有變動，回傳「與已下單數量不同」的差異。消耗單不寫修訂紀錄，它的歷史可以由退回單的修訂紀錄推得。

### D7. 補貨清單不建表

補貨清單在 `ReplenishmentRepo` 中以查詢計算：把未下單消耗單的明細，依 `items.supplier_wh` 與 `item_code` 加總，`supplier_wh` 為 NULL 者歸在「原廠未設定」分組。日後若需要合併多張消耗單下單，或追蹤哪張入庫單補了哪張消耗單，再加 `replenishment_orders` 表。

### D8. GTIN 只作查詢用，掃描查不到時手選品項

GTIN 是國際條碼，只用來加快入庫與查詢，所以 `items.gtin` 選填、不設 UNIQUE，只建一般索引。一個品項只有一種包裝條碼，單一欄位即可，不另開 GTIN 表。掃描查到多個品項時讓倉管選；查不到時讓倉管手選既有品項，並可順手記下 GTIN。

現行做法是為未知 GTIN 建立 `UNREG-<gtin>` 暫存品項。新模型移除這個做法：暫存品項沒有正確的品項編碼，無法和 EC 對帳。新品建檔流程不在這次範圍內。

### D9. Migration 鏈重新起算

刪除 `alembic/versions/0001` 至 `0005`，新增一個 `0001_initial` 建立全新結構，並植入 9 + 1 個倉（新增立軒倉）。`tests/test_migration.py` 改為驗證新的鏈。既有環境的資料庫必須清空後重建，詳見 Migration Plan。

## Risks / Trade-offs

- [查詢每次都加總全部明細，資料量大時會變慢] → 以 `documents(status)`、`document_lines(document_id)`、`document_lines(item_code, lot_no)` 建索引。試用規模（每天數十張單）多年內都不會有問題。真的變慢時，把 `StockRepo` 改為讀彙總表。
- [直接編輯會讓「某日的庫存」查詢結果跟著改變] → 這是刻意的選擇，結果反映實物的真相。當時系統記成什麼，由修訂紀錄回答。
- [不帶盤的單據沒有鎖定時點，事後編輯可能讓後續單據的數量變成負數] → 允許負數並標示，倉管依標示處理。若試用期間經常發生，再為入庫單加上鎖定規則。
- [大規模改寫，PoC 已驗證的行為可能遺失] → tasks 依功能切片，每片都先寫測試。`tests/e2e/` 以新流程重寫，並對照 `docs/acceptance-scenarios.md`。
- [`trays` 資料列鎖只保護帶盤的操作] → 散貨的並行操作（例如兩張借出單同時從同一批散貨補件）可能讓散貨變負數，依「允許負數並揭露」處理，不阻擋。

## Migration Plan

1. 確認 Render 與 Supabase 是否已有試用資料。若有，先用 `/export` 匯出 xlsx 存檔。
2. 部署新版前清空 Supabase 資料庫（drop schema 後重建），或另建新的 Supabase 專案。
3. 部署後，`alembic upgrade head` 會建立新結構與倉庫主檔。
4. 用 `create-user` 重建帳號，匯入品項、範本、實體盤，再以期初單登錄現有實物。
5. 回復方式：重新部署前一版程式，並還原步驟 1 前的資料庫備份。新舊結構不相容，無法就地降版。

## Open Questions

- 單號格式：使用者會提供公司既定格式。`documents.number` 已是 `UNIQUE TEXT`，只需實作編號產生器，不影響 ER。
- 範本 Excel 的工作表版面：需要使用者提供範例檔，才能撰寫匯入功能。在此之前，可以先用網頁手動建立範本。
