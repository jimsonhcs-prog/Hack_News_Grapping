import copy
import html
import json
import logging
import os
import sys
import tempfile
import time
from typing import Any

try:
    import feedparser
    import requests
    import trafilatura
    from google import genai
    from google.genai import types
    from pydantic import BaseModel, Field
    from trafilatura.settings import use_config
except ModuleNotFoundError as e:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(f"❌ 致命錯誤：缺少必要的 Python 套件【{e.name}】！")
    print("👉 請在您的執行環境或 GitHub Actions workflow 中，執行以下指令安裝依賴：")
    print("   pip install -r requirements.txt")
    sys.exit(1)

# ================= 1. 日誌與系統配置區 =================

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("gib")

# 從環境變數讀取機密與連線設定
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
TG_TOKEN = os.getenv("TG_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()
GAS_URL = os.getenv("GAS_URL", "").strip()

# 執行參數（可透過環境變數微調）
DB_FILE = os.getenv("GIB_DB_FILE", "processed_urls.json")
MAX_DB_SIZE = int(os.getenv("GIB_MAX_DB_SIZE", "300"))
MAX_ENTRIES_PER_SOURCE = int(os.getenv("GIB_MAX_ENTRIES", "5"))
BATCH_SIZE = int(os.getenv("GIB_BATCH_SIZE", "3"))
MAX_CONTENT_CHARS = int(os.getenv("GIB_MAX_CONTENT_CHARS", "1500"))
HTTP_TIMEOUT_SECONDS = int(os.getenv("GIB_HTTP_TIMEOUT", "15"))
GEMINI_TIMEOUT_MS = int(os.getenv("GIB_GEMINI_TIMEOUT_MS", "60000"))

USER_AGENT = (
    "Mozilla/5.0 (compatible; GIB-Intelligence-Bot/4.0; "
    "+https://github.com/jimsonhcs-prog/Hack_News_Grapping)"
)

# 情報源清單：可自由擴充任何支援 RSS / Atom 的網址
SOURCES: dict[str, str] = {
    "Hacker News": "https://news.ycombinator.com/rss",
    "TechCrunch": "https://techcrunch.com/feed/",
    # "Reddit ML": "https://www.reddit.com/r/MachineLearning/.rss",  # 備用範例
}

# 支援 Interactions API 的最新模型備援清單（依速度、配額友善度與穩定性排序）
MODELS_BACKUP: list[str] = [
        "gemini-3.8-flash",	                
    	"gemini-4-neon",
        "gemini-3.5-flash-lite",	        
		"gemini-4-carbon",
        "gemini-3.6-flash",	 
        "gemini-helium",
        "gemini-3.1-flash-lite",	        
        "gemini-4-hydrogen",
		"gemini-flash-latest",	            
        "gemini-flash-lite-latest",	 
]

SYSTEM_INSTRUCTION = (
    "你是一位資深科技趨勢分析師。請閱讀輸入的科技文章清單，"
    "並針對每一篇文章產出繁體中文標題、核心重點摘要、兩點對開發者或商業決策者的深度啟發，"
    "以及一個保留英文原文的關鍵技術術語與繁體中文簡短解釋。"
    "請確保回傳的文章順序與原網址 (url) 與輸入完全一致。"
)


# ================= 2. 結構化輸出 Schema =================


class ArticleInsight(BaseModel):
    title: str = Field(description="文章繁體中文標題（若原文為外文請翻譯為自然流暢的繁體中文）")
    url: str = Field(description="與輸入完全一致的原始文章網址")
    summary: str = Field(description="用一句話精準總結文章核心重點（繁體中文）")
    insight: str = Field(description="給開發者或商業人士的兩點深度啟發（繁體中文）")
    term: str = Field(description="挑選一個關鍵術語（保留原文）並附上簡短繁體中文解釋")


class BatchInsightsResponse(BaseModel):
    articles: list[ArticleInsight] = Field(description="批次文章的結構化分析結果清單")


# ================= 3. 狀態持久化模組 =================


class URLDatabase:
    """防重複資料庫：記憶體 O(1) 查詢，並於批次成功推播後才原子寫回磁碟。"""

    def __init__(self, filepath: str = DB_FILE, max_size: int = MAX_DB_SIZE) -> None:
        self.filepath = filepath
        self.max_size = max_size
        self._urls: list[str] = []
        self._url_set: set[str] = set()
        self.load()

    def load(self) -> None:
        """載入或初始化本地 JSON 資料庫。"""
        if not os.path.exists(self.filepath):
            self._urls = []
            self._url_set = set()
            self.save()
            return

        try:
            with open(self.filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                # 保留原有順序並去除重複字串
                deduped: list[str] = []
                seen: set[str] = set()
                for item in data:
                    if isinstance(item, str) and item and item not in seen:
                        deduped.append(item)
                        seen.add(item)
                self._urls = deduped[-self.max_size :]
                self._url_set = set(self._urls)
            else:
                logger.warning("⚠️ 資料庫格式非陣列，已重置為空清單：%s", self.filepath)
                self._urls = []
                self._url_set = set()
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("⚠️ 讀取資料庫失敗 (%s)，將以空清單重新初始化：%s", self.filepath, e)
            self._urls = []
            self._url_set = set()

    def is_processed(self, url: str) -> bool:
        """檢查網址是否已處理過（不修改資料庫狀態）。"""
        return url in self._url_set

    def mark_processed(self, urls: list[str]) -> None:
        """在批次推播成功後，將網址寫入歷史紀錄並原子更新 JSON 檔案。"""
        added = False
        for url in urls:
            if url and url not in self._url_set:
                self._urls.append(url)
                self._url_set.add(url)
                added = True

        if not added:
            return

        if len(self._urls) > self.max_size:
            self._urls = self._urls[-self.max_size :]
            self._url_set = set(self._urls)

        self.save()

    def save(self) -> None:
        """使用暫存檔 + os.replace 進行原子寫入，避免中斷時產生損毀 JSON。"""
        parent_dir = os.path.dirname(os.path.abspath(self.filepath)) or "."
        os.makedirs(parent_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=parent_dir, prefix=".processed_urls_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                json.dump(self._urls, tmp_file, ensure_ascii=False, indent=2)
                tmp_file.write("\n")
            os.replace(tmp_path, self.filepath)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise


# ================= 4. 網路抓取與推播模組 =================


def _build_trafilatura_config() -> Any:
    cfg = copy.deepcopy(use_config())
    section = "DEFAULT" if not cfg.has_section("basic") else "basic"
    cfg.set(section, "DOWNLOAD_TIMEOUT", str(HTTP_TIMEOUT_SECONDS))
    cfg.set(section, "USER_AGENTS", USER_AGENT)
    return cfg


TRAFILATURA_CONFIG = _build_trafilatura_config()


def fetch_rss_feed(source_url: str) -> Any:
    """附帶嚴格 Timeout 與 User-Agent 的 RSS 抓取與解析。"""
    response = requests.get(
        source_url,
        headers={"User-Agent": USER_AGENT},
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    feed = feedparser.parse(response.content)
    if getattr(feed, "bozo", False) and not getattr(feed, "entries", None):
        raise ValueError(f"RSS 格式解析異常: {getattr(feed, 'bozo_exception', 'unknown error')}")
    return feed


def get_full_text(url: str, max_chars: int = MAX_CONTENT_CHARS) -> str:
    """深度閱讀機制：繞過廣告與版型，直接抓取網頁純內文並限制長度。"""
    try:
        downloaded = trafilatura.fetch_url(url, config=TRAFILATURA_CONFIG)
        if downloaded:
            result = trafilatura.extract(
                downloaded,
                include_comments=False,
                include_tables=False,
                config=TRAFILATURA_CONFIG,
            )
            if result:
                return result.strip()[:max_chars]
    except Exception as e:
        logger.warning("⚠️ 內文抓取失敗 (%s): %s", url, e)
    return ""


def format_telegram_html(source_name: str, item: ArticleInsight) -> str:
    """使用 HTML 模式安全跳脫所有動態字元，徹底避免傳統 Markdown 特殊符號破版。"""
    safe_source = html.escape(source_name)
    safe_title = html.escape(item.title or "無標題")
    safe_summary = html.escape(item.summary or "")
    safe_insight = html.escape(item.insight or "")
    safe_term = html.escape(item.term or "")
    safe_url = html.escape(item.url or "", quote=True)

    return (
        f"📡 <b>[{safe_source}]</b>\n\n"
        f"🚀 <b>{safe_title}</b>\n\n"
        f"📝 <b>重點摘要</b>：\n{safe_summary}\n\n"
        f"💡 <b>技術洞察</b>：\n{safe_insight}\n\n"
        f"🔖 <b>關鍵術語</b>：\n<code>{safe_term}</code>\n\n"
        f'🔗 <a href="{safe_url}">點此閱讀原文</a>'
    )


def format_telegram_plaintext(source_name: str, item: ArticleInsight) -> str:
    """純文字備援格式：當 HTML 標籤因極端情況被拒收時降級發送。"""
    return (
        f"📡 [{source_name}]\n\n"
        f"🚀 {item.title or '無標題'}\n\n"
        f"📝 重點摘要：\n{item.summary}\n\n"
        f"💡 技術洞察：\n{item.insight}\n\n"
        f"🔖 關鍵術語：\n{item.term}\n\n"
        f"🔗 原文連結：{item.url}"
    )


def send_to_telegram(
    text: str,
    fallback_text: str | None = None,
    token: str | None = None,
    chat_id: str | None = None,
) -> bool:
    """推播機制：檢查 HTTP 狀態碼、處理 429 退避，並在 400 格式錯誤時自動降級純文字。"""
    active_token = token if token is not None else TG_TOKEN
    active_chat_id = chat_id if chat_id is not None else TG_CHAT_ID

    if not active_token or not active_chat_id:
        logger.warning("⚠️ 缺少 TG_TOKEN 或 TG_CHAT_ID，跳過 Telegram 推播。")
        return False

    api_url = f"https://api.telegram.org/bot{active_token}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": active_chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }

    for attempt in range(2):
        try:
            resp = requests.post(api_url, json=payload, timeout=HTTP_TIMEOUT_SECONDS)
            if resp.ok:
                return True

            if resp.status_code == 429 and attempt == 0:
                retry_after = 5
                try:
                    retry_after = int(resp.json().get("parameters", {}).get("retry_after", 5))
                except Exception:
                    pass
                logger.warning("⚠️ Telegram 觸發頻率限制 (429)，等待 %d 秒後重試...", retry_after)
                time.sleep(min(retry_after, 30))
                continue

            if resp.status_code == 400 and payload.get("parse_mode") and fallback_text:
                logger.warning("⚠️ Telegram HTML 解析失敗 (%s)，自動降級為純文字重送。", resp.text)
                payload.pop("parse_mode", None)
                payload["text"] = fallback_text
                continue

            logger.error("❌ Telegram 發送失敗 (HTTP %d): %s", resp.status_code, resp.text)
            return False
        except requests.RequestException as e:
            logger.error("❌ Telegram 網路請求異常: %s", e)
            if attempt == 0:
                time.sleep(2)
    return False


def send_to_gas(data: dict[str, Any], gas_url: str | None = None) -> bool:
    """歸檔機制：將結構化資料傳送至 Google Apps Script (Google Sheets) 並檢查回應狀態。"""
    active_gas_url = gas_url if gas_url is not None else GAS_URL
    if not active_gas_url:
        return False

    for attempt in range(2):
        try:
            resp = requests.post(active_gas_url, json=data, timeout=HTTP_TIMEOUT_SECONDS)
            if resp.ok:
                return True
            logger.error("❌ GAS 寫入失敗 (HTTP %d): %s", resp.status_code, resp.text[:300])
        except requests.RequestException as e:
            logger.error("❌ GAS 網路請求異常: %s", e)
        if attempt == 0:
            time.sleep(2)
    return False


# ================= 5. AI 批次處理模組 =================


def _is_permanent_or_daily_quota_error(error_msg: str) -> bool:
    """判斷是否為當次執行內無法透過短暫等待恢復的錯誤（例如每日配額耗盡、404 模型不存在、400 參數不支援）。"""
    permanent_markers = (
        "GenerateRequestsPerDay",
        "PerDayPerProject",
        "per day",
        "404",
        "NOT_FOUND",
        "400",
        "INVALID_ARGUMENT",
        "PERMISSION_DENIED",
    )
    return any(marker.lower() in error_msg.lower() for marker in permanent_markers)


def _is_transient_error(error_msg: str) -> bool:
    """判斷是否為可短暫退避重試的暫時性錯誤（RPM 429、503 高負載或連線中斷）。"""
    transient_markers = (
        "429",
        "RESOURCE_EXHAUSTED",
        "503",
        "UNAVAILABLE",
        "disconnected",
        "timeout",
        "timed out",
        "500",
        "502",
        "504",
    )
    return any(marker.lower() in error_msg.lower() for marker in transient_markers)


def generate_batch_insights(
    client: Any,
    source_name: str,
    articles: list[dict[str, str]],
    models_backup: list[str] | None = None,
    disabled_models: set[str] | None = None,
    max_retries: int = 2,
) -> list[ArticleInsight]:
    """呼叫 Gemini Interactions API 產出結構化洞察，具備真正可運作的重試與跨批次模型熔斷機制。"""
    if not articles:
        return []

    candidate_models = models_backup if models_backup is not None else MODELS_BACKUP
    skipped = disabled_models if disabled_models is not None else set()

    prompt = (
        f"請分析以下來自【{source_name}】的 {len(articles)} 篇科技文章：\n"
        f"{json.dumps(articles, ensure_ascii=False)}"
    )

    for model_name in candidate_models:
        if model_name in skipped:
            continue

        for attempt in range(max_retries):
            try:
                logger.info(
                    "🤖 使用模型【%s】處理【%s】批次 (%d 篇)... (嘗試 %d/%d)",
                    model_name,
                    source_name,
                    len(articles),
                    attempt + 1,
                    max_retries,
                )
                interaction = client.interactions.create(
                    model=model_name,
                    input=prompt,
                    store=False,
                    system_instruction=SYSTEM_INSTRUCTION,
                    response_format={
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": BatchInsightsResponse.model_json_schema(),
                    },
                )

                raw_text = getattr(interaction, "output_text", None)
                if not raw_text:
                    raise ValueError(f"模型【{model_name}】回傳空的 output_text")

                parsed = BatchInsightsResponse.model_validate_json(raw_text)
                if not parsed.articles:
                    raise ValueError(f"模型【{model_name}】回傳空的 articles 陣列")

                # 確保每筆結果的 URL 對齊原始輸入（若模型意外改寫或漏填 URL）
                for idx, insight_item in enumerate(parsed.articles):
                    if not insight_item.url and idx < len(articles):
                        insight_item.url = articles[idx]["url"]

                return parsed.articles

            except Exception as e:
                error_msg = str(e)
                logger.warning(
                    "🛑 模型【%s】失敗 (嘗試 %d/%d)：%s",
                    model_name,
                    attempt + 1,
                    max_retries,
                    error_msg,
                )

                if _is_permanent_or_daily_quota_error(error_msg):
                    logger.warning(
                        "⏭️ 模型【%s】觸發每日配額上限或永久性錯誤，本次執行將自動跳過此模型。",
                        model_name,
                    )
                    skipped.add(model_name)
                    break

                if _is_transient_error(error_msg) and attempt + 1 < max_retries:
                    wait_seconds = 10 if ("429" in error_msg or "RESOURCE_EXHAUSTED" in error_msg) else 3
                    logger.info("⏳ 偵測到暫時性限流或高負載，等待 %d 秒後重試模型【%s】...", wait_seconds, model_name)
                    time.sleep(wait_seconds)
                    continue

                # 該模型重試耗盡仍失敗（例如持續 503），在當次排程先熔斷，避免後續批次重複卡死
                logger.warning("🔀 模型【%s】重試未果，本次執行暫時熔斷並切換至下一個備援模型。", model_name)
                skipped.add(model_name)
                break

    raise RuntimeError(f"已嘗試所有可用備援模型，皆無法成功處理批次 ({source_name})。")


def deliver_insights(source_name: str, insights: list[ArticleInsight]) -> None:
    """將單一批次的 AI 洞察發送至 Telegram 與 Google Sheets。"""
    tg_enabled = bool(TG_TOKEN and TG_CHAT_ID)
    gas_enabled = bool(GAS_URL)

    for idx, item in enumerate(insights):
        tg_ok = False
        gas_ok = False

        if tg_enabled:
            html_msg = format_telegram_html(source_name, item)
            plain_msg = format_telegram_plaintext(source_name, item)
            tg_ok = send_to_telegram(html_msg, fallback_text=plain_msg)

        if gas_enabled:
            sheet_data = {
                "title": item.title or "無標題",
                "source": source_name,
                "summary": item.summary or "",
                "insight": item.insight or "",
                "term": item.term or "",
                "url": item.url or "",
            }
            gas_ok = send_to_gas(sheet_data)

        # 若有啟用任一推播管道，但所有已啟用的管道皆失敗，拋出例外避免誤標為已讀
        if (tg_enabled or gas_enabled) and not (tg_ok or gas_ok):
            raise RuntimeError(f"所有已啟用的推播／歸檔管道皆發送失敗：{item.url}")

        if tg_enabled and idx + 1 < len(insights):
            time.sleep(1)  # Telegram 發送間隔，避免觸發單一對話每秒訊息限制


def process_batch(
    client: Any,
    source_name: str,
    articles: list[dict[str, str]],
    db: URLDatabase | None = None,
    disabled_models: set[str] | None = None,
) -> list[ArticleInsight]:
    """處理單一批次：AI 分析 ➔ 推播歸檔 ➔ 成功後寫入已讀資料庫。"""
    if not articles:
        return []

    insights = generate_batch_insights(
        client=client,
        source_name=source_name,
        articles=articles,
        disabled_models=disabled_models,
    )
    deliver_insights(source_name, insights)

    if db is not None:
        db.mark_processed([article["url"] for article in articles if article.get("url")])

    return insights


# ================= 6. 主程式流程 =================


def create_genai_client(api_key: str) -> genai.Client:
    """建立關閉底層冗長自動重試的 Gemini Client，改由上層模型熔斷器快速切換。"""
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=GEMINI_TIMEOUT_MS,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


def main() -> None:
    db = URLDatabase(filepath=DB_FILE, max_size=MAX_DB_SIZE)

    if not GEMINI_API_KEY:
        logger.error("❌ 致命錯誤：找不到 GEMINI_API_KEY 環境變數！")
        sys.exit(1)

    if not (TG_TOKEN and TG_CHAT_ID) and not GAS_URL:
        logger.warning("⚠️ 未偵測到完整的 Telegram (TG_TOKEN + TG_CHAT_ID) 或 GAS_URL 設定，僅執行 AI 解析與狀態更新。")

    logger.info("🔥 GIB v4.0 工業級情報引擎啟動中...")

    disabled_models: set[str] = set()
    client = create_genai_client(GEMINI_API_KEY)
    had_batch_failure = False

    try:
        for source_name, source_url in SOURCES.items():
            logger.info("🔍 開始掃描情報源：%s", source_name)

            try:
                feed = fetch_rss_feed(source_url)
            except Exception as e:
                logger.warning("⚠️ RSS 讀取或解析失敗 (%s): %s", source_name, e)
                continue

            new_articles: list[dict[str, str]] = []
            seen_in_feed: set[str] = set()

            for entry in getattr(feed, "entries", [])[:MAX_ENTRIES_PER_SOURCE]:
                link = (entry.get("link") or "").strip()
                title = (entry.get("title") or "無標題").strip()

                if not link or link in seen_in_feed:
                    continue
                seen_in_feed.add(link)

                if not db.is_processed(link):
                    logger.info("  🌟 發現新文章：%s", title)
                    full_content = get_full_text(link, max_chars=MAX_CONTENT_CHARS)
                    if not full_content:
                        fallback_summary = entry.get("summary") or entry.get("description") or "無內文"
                        full_content = str(fallback_summary).strip()[:MAX_CONTENT_CHARS]

                    new_articles.append(
                        {
                            "title": title,
                            "url": link,
                            "content": full_content,
                        }
                    )
                else:
                    logger.info("  ⏭️ 跳過已讀文章：%s", title)

            total_batches = (len(new_articles) + BATCH_SIZE - 1) // BATCH_SIZE
            for batch_index, start in enumerate(range(0, len(new_articles), BATCH_SIZE)):
                batch = new_articles[start : start + BATCH_SIZE]
                try:
                    process_batch(
                        client=client,
                        source_name=source_name,
                        articles=batch,
                        db=db,
                        disabled_models=disabled_models,
                    )
                except Exception as batch_err:
                    had_batch_failure = True
                    logger.error("❌ 批次處理失敗 (%s 第 %d/%d 批): %s", source_name, batch_index + 1, total_batches, batch_err)
                    # 若所有備援模型都已熔斷，清空熔斷清單給下一個情報源最後一次機會，或避免無意義空轉
                    if len(disabled_models) >= len(MODELS_BACKUP):
                        disabled_models.clear()
                    continue

                if batch_index + 1 < total_batches:
                    time.sleep(2)
    finally:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    if had_batch_failure:
        logger.error("⚠️ GIB 排程結束，但部分批次處理失敗（成功的批次已寫入資料庫）。")
        sys.exit(1)

    logger.info("🏁 GIB 排程執行完畢。")


if __name__ == "__main__":
    main()
