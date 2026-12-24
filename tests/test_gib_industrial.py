import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

import gib_industrial as gib


# ================= 1. URLDatabase 測試 =================


def test_url_database_atomic_persistence_and_cap(tmp_path):
    db_path = tmp_path / "processed_urls.json"
    db = gib.URLDatabase(filepath=str(db_path), max_size=3)

    assert db_path.exists()
    assert not db.is_processed("https://example.com/1")

    db.mark_processed(
        [
            "https://example.com/1",
            "https://example.com/2",
            "https://example.com/3",
            "https://example.com/4",
        ]
    )

    assert not db.is_processed("https://example.com/1")  # 超出 max_size=3 被淘汰
    assert db.is_processed("https://example.com/2")
    assert db.is_processed("https://example.com/4")

    on_disk = json.loads(db_path.read_text(encoding="utf-8"))
    assert on_disk == [
        "https://example.com/2",
        "https://example.com/3",
        "https://example.com/4",
    ]


def test_url_database_recovers_from_corrupted_json(tmp_path):
    db_path = tmp_path / "corrupted.json"
    db_path.write_text("{invalid json", encoding="utf-8")

    db = gib.URLDatabase(filepath=str(db_path), max_size=10)
    assert not db.is_processed("https://example.com/a")

    db.mark_processed(["https://example.com/a"])
    assert json.loads(db_path.read_text(encoding="utf-8")) == ["https://example.com/a"]


# ================= 2. Telegram 與 GAS 推播測試 =================


def test_format_telegram_html_escapes_special_characters():
    insight = gib.ArticleInsight(
        title="C++ & Rust <Templates> *bold* _snake_case_",
        url="https://example.com/a?x=1&y=2",
        summary="比較 `foo_bar` 與 <script>alert(1)</script>",
        insight="1. 避免 *Markdown* 破版\n2. 提升 >99% 穩定度",
        term="RAII (Resource_Acquisition_Is_Initialization)",
    )
    rendered = gib.format_telegram_html("Hacker News & Co", insight)

    assert "<b>[Hacker News &amp; Co]</b>" in rendered
    assert "&lt;Templates&gt;" in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert 'href="https://example.com/a?x=1&amp;y=2"' in rendered


def test_send_to_telegram_falls_back_to_plaintext_on_400(monkeypatch):
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append(dict(json))
        resp = MagicMock()
        if len(calls) == 1:
            resp.ok = False
            resp.status_code = 400
            resp.text = "Bad Request: can't parse entities"
        else:
            resp.ok = True
            resp.status_code = 200
            resp.text = "ok"
        return resp

    monkeypatch.setattr(gib.requests, "post", fake_post)

    ok = gib.send_to_telegram(
        text="<b>broken",
        fallback_text="plain fallback",
        token="dummy-token",
        chat_id="123456",
    )

    assert ok is True
    assert len(calls) == 2
    assert calls[0].get("parse_mode") == "HTML"
    assert "parse_mode" not in calls[1]
    assert calls[1]["text"] == "plain fallback"


def test_send_to_gas_retries_on_failure_and_includes_summary(monkeypatch):
    monkeypatch.setattr(gib.time, "sleep", lambda _: None)
    attempts = []

    def fake_post(url, json=None, timeout=None):
        attempts.append(json)
        resp = MagicMock()
        if len(attempts) == 1:
            resp.ok = False
            resp.status_code = 502
            resp.text = "Bad Gateway"
        else:
            resp.ok = True
            resp.status_code = 200
            resp.text = "OK"
        return resp

    monkeypatch.setattr(gib.requests, "post", fake_post)
    monkeypatch.setattr(gib, "GAS_URL", "https://script.google.com/macros/s/test/exec")
    monkeypatch.setattr(gib, "TG_TOKEN", "")
    monkeypatch.setattr(gib, "TG_CHAT_ID", "")

    item = gib.ArticleInsight(
        title="測試標題",
        url="https://example.com/post",
        summary="一句話摘要",
        insight="兩點啟發",
        term="MCP: Model Context Protocol",
    )
    gib.deliver_insights("Hacker News", [item])

    assert len(attempts) == 2
    assert attempts[-1]["summary"] == "一句話摘要"
    assert attempts[-1]["url"] == "https://example.com/post"


# ================= 3. Gemini 批次重試與模型熔斷測試 =================


