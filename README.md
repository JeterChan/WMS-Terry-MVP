# WMS-Terry-MVP：批號追蹤 PoC

給醫療器材代理商倉管試用的批號追蹤網頁。倉管用掃描槍掃包裝上的 GS1 條碼，完成入庫、借出、退回；系統以「異動紀錄」（只能新增、不能修改的帳本）記下每個批號從哪裡移到哪裡，隨時算出每個倉庫、每個出貨盤目前有哪些批號各幾件，退回後自動算出消耗與補貨清單，並能和 EC 庫存報表對帳。同時記錄每個操作的時間與畫面、讓倉管隨時回報「這裡不符合實際」，最後可一鍵匯出 xlsx，作為研究證據。

這是**可丟棄的 PoC**，與 EC 雙軌並行，先只追 1–2 個周轉快的出貨盤。

- 需求與共識：[#1](https://github.com/JeterChan/WMS-Terry-MVP/issues/1)、`docs/20261214_PoC共識_批號追蹤.md`
- 名詞：`GLOSSARY.md`；資料記錄方式：`docs/adr/0001-異動紀錄為唯一事實來源.md`
- 實作計畫：`docs/plans/2026-12-14-lot-tracking-poc.md`
- 技術：Python 3.12、FastAPI、Jinja2 + HTMX、SQLAlchemy 2 + Alembic、Postgres（正式環境用 Supabase）、uv

---

## 本機啟動

需要 [uv](https://docs.astral.sh/uv/)（會依 `.python-version` 取得 Python 3.12）。

```bash
uv sync                                   # 安裝依賴（含測試工具）
cp .env.example .env                      # 本機設定；.env 已被 git 忽略，不要提交
uv run alembic upgrade head               # 建立資料表與 9 個固定倉庫（預設 SQLite：./dev.db）
uv run python -m app.auth create-user <帳號> <顯示名稱>   # 會互動式詢問密碼；倉管與研究者各建一個
uv run uvicorn app.main:app --reload      # http://127.0.0.1:8000
```

### 測試

```bash
uv run playwright install chromium        # 只需第一次；瀏覽器端對端測試用
uv run pytest -v                          # 全部（含 e2e），約 11 分鐘
uv run pytest -m "not e2e" -q             # 不含瀏覽器 e2e，約 4 分鐘
uv run pytest -m e2e                      # 只跑真實瀏覽器 / 真實 uvicorn 的測試
uv run pytest tests/test_web_auth.py::test_logout_ends_the_session   # 單一測試
```

測試用 SQLite，不會連 Supabase 或 Render，也不會在專案內寫入照片。專案目前沒有設定 linter。

### 設定一覽

所有設定都從環境變數（本機可用 `.env`）讀取，範本見 `.env.example`；程式碼裡沒有任何密鑰。

| 變數 | 說明 | 本機預設 | Render（正式） |
|---|---|---|---|
| `ENV` | `dev` 或 `prod`。`prod` 會要求強密鑰、不接受本機照片、session cookie 只走 https | `dev` | `prod`（寫在 `render.yaml`） |
| `DATABASE_URL` | 資料庫位址 | `sqlite:///./dev.db` | Supabase Session pooler 位址（密鑰，手動填） |
| `SECRET_KEY` | 簽 session cookie；`prod` 要 32 字元以上的隨機值 | `change-me-dev-only` | 自己產生（密鑰，手動填） |
| `PHOTO_BACKEND` | `local`（存在 `PHOTO_DIR`）或 `supabase` | `local` | `supabase`（寫在 `render.yaml`） |
| `PHOTO_DIR` | 本機照片資料夾，已被 git 忽略 | `photos` | 不使用 |
| `SUPABASE_URL` | `https://<project-ref>.supabase.co` | 空 | 密鑰欄位，手動填 |
| `SUPABASE_SERVICE_KEY` | Supabase service_role 金鑰，只放在伺服器端 | 空 | 密鑰，手動填 |
| `SUPABASE_BUCKET` | private bucket 名稱 | `photos` | `photos`（寫在 `render.yaml`） |

`DATABASE_URL` 用 Supabase 給的 `postgresql://…`（或 `postgres://…`）原樣貼上即可，程式會自動改用 psycopg 3 驅動（等同寫成 `postgresql+psycopg://…`，兩種寫法都行）。密碼裡若有 `@ : / ? # %` 等符號，要先做 URL 編碼（例如 `@` 寫成 `%40`），最簡單是建專案時就用只含英數字的資料庫密碼。

---

## 上線到 Render + Supabase

這些步驟需要你自己的 Supabase 與 Render 帳號，無法由程式代勞。照順序做，每一步完成就打勾。

資料庫、照片都放 Supabase；Render 只跑程式（磁碟在每次部署後會清空，所以正式環境強制照片放 Supabase）。兩邊建議選相近地區（Render 選 Singapore，`render.yaml` 已設定；Supabase 選 Singapore 或 Tokyo）。

### 一、Supabase

- [ ] **1. 建立專案**：在 [supabase.com](https://supabase.com) 建立新專案，地區選 Singapore（或 Tokyo）。建專案時設定資料庫密碼，**記下來**（建議只用英數字，免去 URL 編碼）。
- [ ] **2. 建立 private bucket**：左側 Storage → New bucket，名稱 `photos`，**不要**勾 Public bucket；開啟檔案大小限制並設為 **10 MB 以上**（程式單張照片上限 10 MB）；允許的檔案類型留空。
- [ ] **3. 複製資料庫連線字串**：專案頁上方 Connect → 選 **Session pooler**（埠 5432；不要用 Transaction pooler 埠 6543，psycopg 的預備陳述式在那裡會出問題）→ 複製 URI，把 `[YOUR-PASSWORD]` 換成步驟 1 的密碼，並在結尾加上 `?sslmode=require`。長得像：
  `postgresql://postgres.<project-ref>:<密碼>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=require`
  （不必手動改成 `postgresql+psycopg://`，程式會處理。）
- [ ] **4. 複製 API 資訊**：Project Settings → API，記下 Project URL（`https://<project-ref>.supabase.co`）與 **service_role** 金鑰。程式用 `Authorization: Bearer` 與 `apikey` 兩個標頭送金鑰，請用 service_role（JWT，`eyJ` 開頭；新版介面在「Legacy API Keys」分頁）。這把金鑰能繞過所有權限，只能放在 Render 的環境變數，不要貼到任何文件或聊天。

### 二、Render

- [ ] **5. 產生 SECRET_KEY**：在自己的電腦執行
  `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`
  把輸出複製起來（不要提交、不要貼到聊天）。
- [ ] **6. 用 Blueprint 建立服務**：Render Dashboard → New → Blueprint → 連到 GitHub 的 `JeterChan/WMS-Terry-MVP`（要合併 `render.yaml` 的那個分支，預設是 `master`）→ Render 會讀 `render.yaml` 並請你填四個密鑰：
  - `DATABASE_URL`：步驟 3 的連線字串
  - `SECRET_KEY`：步驟 5 的值
  - `SUPABASE_URL`：步驟 4 的 Project URL
  - `SUPABASE_SERVICE_KEY`：步驟 4 的 service_role 金鑰

  其餘（`ENV=prod`、`PHOTO_BACKEND=supabase`、`SUPABASE_BUCKET=photos`、Python 版本）已寫在 `render.yaml`。
- [ ] **7. 第一次部署**：按 Apply 後 Render 會建置（`uv sync --frozen --no-dev`）並啟動。啟動時先執行 `alembic upgrade head`（0001–0004 四個遷移，建表並放入 9 個固定倉庫），成功才會啟動 uvicorn；`/healthz` 回 200 後服務才算上線。到 Logs 確認有 `Application startup complete`。
- [ ] **8. 建立帳號**（倉管與研究者各一個）。**資料庫在 Supabase，所以在自己的電腦執行最簡單，免費方案也能用**：
  ```bash
  DATABASE_URL='<步驟 3 的連線字串>' uv run python -m app.auth create-user <帳號> <顯示名稱>
  ```
  會詢問兩次密碼。（如果 Render 服務是付費方案，也可以用 Dashboard 的 Shell：`uv run python -m app.auth create-user <帳號> <顯示名稱>`。免費方案沒有 Shell。）執行完不要把連線字串留在 shell 歷史或檔案裡。
- [ ] **9. 冒煙檢查**：用網址 `https://<服務名稱>.onrender.com`，依下面清單跑一輪。

### 冒煙檢查清單（正式環境，全程不得出現錯誤頁）

- [ ] `https://<網址>/healthz` 回 `{"status":"ok"}`
- [ ] 用兩個帳號分別登入（登出再登入也要成功；第一次 POST 若出現 403，表示 `--proxy-headers` 沒生效，見疑難排解）
- [ ] 品項：上傳 EC「按倉庫庫存」報表，建立品項主檔
- [ ] 期初：掃一個出貨盤的內容並送出
- [ ] 借出：開借出單、掃材料、**附一張照片**、送出（照片在頁面上能顯示，表示 Supabase Storage 與簽名網址正常）
- [ ] 退回：開退回單、勾選用掉的、送出
- [ ] 補貨清單：退回單頁的補貨清單
- [ ] 對帳：上傳同一份 EC 報表
- [ ] 批號查詢：查剛才的批號，看得到流向
- [ ] 匯出：下載 xlsx，能開啟

### 疑難排解

- **部署失敗、Logs 說 `SECRET_KEY must be set…` 或 `PHOTO_BACKEND must be supabase`**：環境變數沒填對。`SECRET_KEY` 至少 32 字元；`prod` 不接受 `PHOTO_BACKEND=local`；`PHOTO_BACKEND=supabase` 需要 `SUPABASE_URL`、`SUPABASE_SERVICE_KEY`、`SUPABASE_BUCKET` 都有值。
- **`ModuleNotFoundError: psycopg2`**：`DATABASE_URL` 沒經過程式的轉換（例如在別處自己組連線）。正式啟動路徑會自動轉成 psycopg 3。
- **`connection refused` / `timeout` 連不上資料庫**：確認用的是 Session pooler 位址、密碼正確（特殊字元已 URL 編碼）、結尾有 `?sslmode=require`。
- **登入後按任何按鈕都是 403 Forbidden**：程式把請求當成 http，CSRF 檢查擋下。啟動指令必須帶 `--proxy-headers --forwarded-allow-ips='*'`（`render.yaml` 已有；Render 的 proxy 位址不固定，所以用 `*`，服務埠只有經過 Render 的 proxy 才連得到）。
- **照片上傳 401/403/413**：金鑰用錯（請用 service_role）、bucket 名稱不是 `photos`、或 bucket 的檔案大小限制低於 10 MB。
- **第一個請求很慢**：Render 免費方案閒置 15 分鐘會休眠，喚醒要約一分鐘；試用當天可在 `render.yaml` 把 `plan` 改成 `starter`。Supabase 免費專案一週沒有活動會被暫停，要到 Dashboard 手動恢復。
- **`uv: command not found`（啟動時）**：把 `render.yaml` 的啟動指令改成 `.venv/bin/alembic upgrade head && .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips='*'`。

---

## 試用第一天流程

和倉管一起，在倉庫現場：

1. **匯入 EC 報表**：「品項」頁上傳 EC「按倉庫庫存」報表（xlsx 或 CSV，UTF-8 或 cp950 都可），建立品項主檔。之後想更新品項名稱與規格，重新上傳即可。
2. **期初掃盤**：選 1–2 個周轉快的出貨盤，到「期初」頁，逐件掃描盤裡目前的材料（第一次掃到的 GTIN 會要你從主檔選對應品項綁定），送出。這一步建立雙軌的起始內容。
3. **開始雙軌**：之後的入庫、借出、退回，倉管在 EC 與本系統各登錄一次。借出單輸入出貨盤編號會自動帶入盤內目前的內容，只需掃有變動的材料。畫面上任何地方和現場不符，按「這裡不符合實際」回報一句話或一張照片。
4. **每天匯出**：「匯出」頁下載 xlsx（所有異動紀錄、單據、操作時間軌跡、回報），存檔作為當天證據；需要時用「對帳」頁上傳最新 EC 報表比對差異。記錯時用「批號查詢」頁對該筆異動做沖銷，不會覆蓋原紀錄。

---

## 專案結構

- `app/` 程式（分層說明見 `CLAUDE.md`）；`alembic/` 資料庫遷移；`tests/` 測試（`tests/e2e/` 為真實瀏覽器測試）
- `render.yaml` Render Blueprint；`.env.example` 環境變數範本
- `docs/` 共識文件、實作計畫、各張 ticket 的測試計畫（`docs/test-plans/`）、ADR
