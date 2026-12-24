# 🔥 GIB (Gemini Intelligence Batch) v4.0
### 工業級科技情報自動化引擎

**GIB** 是一套零伺服器維運成本的自動化科技情報處理管線，專為科技追蹤者與決策者設計。系統透過 GitHub Actions 每日定時掃描 RSS 情報源、深度萃取網頁純內文、呼叫 **Gemini Interactions API** 產出嚴格型別驗證的結構化摘要，並同步推播至 **Telegram** 與歸檔至 **Google Sheets**。

> **當前版本**：v4.0 (Interactions API + Circuit Breaker + Atomic State)
> **核心目標**：將「被動接收碎片資訊」升級為「高可靠度自動產出決策洞察」。

---

## 🏗️ 系統架構流程

```mermaid
flowchart LR
    A["RSS 情報源 (HN / TechCrunch)"] --> B["Trafilatura 深度內文萃取"]
    B --> C["記憶體 O(1) 去重過濾"]
    C --> D["Gemini Interactions API (Pydantic 結構化批次分析)"]
    D --> E["Telegram HTML 安全推播 (含純文字降級備援)"]
    D --> F["Google Apps Script (Google Sheets 歸檔)"]
    E --> G["批次成功後原子寫回 processed_urls.json"]
    F --> G
```

---

## 🚀 核心技術模組

### 1. 🔍 深度閱讀與降級機制 (Deep Extraction & Fallback)
- 整合 `trafilatura` 自動剔除網頁廣告與導覽列雜訊，並設定嚴格連線逾時與統一字數截斷以節省 Token。
- 若目標網站阻擋爬蟲或無純文字內文，自動退回使用 RSS `summary` / `description`。

### 2. 🧠 Gemini Interactions API 與嚴格 Schema 驗證
- 採用最新 `google-genai` (`>= 3.8.0`) **Interactions API** (`client.interactions.create`)，搭配 `store=False` 與 Pydantic `BatchInsightsResponse` JSON Schema，確保輸出 100% 符合欄位規範（繁體中文標題、核心摘要、兩點深度啟發、關鍵術語解析）。
- **智慧模型熔斷器 (Circuit Breaker)**：預設以 `gemini-helium`、`gemini-3.5-flash-lite`、`gemini-4-hydrogen` 等模型依序備援；自動區分「每日配額耗盡 (`GenerateRequestsPerDay`)」與「暫時性限流 (`429`/`503`)」，當次排程自動跳過已失效模型，避免重複等待。

### 3. 🛡️ 交易式狀態持久化與抗壓推播 (Transactional Reliability)
- **後置原子寫入**：僅在 AI 分析與推播管道發送成功後，才透過暫存檔 + `os.replace()` 原子更新 `processed_urls.json`（預設保留最新 300 筆），杜絕漏推或檔案損毀。
- **零破版 Telegram 推播**：採用 `HTML` 解析模式並完整 `html.escape()` 動態字元，遇到極端格式錯誤時自動降級為純文字重送，同時支援 HTTP `429 retry_after` 退避。

---

## 🛠 環境變數與配置

請在執行環境或 GitHub Repository **Secrets / Variables** 中設定以下參數：

| 變數名稱 | 必填 | 建議存放位置 | 說明 |
| :--- | :---: | :---: | :--- |
| `GEMINI_API_KEY` | ✅ | GitHub Secrets | Google AI Studio API 金鑰 |
| `TG_TOKEN` | 選填 | GitHub Secrets | Telegram Bot Token（未設定則跳過 TG 推播） |
| `TG_CHAT_ID` | 選填 | GitHub Secrets 或 Variables | 接收推播的 Telegram Chat ID |
| `GAS_URL` | 選填 | GitHub Secrets | Google Apps Script Web App 部署網址（寫入 Google Sheets） |

進階微調環境變數（皆有預設值，通常無須修改）：
- `GIB_MAX_DB_SIZE`：歷史去重網址保留上限（預設 `300`）
- `GIB_MAX_ENTRIES`：單一情報源每次掃描最新篇數（預設 `5`）
- `GIB_BATCH_SIZE`：單次打包送入 Gemini 的文章篇數（預設 `3`）
- `GIB_MAX_CONTENT_CHARS`：單篇文章內文最大擷取字元數（預設 `1500`）

情報源清單可直接在 `gib_industrial.py` 的 `SOURCES` 字典中自由增減。

---

## 💻 本地開發與測試

```bash
# 1. 安裝依賴套件
pip install -r requirements.txt

# 2. 執行單元測試套件
pytest -v

# 3. 本地手動執行引擎
export GEMINI_API_KEY="your_api_key"
export TG_TOKEN="your_bot_token"
export TG_CHAT_ID="your_chat_id"
python gib_industrial.py
```

---
*Created by J-hub(問股) Nexus Group*