def test_generate_batch_insights_skips_daily_quota_and_retries_transient(monkeypatch):
    monkeypatch.setattr(gib.time, "sleep", lambda _: None)

    call_history = []

    def fake_create(**kwargs):
        model = kwargs["model"]
        call_history.append(model)

        if model == "model-daily-exhausted":
            raise RuntimeError(
                "429 RESOURCE_EXHAUSTED: GenerateRequestsPerDayPerProjectPerModel-FreeTier"
            )
        if model == "model-transient-503" and call_history.count("model-transient-503") == 1:
            raise RuntimeError("503 UNAVAILABLE: This model is experiencing high demand.")

        payload = {
            "articles": [
                {
                    "title": "AI 代理人新突破",
                    "url": "https://example.com/ai",
                    "summary": "核心重點",
                    "insight": "1. 啟發一\n2. 啟發二",
                    "term": "Agentic Workflow：代理式工作流",
                }
            ]
        }
        return SimpleNamespace(output_text=json.dumps(payload, ensure_ascii=False))

    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
    disabled_models: set[str] = set()
    articles = [{"title": "AI breakthrough", "url": "https://example.com/ai", "content": "body"}]

    # 第一批：model-daily-exhausted 立即熔斷（不重試），model-transient-503 第 1 次 503、第 2 次成功
    results_1 = gib.generate_batch_insights(
        client=fake_client,
        source_name="Hacker News",
        articles=articles,
        models_backup=["model-daily-exhausted", "model-transient-503"],
        disabled_models=disabled_models,
        max_retries=2,
    )

    assert len(results_1) == 1
    assert results_1[0].title == "AI 代理人新突破"
    assert "model-daily-exhausted" in disabled_models
    assert call_history == [
        "model-daily-exhausted",
        "model-transient-503",
        "model-transient-503",
    ]

    # 第二批：已熔斷的 model-daily-exhausted 會被直接跳過！
    results_2 = gib.generate_batch_insights(
        client=fake_client,
        source_name="TechCrunch",
        articles=articles,
        models_backup=["model-daily-exhausted", "model-transient-503"],
        disabled_models=disabled_models,
        max_retries=2,
    )
    assert len(results_2) == 1
    assert call_history[-1] == "model-transient-503"
    assert call_history.count("model-daily-exhausted") == 1


def test_process_batch_does_not_mark_processed_when_delivery_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(gib.time, "sleep", lambda _: None)
    monkeypatch.setattr(gib, "TG_TOKEN", "bad-token")
    monkeypatch.setattr(gib, "TG_CHAT_ID", "12345")
    monkeypatch.setattr(gib, "GAS_URL", "")

    def failing_post(*args, **kwargs):
        raise requests.ConnectionError("network down")

    monkeypatch.setattr(gib.requests, "post", failing_post)

    payload = {
        "articles": [
            {
                "title": "標題",
                "url": "https://example.com/unpushed",
                "summary": "摘要",
                "insight": "啟發",
                "term": "Term",
            }
        ]
    }
    fake_client = SimpleNamespace(
        interactions=SimpleNamespace(
            create=lambda **_: SimpleNamespace(output_text=json.dumps(payload))
        )
    )

    db = gib.URLDatabase(filepath=str(tmp_path / "db.json"), max_size=10)
    articles = [{"title": "標題", "url": "https://example.com/unpushed", "content": "text"}]

    with pytest.raises(RuntimeError, match="發送失敗"):
        gib.process_batch(
            client=fake_client,
            source_name="Hacker News",
            articles=articles,
            db=db,
        )

    # 推播失敗時，絕對不能把網址寫入已讀資料庫
    assert not db.is_processed("https://example.com/unpushed")


def test_main_end_to_end_rss_fallback_and_persistence(tmp_path, monkeypatch):
    db_file = tmp_path / "processed_urls.json"
    db_file.write_text(json.dumps(["https://example.com/already-read"]), encoding="utf-8")

    monkeypatch.setattr(gib.time, "sleep", lambda _: None)
    monkeypatch.setattr(gib, "DB_FILE", str(db_file))
    monkeypatch.setattr(gib, "GEMINI_API_KEY", "test-api-key")
    monkeypatch.setattr(gib, "TG_TOKEN", "")
    monkeypatch.setattr(gib, "TG_CHAT_ID", "")
    monkeypatch.setattr(gib, "GAS_URL", "https://script.google.com/macros/s/demo/exec")
    monkeypatch.setattr(gib, "SOURCES", {"Hacker News": "https://news.ycombinator.com/rss"})

    fake_feed = SimpleNamespace(
        bozo=False,
        entries=[
            {"title": "Old Post", "link": "https://example.com/already-read", "summary": "old"},
            {"title": "New Post", "link": "https://example.com/new-1", "summary": "RSS fallback text"},
        ],
    )
    monkeypatch.setattr(gib, "fetch_rss_feed", lambda url: fake_feed)
    monkeypatch.setattr(gib, "get_full_text", lambda url, max_chars=1500: "")

    payload = {
        "articles": [
            {
                "title": "新文章繁中標題",
                "url": "https://example.com/new-1",
                "summary": "重點總結",
                "insight": "兩點啟發",
                "term": "RSS: Really Simple Syndication",
            }
        ]
    }
    fake_client = SimpleNamespace(
        interactions=SimpleNamespace(
            create=lambda **_: SimpleNamespace(output_text=json.dumps(payload, ensure_ascii=False))
        ),
        close=lambda: None,
    )
    monkeypatch.setattr(gib, "create_genai_client", lambda key: fake_client)

    gas_payloads = []

    def fake_post(url, json=None, timeout=None):
        gas_payloads.append(json)
        return SimpleNamespace(ok=True, status_code=200, text="OK")

    monkeypatch.setattr(gib.requests, "post", fake_post)

    gib.main()

    assert len(gas_payloads) == 1
    assert gas_payloads[0]["title"] == "新文章繁中標題"
    saved_urls = json.loads(db_file.read_text(encoding="utf-8"))
    assert saved_urls == [
        "https://example.com/already-read",
        "https://example.com/new-1",
    ]

