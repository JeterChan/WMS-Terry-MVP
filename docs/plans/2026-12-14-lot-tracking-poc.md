# 批號追蹤 PoC Implementation Plan

> **For agentic workers:** Implement task-by-task with `mattpocock-skills:tdd` (red → green → refactor per step). Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 做一個給倉管試用的網頁 PoC：掃 GS1 條碼記錄入庫、借出、退回時每個批號的流向，算出出貨盤內容與補貨清單，並收集學習證據。

**Architecture:** 一個 FastAPI 服務，畫面用 Jinja2 + HTMX 在伺服器端產生。由外而內分五層：HTTP 頁面層 → 業務操作層 → Repository 層 → 資料庫；GS1 解析與照片儲存是業務層旁邊的獨立模組。所有材料移動都寫成只能新增的異動紀錄（ADR 0001），各地點的內容由異動紀錄加總算出。單據先以草稿累積掃描行，送出時一次轉成異動紀錄。

**Tech Stack:** Python 3.12、uv、FastAPI、Jinja2、HTMX、SQLAlchemy 2、Alembic、psycopg 3、Supabase Postgres + Storage、Render、pytest。

**Spec:** [JeterChan/WMS-Terry-MVP#1](https://github.com/JeterChan/WMS-Terry-MVP/issues/1)；背景見 `docs/20261214_PoC共識_批號追蹤.md`、`GLOSSARY.md`、`docs/adr/0001-異動紀錄為唯一事實來源.md`。

## Global Constraints

- Python 3.12，套件管理用 `uv`；測試指令 `uv run pytest`。
- 畫面文字一律繁體中文；程式識別字用英文。
- 時間以 UTC 存，畫面與匯出以 `Asia/Taipei` 顯示。
- **分層規則**：
  - 只有 `app/repositories/` 能 import SQLAlchemy 查詢 API 或執行 SQL。
  - 業務操作層只透過 `Repositories` 存取資料，函式的第一個參數一律是 `repos: Repositories`。
  - HTTP 頁面層只呼叫業務操作層。
- `MovementRepo` 只提供新增與查詢，不提供修改或刪除；記錯時用 `inventory.reverse()` 新增一筆反向紀錄更正。
- 數量一律是正整數。庫存加總可以是負數，系統不會因為負數擋下操作，差異交給對帳揭露。
- 倉庫固定 7 個實體倉庫，另加 2 個虛擬地點，清單見 Task 2 的 `WAREHOUSES`，名稱照抄。
- **環境與密鑰**：`Settings.env` 為 `dev` 或 `prod`；`prod` 時 `create_app` 若發現 `secret_key` 是預設值 `dev` 或短於 32 字元就拒絕啟動。session cookie 為 `SameSite=lax`、12 小時過期、`prod` 時加 `Secure`。
- **登出即撤銷**：`User.session_version`（預設 0）。登入時寫入 session，`current_user` 版本不符就導向 `/login`；登出時 `accounts.revoke_sessions` 遞增版本，讓被複製的 cookie 失效。
- **CSRF**：`create_app` 的 middleware 對 POST／PUT／PATCH／DELETE 要求 `Origin`（缺少時用 `Referer`）的 scheme＋host 與請求本身相同，否則回 403；測試用的 client 要帶相符的 `Origin`。部署在反向代理後面時，uvicorn 要加 `--proxy-headers`，scheme 才會是 https。
- 不做：任何 AI／Agent、新品建檔、出貨盤範本、組、孔洞、EC 串接、相機掃碼。
- **測試規則**：
  - 測試資料庫用 SQLite in-memory；資料模型只用跨資料庫的通用型別。
  - 測試從三個 seam 切入：業務操作層（主要）、GS1 解析、HTTP 冒煙測試。
  - 不單獨測 Repository 層或帳本，也不 mock 它們；不斷言異動紀錄筆數或畫面文字版面。
- `gh` 指令一律在 sandbox 外執行。
- Commit 一律用 `git -c user.name=JeterChan -c user.email=106880309+JeterChan@users.noreply.github.com commit ...`，訊息結尾加上 `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`。

## Review Focus

1. **掃描槍輸出格式不一**：有 `]C1` 前綴、結尾帶換行、有或沒有 `\x1d`、手打括號格式，都要解析成同一個結果 → Task 1 `test_scanner_variants`。
2. **重複送出**：雙擊或 HTMX 重試時，不能產生重複的異動紀錄 → Task 4 `test_submit_twice_rejected`。
3. **倉管把已帶入的材料又掃一次**：只把該行標成已確認，不能多加一件 → Task 6 `test_rescan_of_prefilled_confirms_not_adds`。
4. **出貨盤還在醫院時又開借出單**：要提示這盤目前在哪家醫院，不能帶出空內容 → Task 6 `test_start_loan_when_tray_out_raises`。
5. **EC 報表格式差異**：cp950 編碼的 CSV、含千分位或空白的數字都要能讀 → Task 3 `test_parse_ec_report_cp950_and_commas`。

---

## File Structure

```
pyproject.toml
alembic.ini
alembic/env.py
alembic/versions/0001_initial.py
render.yaml
.env.example
app/
  config.py              Settings（環境變數）
  db.py                  Base、make_engine、get_session
  models.py              ORM 模型
  seed.py                WAREHOUSES 常數與 seed_warehouses()
  gs1.py                 GS1-128 解析（純函式）
  repositories/          唯一直接操作資料庫的一層
    __init__.py          Repositories 組合類別
    items.py             ItemRepo、GtinRepo
    warehouses.py        WarehouseRepo
    documents.py         DocumentRepo
    movements.py         MovementRepo（只新增＋查詢、加總）
    records.py           PhotoRepo、ActivityRepo、ExportRepo
  services/              業務操作層
    errors.py            業務錯誤類別
    catalog.py           EC 報表解析、品項匯入、GTIN 綁定、掃描解析
    inventory.py         寫入異動、地點內容、出貨盤位置、沖銷、批號追溯
    documents.py         單據建立、掃描行、改數量、入庫／期初／換貨送出
    loans.py             借出
    returns.py           退回、補貨清單
    reconcile.py         EC 對帳
    evidence.py          操作紀錄、回報、匯出
  photos.py              照片儲存（local / supabase）
  auth.py                密碼、登入、current_user、建立帳號 CLI
  main.py                create_app()、ActivityMiddleware
  web/                   各頁 router（*_routes.py）
  templates/             base.html、_scan.html、_bind.html 與各頁
  static/htmx.min.js
tests/
  conftest.py            engine/session、repos、user、client fixtures
  fixtures/ec_report.csv
  test_gs1.py            seam 2
  test_migration.py
  test_svc_*.py          seam 1（業務操作層）
  test_web_*.py          seam 3（HTTP 冒煙）
```

---

### Task 1: 專案骨架與 GS1 解析

**Files:**
- Create: `pyproject.toml`, `app/__init__.py`, `app/gs1.py`, `tests/test_gs1.py`
- Modify: `.gitignore`（新增 `.venv/`, `__pycache__/`, `.env`, `photos/`, `*.db`, `.DS_Store`）

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class GS1Data: gtin: str; lot: str | None; mfg_date: date | None; exp_date: date | None; qty: int | None`
  - `class GS1Error(ValueError)`
  - `def parse_gs1(raw: str) -> GS1Data`

- [ ] **Step 1: 執行 `uv init` 並加入依賴**

依賴：`fastapi uvicorn[standard] jinja2 python-multipart sqlalchemy alembic psycopg[binary] pydantic-settings itsdangerous httpx openpyxl`；dev 依賴：`pytest`。

- [ ] **Step 2: Write the failing tests**

```python
SAMPLE = GS1Data(gtin="04719886972191", lot="25M145",
                 mfg_date=date(2026, 2, 4), exp_date=None, qty=None)

def test_parenthesized_sample_label():
    assert parse_gs1("(01)04719886972191(11)260204(10)25M145") == SAMPLE

@pytest.mark.parametrize("raw", [
    "0104719886972191112602041025M145",
    "]C10104719886972191112602041025M145",
    "]C10104719886972191112602041025M145\r\n",
    "(01)04719886972191 (11)260204 (10)25M145",
])
def test_scanner_variants(raw):
    assert parse_gs1(raw) == SAMPLE

def test_lot_followed_by_expiry_with_group_separator():
    d = parse_gs1("010471988697219110ABC\x1d17271231")
    assert d.lot == "ABC" and d.exp_date == date(2027, 12, 31)

def test_day_00_means_last_day_of_month():
    assert parse_gs1("(01)04719886972191(17)270200").exp_date == date(2027, 2, 28)

def test_quantity_ai_30():
    assert parse_gs1("(01)04719886972191(30)5").qty == 5

@pytest.mark.parametrize("raw", ["", "hello", "(01)123", "(99)x"])
def test_invalid_raises(raw):
    with pytest.raises(GS1Error):
        parse_gs1(raw)
```

- [ ] **Step 3: Run** `uv run pytest tests/test_gs1.py -v` → FAIL（module not found）

- [ ] **Step 4: Implement `parse_gs1` in `app/gs1.py`**

1. 先 `strip()`，去掉 `]C1`／`]d2`／`]Q3` 前綴。
2. 字串含 `(` 時，用 regex `\((\d{2})\)([^(]*)` 取出各 AI，值也要 `strip()`。
3. 不含 `(` 時依序解析：`01` 固定 14 位；`11`／`17` 固定 6 位；`10`／`21`／`30` 是變長欄位，讀到 `\x1d` 或字串結尾為止。
4. 只支援 `01 10 11 17 21 30` 六種 AI，`21` 解析後丟棄。遇到其他 AI，或缺 `01`，或 GTIN 不是 14 位數字，都丟 `GS1Error`。
5. 日期格式 `YYMMDD`，年份一律視為 20YY；`DD=00` 表示該月最後一天。

- [ ] **Step 5: Run** → PASS
- [ ] **Step 6: Commit** `git add -A && git commit -m "Add project skeleton and GS1-128 parser"`

---

### Task 2: 資料模型、遷移與倉庫種子

**Files:**
- Create: `app/config.py`, `app/db.py`, `app/models.py`, `app/seed.py`, `alembic.ini`, `alembic/env.py`, `alembic/versions/0001_initial.py`, `tests/conftest.py`, `tests/test_migration.py`

**Interfaces:**
- Produces:
  - `Settings`（pydantic-settings）：`database_url: str = "sqlite:///./dev.db"`, `secret_key: str = "dev"`, `photo_backend: Literal["local","supabase"] = "local"`, `photo_dir: str = "photos"`, `supabase_url: str = ""`, `supabase_service_key: str = ""`, `supabase_bucket: str = "photos"`
  - `db.Base`, `db.make_engine(url) -> Engine`, `db.get_session()`（FastAPI dependency，yield `Session`）
  - `seed.WAREHOUSES`，照抄：
    ```python
    WAREHOUSES = [
        ("冠亞倉", "supplier", "冠亞暫存倉"),
        ("天誠倉", "supplier", "天誠寄存倉"),
        ("冠亞暫存倉", "company", None),
        ("天誠寄存倉", "company", None),
        ("林口長庚", "hospital", None),
        ("台北長庚", "hospital", None),
        ("基隆長庚", "hospital", None),
        ("已使用", "consumed", None),
        ("期初", "opening", None),
    ]
    CONSUMED = "已使用"; OPENING = "期初"
    ```
  - `seed.seed_warehouses(session) -> None`（已存在的倉庫略過）
  - 模型（欄位名稱就是介面）：
    - `Warehouse(code PK str, kind str, paired_with str|None)`
    - `Item(code PK str, name str, spec str, registered bool=True)`
    - `GtinBinding(gtin PK str, item_code FK unique, bound_by FK users, bound_at)`
    - `User(id, username unique, display_name, password_hash)`
    - `Document(id, kind str, number unique str, status str="draft", from_wh FK, to_wh FK, tray_no str|None, loan_id FK documents|None, pairing_overridden bool=False, needs_physical_check bool=False, physical_check_reason str|None, created_by FK, created_at, submitted_at|None)`
    - `DocumentLine(id, document_id FK, item_code FK, lot str|None, mfg_date|None, exp_date|None, qty int, confirmed_qty int=0, source str, source_tray str|None, removed bool=False, reason str|None, used_qty int|None, created_at)`，其中 `source` 的值是 `prefill`／`scan`／`manual` 之一
    - `Movement(id, document_id FK|None, item_code FK, lot|None, mfg_date|None, exp_date|None, qty int, from_wh FK, from_tray|None, to_wh FK, to_tray|None, reverses_id FK movements|None, created_by FK, created_at)`
    - `Photo(id, document_id FK, key str, uploaded_by FK, created_at)`
    - `ActivityLog(id, user_id|None, at, method, path, status_code)`
    - `Feedback(id, user_id FK, at, screen str, text str, photo_key str|None)`
    - 關聯：`Document.lines`（依 `id` 排序）、`Document.photos`、`DocumentLine.item`
  - `tests/conftest.py` 的 fixtures：`session`（SQLite in-memory、`StaticPool`、`create_all`、`seed_warehouses`）、`user`（`User(username="tester")`）

- [ ] **Step 1: Write the failing test**（`tests/test_migration.py`）

```python
def test_alembic_upgrade_on_empty_sqlite(tmp_path):
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{tmp_path}/m.db")
    command.upgrade(cfg, "head")
    with make_engine(f"sqlite:///{tmp_path}/m.db").connect() as c:
        codes = {r[0] for r in c.exec_driver_sql("select code from warehouses")}
    assert codes == {code for code, _, _ in WAREHOUSES}
```

- [ ] **Step 2: Run** `uv run pytest tests/test_migration.py -v` → FAIL
- [ ] **Step 3: Implement** 模型、`db.py`、`seed.py` 與遷移。`alembic/env.py` 從 `Settings().database_url` 取連線 URL，但測試用 `set_main_option` 設定的值優先。`0001_initial.py` 建立所有資料表，並用 `op.bulk_insert` 寫入 `WAREHOUSES`。
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `git commit -m "Add data model, migration and warehouse seed"`

---

### Task 3: Repository 層與品項主檔操作

這個任務建立**完整的** Repository 層，後面的任務只會使用它，不再修改。驗證方式是品項主檔的業務操作測試；其他 repository 方法由 Task 4–8 的業務測試間接驗證。

**Files:**
- Create: `app/repositories/__init__.py`, `items.py`, `warehouses.py`, `documents.py`, `movements.py`, `records.py`；`app/services/errors.py`, `app/services/catalog.py`；`tests/test_svc_catalog.py`, `tests/fixtures/ec_report.csv`
- Modify: `tests/conftest.py`（新增 `repos` fixture：`Repositories(session)`）

**Interfaces:**
- Consumes: Task 1 `parse_gs1`, `GS1Data`, `GS1Error`；Task 2 的模型
- Produces（Repository 層，`repos.<name>`）：
  - `Repositories(session)`，屬性有 `items`, `gtins`, `warehouses`, `documents`, `movements`, `photos`, `activity`, `export`，另有 `commit()`
  - `ItemRepo`：`get(code) -> Item|None`、`search(q: str, limit=20) -> list[Item]`（品項編碼或名稱包含 q）、`upsert(code, name, spec) -> bool`（True 表示新增）、`get_or_create_unregistered(gtin) -> Item`（`code=f"UNREG-{gtin}"`, `name="未建檔品項"`, `spec=""`, `registered=False`）
  - `GtinRepo`：`get(gtin) -> GtinBinding|None`、`for_item(item_code) -> GtinBinding|None`、`add(gtin, item_code, user_id) -> GtinBinding`
  - `WarehouseRepo`：`get(code) -> Warehouse|None`、`list(kind: str|None=None) -> list[Warehouse]`
  - `DocumentRepo`：`add(doc) -> Document`、`get(id) -> Document|None`、`next_seq(kind) -> int`、`add_line(line) -> DocumentLine`、`get_line(id) -> DocumentLine|None`、`open_loans() -> list[Document]`（已送出、還沒有已送出退回單的借出單）、`return_for(loan_id) -> Document|None`、`last_submitted_loan(from_wh, tray_no) -> Document|None`
  - `MovementRepo`：`add_many(rows: list[Movement]) -> list[Movement]`、`get(id) -> Movement|None`、`is_reversed(id) -> bool`、`sums(*, warehouse: str|None, tray: str|None|AnyTray) -> list[LotBalance]`（依 `(item_code, lot, mfg_date, exp_date)` 分組，流入減流出，只回傳 `qty != 0` 的組）、`by_lot(lot) -> list[Movement]`（依時間排序）、`by_document(document_id) -> list[Movement]`、`hospitals_holding_tray(tray_no) -> list[str]`（這盤在哪些醫院倉庫加總 > 0）
  - `PhotoRepo`：`add(document_id, key, user_id) -> Photo`、`for_document(document_id) -> list[Photo]`
  - `ActivityRepo`：`log(user_id, method, path, status_code)`、`add_feedback(user_id, screen, text, photo_key)`、`list_activity() -> list[ActivityLog]`、`list_feedback() -> list[Feedback]`
  - `ExportRepo`：`rows(table: str) -> tuple[list[str], list[tuple]]`（欄名與資料列）
  - `AnyTray`／`ANY_TRAY`（哨兵值）、`@dataclass class LotBalance: item_code: str; lot: str|None; mfg_date: date|None; exp_date: date|None; qty: int`，兩者都定義在 `repositories/movements.py`
- Produces（業務操作層 `services.catalog`、`services.errors`）：
  - `errors`：`GtinConflict`, `ReasonRequired`, `AlreadySubmitted`, `TrayAtHospital(hospital: str)`, `ExpiryReasonRequired`, `WrongSourceWarehouse`，全部繼承 `ValueError`
  - `TRACKED_WAREHOUSES = ("冠亞暫存倉", "天誠寄存倉", "林口長庚", "台北長庚", "基隆長庚")`
  - `@dataclass class EcRow: item_code: str; name: str; spec: str; qty_by_warehouse: dict[str, int]`
  - `parse_ec_report(data: bytes, filename: str) -> list[EcRow]`
    - `.xlsx` 用 openpyxl 讀；`.csv` 先試 `utf-8-sig`，失敗再試 `cp950`。
    - 找出含「品項編碼」的那一列當表頭。
    - 數字去掉千分位，空白當 0。
    - 只讀 `TRACKED_WAREHOUSES` 這 5 欄。
  - `import_items(repos, rows) -> tuple[int, int]`（新增數, 更新數）
  - `bind_gtin(repos, gtin, item_code, user) -> None`：GTIN 和品項必須一對一，任一邊已經綁了別的就丟 `GtinConflict`
  - `@dataclass class ScanResult: data: GS1Data; item: Item | None`；`resolve_scan(repos, raw) -> ScanResult`
  - `search_items(repos, q) -> list[Item]`

- [ ] **Step 1: Write the failing tests**

```python
def test_parse_ec_report_csv():
    rows = parse_ec_report(Path("tests/fixtures/ec_report.csv").read_bytes(), "r.csv")
    # fixture：EC 報表完整表頭（品項編碼…序號）＋ 2 列
    assert len(rows) == 2 and set(rows[0].qty_by_warehouse) == set(TRACKED_WAREHOUSES)

def test_parse_ec_report_cp950_and_commas():
    data = "品項編碼,品項名稱,規格,冠亞暫存倉,林口長庚\nA1,螺釘,6.0x50,\"1,234\",\n".encode("cp950")
    [r] = parse_ec_report(data, "r.csv")
    assert r.qty_by_warehouse["冠亞暫存倉"] == 1234 and r.qty_by_warehouse["林口長庚"] == 0

def test_import_items_then_update(repos):
    assert import_items(repos, [EcRow("A1", "螺釘", "6.0", {})]) == (1, 0)
    assert import_items(repos, [EcRow("A1", "螺釘 改", "6.0", {})]) == (0, 1)
    assert search_items(repos, "改")[0].code == "A1"

def test_bind_gtin_one_to_one(repos, user):
    import_items(repos, [EcRow("A1", "a", "", {}), EcRow("A2", "b", "", {})])
    bind_gtin(repos, "04719886972191", "A1", user)
    with pytest.raises(GtinConflict): bind_gtin(repos, "04719886972191", "A2", user)
    with pytest.raises(GtinConflict): bind_gtin(repos, "00000000000017", "A1", user)

def test_resolve_scan_bound_and_unbound(repos, user):
    assert resolve_scan(repos, "(01)04719886972191(10)X").item is None
    import_items(repos, [EcRow("A1", "a", "", {})]); bind_gtin(repos, "04719886972191", "A1", user)
    assert resolve_scan(repos, "(01)04719886972191(10)X").item.code == "A1"
```

- [ ] **Step 2: Run** `uv run pytest tests/test_svc_catalog.py -v` → FAIL
- [ ] **Step 3: Implement** 完整的 Repository 層（照上面列出的介面全部實作）與 `catalog`、`errors`。
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `git commit -m "Add repository layer and item master operations"`

---

### Task 4: 庫存帳本操作與入庫／期初／換貨單據

**Files:**
- Create: `app/services/inventory.py`, `app/services/documents.py`, `tests/test_svc_inbound.py`

**Interfaces:**
- Consumes: Task 3 的 `Repositories`、`LotBalance`、`ANY_TRAY`、`ScanResult`、`errors`
- Produces（`services.inventory`）：
  - `Location = tuple[str, str | None]`（倉庫, 出貨盤編號）
  - `@dataclass class MoveSpec: item_code: str; lot: str|None; mfg_date: date|None; exp_date: date|None; qty: int; frm: Location; to: Location`
  - `post(repos, *, document, specs: list[MoveSpec], user) -> None`（`qty <= 0` 丟 `ValueError`）
  - `content(repos, warehouse: str, tray=ANY_TRAY) -> list[LotBalance]`：一個地點目前的內容。`tray=None` 表示不屬於任何出貨盤的散貨；`ANY_TRAY` 表示這個倉庫全部。
  - `tray_content(repos, warehouse, tray_no) -> list[LotBalance]`（只回傳 qty > 0）
  - `reverse(repos, movement_id, user) -> None`（已經被沖銷過就丟 `ValueError`）
  - `lot_history(repos, lot) -> list[Movement]`
- Produces（`services.documents`）：
  - `PREFIX = {"inbound": "IN", "baseline": "BASE", "exchange_out": "EXC", "loan": "OUT", "return": "RET"}`
  - `create_document(repos, kind, from_wh, to_wh, user, *, tray_no=None, loan_id=None) -> Document`：編號格式 `f"{PREFIX}-{seq:04d}"`。入庫單的 `to_wh` 和 `paired_company(from_wh)` 不同時，設 `pairing_overridden=True`。
  - `paired_company(repos, supplier_code) -> str`
  - `add_line(repos, doc, scan: ScanResult, *, qty=1, reason=None, source="scan", source_tray=None) -> DocumentLine`：`scan.item is None` 時 `reason` 必填，沒填就丟 `ReasonRequired`；有填就用 `get_or_create_unregistered` 建立品項。單據已送出時丟 `AlreadySubmitted`。
  - `set_qty(repos, line, qty) -> None`：`qty` 必須 ≥ 1，否則丟 `ValueError`；單據已送出時丟 `AlreadySubmitted`。
  - `delete_line(repos, line) -> None`：只能刪草稿行。
  - `submit_simple(repos, doc, user) -> None`：適用三種單據。
    - `inbound`、`exchange_out`：`(from_wh, None) → (to_wh, None)`
    - `baseline`：`("期初", None) → (to_wh, doc.tray_no)`
    - 送出後設 `status="submitted"` 與 `submitted_at`。重複送出丟 `AlreadySubmitted`。

測試的共用 helper：在 conftest 加 `bound_item(repos, user, code="A1", gtin="04719886972191")`，負責匯入品項並綁定 GTIN；再加 `scan(repos, lot, exp=None)`，用 `resolve_scan` 產生一筆 `ScanResult`。

- [ ] **Step 1: Write the failing tests**

```python
def test_inbound_moves_lots_into_company(repos, user, bound_item):
    doc = create_document(repos, "inbound", "冠亞倉", "冠亞暫存倉", user)
    add_line(repos, doc, scan(repos, "L1")); add_line(repos, doc, scan(repos, "L1")); add_line(repos, doc, scan(repos, "L2"))
    submit_simple(repos, doc, user)
    assert {(b.lot, b.qty) for b in content(repos, "冠亞暫存倉")} == {("L1", 2), ("L2", 1)}
    assert doc.number == "IN-0001" and not doc.pairing_overridden

def test_inbound_override_pairing_flagged(repos, user):
    assert create_document(repos, "inbound", "冠亞倉", "天誠寄存倉", user).pairing_overridden

def test_baseline_fills_tray(repos, user, bound_item):
    # baseline 單把 L1 放進 冠亞暫存倉・S1 → tray_content 為 [L1×1]；content(冠亞暫存倉, tray=None) 為空

def test_exchange_out_returns_to_supplier(repos, user, bound_item): ...   # 入庫 2 件後換貨 1 件 → 公司倉 1、冠亞倉 -1（原廠倉不設下限）

def test_unknown_item_needs_reason(repos, user):
    doc = create_document(repos, "inbound", "冠亞倉", "冠亞暫存倉", user)
    with pytest.raises(ReasonRequired): add_line(repos, doc, scan(repos, "L1"))
    line = add_line(repos, doc, scan(repos, "L1"), reason="新品未建檔")
    assert line.item_code == "UNREG-04719886972191"

def test_set_qty_for_multi_pack(repos, user, bound_item): ...   # set_qty 5 → 送出後數量 5；set_qty 0 → ValueError

def test_submit_twice_rejected(repos, user, bound_item):
    # 送出一次後再送出 → AlreadySubmitted；content 不變

def test_reverse_corrects_and_cannot_repeat(repos, user, bound_item):
    # 入庫送出後，lot_history("L1") 取出那筆並 reverse → content 為空；再 reverse 同一筆 → ValueError

def test_lot_history_in_time_order(repos, user, bound_item): ...  # 入庫後期初 → 兩筆紀錄，依時間排序
```

- [ ] **Step 2: Run** `uv run pytest tests/test_svc_inbound.py -v` → FAIL
- [ ] **Step 3: Implement** `services/inventory.py`、`services/documents.py`
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `git commit -m "Add inventory ledger operations and inbound documents"`

---

### Task 5: 登入、版面、學習證據、照片儲存

**Files:**
- Create: `app/auth.py`, `app/services/evidence.py`, `app/photos.py`, `app/main.py`, `app/web/auth_routes.py`, `app/web/feedback_routes.py`, `app/web/export_routes.py`, `app/templates/base.html`, `login.html`, `home.html`, `_scan.html`, `app/static/htmx.min.js`, `tests/test_svc_evidence.py`, `tests/test_web_auth.py`
- Modify: `tests/conftest.py`（新增 `user_with_password`（密碼 `pw`）、`client`、`logged_in_client` fixtures；app 用 `create_app(settings)` 建立，並覆寫 `get_session`）

**Interfaces:**
- Consumes: Task 3 `ActivityRepo`, `ExportRepo`, `PhotoRepo`
- Produces：
  - `auth.hash_password(pw) -> str`、`auth.verify_password(pw, hashed) -> bool`：用 stdlib `hashlib.scrypt` 加隨機 salt
  - `auth.current_user`：FastAPI dependency，未登入的頁面請求回 303 導向 `/login`
  - 建帳號 CLI：`uv run python -m app.auth create-user <username> <display_name>`，密碼用互動方式輸入
  - `evidence.log_request(repos, user_id, method, path, status_code)`、`evidence.submit_feedback(repos, user, screen, text, photo_key=None)`
  - `evidence.attach_photo(repos, store: PhotoStore, doc, data: bytes, content_type: str, user) -> None`、`evidence.photo_urls(repos, store, document_id) -> list[str]`（頁面層透過這兩個操作處理單據照片）
  - `evidence.export_workbook(repos) -> bytes`：xlsx 檔，每張表一個工作表，共 `movements`, `documents`, `document_lines`, `items`, `gtin_bindings`, `photos`, `activity_log`, `feedback` 八張；時間欄以 `Asia/Taipei` 輸出
  - `main.ActivityMiddleware`：已登入的請求都呼叫 `log_request`，但排除 `/static` 和 `/photos`
  - `class PhotoStore(Protocol): save(data: bytes, content_type: str) -> str; url(key: str) -> str`
    - `LocalPhotoStore(directory)`：`url` 回傳 `/photos/{key}`，由 app 掛載靜態目錄提供
    - `SupabasePhotoStore(url, service_key, bucket)`：上傳用 `POST {url}/storage/v1/object/{bucket}/{key}`；`url()` 用 `POST /storage/v1/object/sign/{bucket}/{key}`，body 為 `{"expiresIn": 3600}`，取得簽名網址
    - `get_photo_store(settings) -> PhotoStore`
  - `main.create_app(settings=None) -> FastAPI`，模組層級另有 `app = create_app()`
  - 路由：`GET/POST /login`、`POST /logout`、`GET /`、`POST /feedback`（form 欄位 `screen`, `text`，照片選填）、`GET /export`（下載 `poc-export-YYYYMMDD.xlsx`）
  - `base.html`：頂部導覽列有首頁、入庫、期初、換貨、借出、退回、品項、對帳、批號查詢、匯出、登出。右下角固定一個「這裡不符合實際」按鈕，開啟表單時把目前路徑帶入 `screen` 欄位。
  - `_scan.html`：自動聚焦的文字框，按 Enter 以 `hx-post` 送出，收到回應後清空並重新聚焦。

- [ ] **Step 1: Write the failing tests**

```python
# test_svc_evidence.py
def test_export_has_all_sheets(repos):
    wb = openpyxl.load_workbook(io.BytesIO(export_workbook(repos)))
    assert set(wb.sheetnames) == {"movements", "documents", "document_lines", "items",
                                  "gtin_bindings", "photos", "activity_log", "feedback"}

def test_feedback_appears_in_export(repos, user):
    submit_feedback(repos, user, "/loans/1", "這步我會先寫便條")
    # 匯出的 feedback 工作表含該文字

# test_web_auth.py
def test_redirects_to_login_when_anonymous(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"

def test_login_wrong_password_stays(client, user_with_password): ...   # POST /login 錯密碼 → 200 且仍是登入頁
def test_page_view_logged(logged_in_client, repos): ...                # GET / 後 repos.activity.list_activity() 有 path "/"
def test_feedback_post(logged_in_client, repos): ...                   # POST /feedback 後 list_feedback() 有一筆
def test_local_photo_store_roundtrip(tmp_path): ...                    # save 後檔案存在且 url == f"/photos/{key}"
```

- [ ] **Step 2: Run** → FAIL
- [ ] **Step 3: Implement**（session 用 Starlette 的 `SessionMiddleware(secret_key)`）
- [ ] **Step 4: Run** `uv run pytest -v` → PASS
- [ ] **Step 5: Commit** `git commit -m "Add login, layout, evidence capture, export and photo storage"`

---

### Task 6: 借出

**Files:**
- Create: `app/services/loans.py`, `tests/test_svc_loans.py`

**Interfaces:**
- Consumes: Task 3 `repos.documents.last_submitted_loan`、`repos.movements.hospitals_holding_tray`、`errors`；Task 4 `create_document`, `add_line`, `post`, `tray_content`, `content`
- Produces：
  - `REMOVE_REASONS = ("效期換貨", "破損", "挪到其他出貨盤", "其他")`
  - `add_one_year(d: date) -> date`：2/29 加一年取 2/28
  - `expiry_warning(exp_date, today) -> bool`：條件為 `exp_date is not None and exp_date < add_one_year(today)`
  - `start_loan(repos, from_wh, to_wh, tray_no, user) -> Document`：如果 `hospitals_holding_tray(tray_no)` 不是空的，就丟 `TrayAtHospital(hospital)`；否則依 `tray_content(from_wh, tray_no)` 建立 `source="prefill"` 的帶入行
  - `add_loan_scan(repos, loan, scan, today, *, reason=None, source_tray=None) -> DocumentLine`，依序檢查：
    1. 觸發效期警告但沒填 `reason`，丟 `ExpiryReasonRequired`。
    2. 這個品項批號在 `loan.from_wh` 加總 ≤ 0，且在另一個公司倉庫加總 > 0，丟 `WrongSourceWarehouse`。
    3. 如果有同品項、同批號、未移出、且 `confirmed_qty < qty` 的帶入行，把它的 `confirmed_qty` 加 1，回傳這一行。
    4. 以上都不符合，就用 `add_line` 新增一筆 `source="scan"` 的行。
  - `remove_line(repos, line, reason) -> None`：`reason` 不在 `REMOVE_REASONS` 裡就丟 `ValueError`；只有帶入行可以移出
  - `submit_loan(repos, loan, user) -> None`，各種行送出時的流向：
    - 帶入、未移出：`(from_wh, tray) → (to_wh, tray)`
    - 帶入、已移出：`(from_wh, tray) → (from_wh, None)`
    - 掃描補入：`(from_wh, source_tray) → (to_wh, tray)`
    - 重複送出丟 `AlreadySubmitted`
  - `shortfall(repos, warehouse, tray_no) -> list[LotBalance]`：上一張已送出借出單的出貨內容，減去目前的盤內容，回傳差額 > 0 的部分

conftest 再加兩個 fixture：
- `tray_s1`：用期初單把 2 件 L1（效期 2028-06-30）放進 `冠亞暫存倉・S1`。
- `tray_s2_shipped_once`：用期初單把 1 件 L5 放進 `冠亞暫存倉・S2`，借出到基隆長庚，再全數退回。

- [ ] **Step 1: Write the failing tests**

```python
TODAY = date(2026, 12, 15)

def test_expiry_warning_boundary():
    assert expiry_warning(date(2027, 12, 14), TODAY) and not expiry_warning(date(2027, 12, 15), TODAY)
    assert not expiry_warning(None, TODAY)

def test_add_one_year_leap_day():
    assert add_one_year(date(2028, 2, 29)) == date(2029, 2, 28)

def test_loan_ships_prefilled_tray(repos, user, tray_s1):
    loan = start_loan(repos, "冠亞暫存倉", "林口長庚", "S1", user); submit_loan(repos, loan, user)
    assert [(b.lot, b.qty) for b in tray_content(repos, "林口長庚", "S1")] == [("L1", 2)]
    assert tray_content(repos, "冠亞暫存倉", "S1") == []

def test_start_loan_when_tray_out_raises(repos, user, tray_s1):
    submit_loan(repos, start_loan(repos, "冠亞暫存倉", "林口長庚", "S1", user), user)
    with pytest.raises(TrayAtHospital) as e:
        start_loan(repos, "冠亞暫存倉", "台北長庚", "S1", user)
    assert e.value.hospital == "林口長庚"

def test_rescan_of_prefilled_confirms_not_adds(repos, user, tray_s1):
    loan = start_loan(...); add_loan_scan(repos, loan, scan(repos, "L1", exp=date(2028, 6, 30)), TODAY)
    submit_loan(repos, loan, user)
    assert tray_content(repos, "林口長庚", "S1")[0].qty == 2

def test_scan_adds_new_lot_to_shipment(repos, user, tray_s1): ...   # 散貨有 L3 時掃 L3 → 醫院盤內含 L1×2、L3×1
def test_expiry_requires_reason(repos, user, tray_s1): ...          # 效期 2027-06-01：沒填原因丟 ExpiryReasonRequired；填了才能出貨
def test_manufacture_date_only_not_checked(repos, user, tray_s1): ...  # 只有製造日期的材料不需要原因
def test_wrong_source_warehouse_blocked(repos, user): ...           # L9 只在天誠寄存倉，從冠亞暫存倉出借時掃到 → WrongSourceWarehouse
def test_unknown_lot_anywhere_allowed(repos, user, tray_s1): ...    # 兩倉都沒有的批號可出貨，公司倉加總變負數

def test_remove_line_leaves_item_in_loose_stock(repos, user, tray_s1):
    loan = start_loan(...); remove_line(repos, loan.lines[0], "破損"); submit_loan(repos, loan, user)
    assert tray_content(repos, "林口長庚", "S1") == []
    assert content(repos, "冠亞暫存倉", tray=None)[0].qty == 2

def test_cross_tray_borrow_and_shortfall(repos, user, tray_s1, tray_s2_shipped_once):
    # S2 曾經出貨並退回過；S1 借出時掃 S2 的一件（source_tray="S2"）並送出
    # → shortfall(冠亞暫存倉, S2) 回傳該批號 qty 1

def test_invalid_remove_reason(repos, user, tray_s1): ...           # 丟 ValueError
def test_submit_loan_twice_rejected(repos, user, tray_s1): ...      # 丟 AlreadySubmitted
```

- [ ] **Step 2: Run** `uv run pytest tests/test_svc_loans.py -v` → FAIL
- [ ] **Step 3: Implement** `services/loans.py`
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `git commit -m "Add loan operations with tray prefill and lot checks"`

---

### Task 7: 退回與補貨清單

**Files:**
- Create: `app/services/returns.py`, `tests/test_svc_returns.py`

**Interfaces:**
- Consumes: Task 3 `repos.movements.by_document`、`repos.documents.return_for`、`repos.documents.open_loans`；Task 4 `create_document`, `post`；Task 6 `start_loan`, `submit_loan`；`seed.CONSUMED`
- Produces：
  - `start_return(repos, loan_id, user) -> Document`
    - 單據欄位：`kind="return"`, `from_wh=loan.to_wh`, `to_wh=loan.from_wh`, `tray_no=loan.tray_no`, `loan_id`。
    - 退回行來自這張借出單送到醫院的異動，依品項＋批號彙總，`used_qty=0`。
    - 借出單還沒送出時丟 `ValueError`；已經有退回單時丟 `ValueError("此借出單已建立退回單")`。
  - `set_used(repos, line, used_qty) -> None`：必須 `0 <= used_qty <= line.qty`，否則丟 `ValueError`
  - `flag_physical_check(repos, doc, reason) -> None`：`reason` 是空白時丟 `ReasonRequired`
  - `submit_return(repos, doc, user) -> None`：
    - 每一行的 `qty - used_qty`：`(醫院, tray) → (公司倉, tray)`
    - 每一行的 `used_qty`：`(醫院, tray) → ("已使用", None)`
    - 數量是 0 的部分不寫紀錄；重複送出丟 `AlreadySubmitted`
  - `replenishment_list(repos, return_doc) -> list[tuple[str, str, str | None, int]]`，每筆是（品項編碼, 品項名稱, 批號, 數量）
  - `open_loans(repos) -> list[Document]`：已送出、還沒有已送出退回單的借出單（借出與退回頁的列表都用它）

conftest 再加 `shipped_loan` fixture：`tray_s1` 出貨到林口長庚，內容是 L1×2。

- [ ] **Step 1: Write the failing tests**

```python
def test_return_splits_returned_and_consumed(repos, user, shipped_loan):
    ret = start_return(repos, shipped_loan.id, user); set_used(repos, ret.lines[0], 1); submit_return(repos, ret, user)
    assert [b.qty for b in tray_content(repos, "冠亞暫存倉", "S1")] == [1]
    assert tray_content(repos, "林口長庚", "S1") == []
    assert [b.qty for b in content(repos, "已使用")] == [1]

def test_replenishment_list(repos, user, shipped_loan): ...       # == [("A1", <name>, "L1", 1)]
def test_untouched_return_restores_tray(repos, user, shipped_loan): ...  # 全部 used 0 → S1 回到 L1×2，補貨清單為空
def test_next_loan_prefills_after_return(repos, user, shipped_loan): ... # 退回後再開 S1 借出單，帶入行內容等於退回的數量
def test_used_out_of_range(repos, user, shipped_loan): ...        # -1 與 3 都丟 ValueError
def test_second_return_for_same_loan_rejected(repos, user, shipped_loan): ...
def test_physical_check_needs_reason(repos, user, shipped_loan): ...
def test_submit_return_twice_rejected(repos, user, shipped_loan): ...
def test_open_loans_excludes_returned(repos, user, shipped_loan): ...    # 退回送出後，open_loans(repos) 裡沒有這張
```

- [ ] **Step 2: Run** → FAIL
- [ ] **Step 3: Implement** `services/returns.py`
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `git commit -m "Add return operations and replenishment list"`

---

### Task 8: 對帳與批號追溯

**Files:**
- Create: `app/services/reconcile.py`, `tests/test_svc_reconcile.py`

**Interfaces:**
- Consumes: Task 3 `EcRow`, `TRACKED_WAREHOUSES`；Task 4 `content`, `lot_history`
- Produces：
  - `@dataclass class Diff: item_code: str; name: str; warehouse: str; ec_qty: int; poc_qty: int`
  - `reconcile(repos, rows: list[EcRow]) -> list[Diff]`：對 `TRACKED_WAREHOUSES` 的每個倉庫，拿 PoC 裡該品項所有批號、所有出貨盤的加總和 EC 比對，只回傳不相等的。EC 有而 PoC 沒有、PoC 有而 EC 沒有，兩種都要列出來。
  - `@dataclass class LotTrace: movements: list[Movement]; current: list[tuple[str, str | None, int]]`（current 每筆是：倉庫, 出貨盤, 數量）
  - `trace_lot(repos, lot) -> LotTrace`

- [ ] **Step 1: Write the failing tests**

```python
def test_reconcile_reports_only_differences(repos, user, bound_item):
    # PoC：冠亞暫存倉 A1=2。EC：冠亞暫存倉 A1=2、林口長庚 A1=1
    # → 結果只有 [Diff("A1", ..., "林口長庚", ec_qty=1, poc_qty=0)]

def test_reconcile_includes_poc_only_items(repos, user, bound_item): ...  # EC 沒有 A1 但 PoC 有 → ec_qty 0
def test_trace_lot_shows_current_location(repos, user, shipped_loan): ...  # current == [("林口長庚", "S1", 2)]，movements 依時間排序
```

- [ ] **Step 2: Run** → FAIL
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run** → PASS
- [ ] **Step 5: Commit** `git commit -m "Add reconciliation and lot trace"`

---

### Task 9: 頁面

**Files:**
- Create: `app/web/items_routes.py`, `inbound_routes.py`, `loan_routes.py`, `return_routes.py`, `reconcile_routes.py`；`app/templates/_bind.html` 與 `items/`, `inbound/`, `loans/`, `returns/`, `reconcile.html`, `lot.html`；`tests/test_web_flows.py`

**Interfaces:**
- Consumes: Task 3–8 的業務操作（頁面層只能呼叫業務操作層）；Task 5 `current_user`, `_scan.html`, `get_photo_store`
- Produces 路由：
  - **品項**：`GET /items`（列表＋搜尋）、`POST /items/import`（上傳 EC 報表後呼叫 `import_items`，顯示「新增 N、更新 M」）
  - **`_bind.html`**（掃到未綁定 GTIN 時共用）：可搜尋品項並選定綁定；另有「主檔找不到」按鈕，填原因後以 `reason` 加入
  - **入庫**：`GET/POST /inbound`。選原廠倉後，公司倉庫預設帶出 `paired_company`；倉管改選時顯示「與原廠配對的倉庫不同」。另有 `GET /inbound/{id}`、`POST /inbound/{id}/scan`、`POST /inbound/{id}/lines/{line_id}/qty`、`POST /inbound/{id}/lines/{line_id}/delete`、`POST /inbound/{id}/submit`。
  - **期初**：`/baseline/...`，路由同入庫。表單是選公司倉庫＋輸入出貨盤編號。
  - **換貨**：`/exchange/...`，路由同入庫。表單是選公司倉庫，目的地為原廠倉。
  - **借出**：
    - `GET /loans`：列出未退回的借出單，加上「新增借出」表單（來源公司倉庫、目的醫院、出貨盤編號）。
    - `POST /loans`：遇到 `TrayAtHospital` 時顯示「出貨盤 {tray} 目前在 {hospital}」。
    - `GET /loans/{id}`：顯示帶入清單與確認數、`shortfall` 缺件提示、掃描框、照片上傳、送出鈕。
    - 單據行操作：`POST /loans/{id}/scan`、`/lines/{line_id}/qty`、`/lines/{line_id}/remove`、`/photos`、`/submit`。
    - 錯誤提示：遇到 `ExpiryReasonRequired` 時，partial 回傳「效期剩不到一年，請填原因」表單；遇到 `WrongSourceWarehouse` 時顯示「此材料不在 {from_wh}」。
  - **退回**：
    - `GET /returns`：列出未退回的借出單。
    - `POST /returns`：建立退回單，參數為 `loan_id`。
    - `GET /returns/{id}`：分三欄，左邊借出照片、中間退回照片上傳、右邊清單與每行用量輸入。
    - 操作：`POST /returns/{id}/lines/{line_id}/used`、`/photos`、`/physical-check`、`/submit`。
    - `GET /returns/{id}/replenishment`：補貨清單。
  - **對帳與批號**：`GET/POST /reconcile`（上傳 EC 報表，顯示差異表）、`GET /lots?lot=...`（顯示 `trace_lot` 的結果）
  - **今天的日期**：路由用 `Asia/Taipei` 的今天，傳給業務操作層。

- [ ] **Step 1: Write the failing tests**（每條流程一個冒煙測試，只斷言狀態碼、單據狀態與業務查詢結果）

```python
def test_items_import_flow(logged_in_client, repos): ...      # 上傳 fixture → 200；search_items 找得到
def test_inbound_flow_with_binding(logged_in_client, repos): ...  # 建單 → 掃到未綁定 GTIN，回應含綁定表單 → 綁定 → 再掃 → 送出 → content 有該批號
def test_baseline_flow(logged_in_client, repos): ...
def test_loan_flow(logged_in_client, repos): ...              # 建單 → 掃描 → 送出 → 單據 status == "submitted"
def test_loan_expiry_reason_prompt(logged_in_client, repos): ...  # 掃效期近的條碼 → 回應含「效期剩不到一年」
def test_loan_tray_at_hospital_message(logged_in_client, repos): ...
def test_return_flow_to_replenishment(logged_in_client, repos): ...  # 填用量 → 送出 → 補貨清單頁 200 且列出該批號
def test_reconcile_upload(logged_in_client, repos): ...
def test_lot_page(logged_in_client, repos): ...
```

- [ ] **Step 2: Run** `uv run pytest tests/test_web_flows.py -v` → FAIL
- [ ] **Step 3: Implement** 路由與模板
- [ ] **Step 4: Run** `uv run pytest -v` → 全部 PASS
- [ ] **Step 5: Commit** `git commit -m "Add web pages for all flows"`

---

### Task 10: 部署設定與文件

**Files:**
- Create: `render.yaml`, `.env.example`
- Modify: `README.md`（整份覆寫）、`CLAUDE.md`（更新「Project status」一節，`## Agent skills` 保留不動）

**Interfaces:**
- Produces：
  - **`render.yaml`**：
    - 一個 web service。
    - `buildCommand: pip install uv && uv sync --frozen`
    - `startCommand: uv run alembic upgrade head && uv run uvicorn app.main:app --host 0.0.0.0 --port $PORT`
    - 環境變數 `DATABASE_URL`, `SECRET_KEY`, `PHOTO_BACKEND=supabase`, `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`, `SUPABASE_BUCKET`，全部設 `sync: false`。
  - **`.env.example`**：列出上面的變數，值留空或填預設值。
  - **`README.md`**：
    - 本機啟動：`uv sync`、`uv run alembic upgrade head`、`uv run python -m app.auth create-user`、`uv run uvicorn app.main:app --reload`。
    - Supabase 設定：建立 private bucket `photos`；取用 Session pooler 連線字串，並改成 `postgresql+psycopg://` 開頭。
    - Render 部署步驟。
    - 試用第一天流程：匯入 EC 報表 → 期初掃盤 → 開始雙軌 → 每天匯出。
  - **`CLAUDE.md`**：
    - Build/test 指令，包含單一測試的跑法 `uv run pytest tests/test_x.py::test_y`。
    - 高層架構：五層分工與分層規則、異動紀錄帳本、單據從草稿到送出、出貨盤是標籤不是地點、三個測試 seam。

- [ ] **Step 1: 本機冒煙測試**

Run: 先 `uv run alembic upgrade head`，再 `uv run uvicorn app.main:app`，然後手動跑一輪：建帳號 → 匯入 fixture 報表 → 期初掃 S1 → 借出 → 退回 → 補貨清單 → 對帳 → 批號查詢 → 匯出。
Expected: 全程沒有出現 500 錯誤，匯出檔有 8 張工作表。

- [ ] **Step 2: Run** `uv run pytest -v` → 全部 PASS
- [ ] **Step 3: Commit** `git commit -m "Add deployment config and docs"`

部署到 Render 和建立 Supabase 專案都需要詹凱程的帳號，由他自己執行，或等他確認後再進行。
