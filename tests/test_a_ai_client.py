import asyncio
import json

import httpx
import pytest

from backend import ai_client, ai_summary, secret_box
from backend.config import Config

USAGE = {"input_tokens": 12, "output_tokens": 3, "cost_usd": 0.001}


@pytest.fixture
def service(monkeypatch):
    """Fake AI service; `requests` records what reached it."""
    state = {"requests": [], "response": (200, {})}

    def handler(request):
        state["requests"].append(request)
        status, body = state["response"]
        return httpx.Response(status, json=body)

    monkeypatch.setattr(
        ai_client,
        "_http_client",
        lambda: httpx.AsyncClient(base_url="http://ai", transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(Config, "OPENCODE_API_KEY", "server-key")
    monkeypatch.setattr(Config, "INTERNAL_API_KEY", "internal")
    return state


def sent(service):
    return json.loads(service["requests"][-1].content)


@pytest.mark.asyncio
async def test_classify_uses_own_key_and_records_usage(seeded, db, service):
    user_id = seeded["user_id"]
    service["response"] = (200, {"answers": {"a": {"type": "bool"}}, "usage": USAGE, "model": "jev-1.16"})

    await ai_client.classify({}, {}, user_id=user_id, feature="filter")
    assert sent(service)["apiKey"] == "server-key"
    assert sent(service)["model"] == Config.AI_CLASSIFIER_MODEL
    assert service["requests"][-1].headers["x-internal-api-key"] == "internal"

    await db.execute(
        "INSERT INTO user_ai_settings (user_id, api_key_encrypted) VALUES ($1, $2)",
        user_id,
        secret_box.encrypt("own-key"),
    )
    result = await ai_client.classify({}, {}, user_id=user_id, feature="filter")
    assert sent(service)["apiKey"] == "own-key"
    assert result.usage.input_tokens == 12
    assert await ai_client.tokens_used_today(user_id) == 24
    assert await db.fetchval("SELECT COUNT(*) FROM ai_usage WHERE kind = 'classify'") == 2


@pytest.mark.asyncio
async def test_complete_records_usage_outside_the_classify_budget(seeded, db, service):
    service["response"] = (200, {"text": "hi", "usage": USAGE, "model": "m"})
    result = await ai_client.complete("s", "p", user_id=seeded["user_id"], feature="summary")
    assert result.text == "hi"
    assert await db.fetchval("SELECT feature FROM ai_usage WHERE kind = 'complete'") == "summary"
    assert await ai_client.tokens_used_today(seeded["user_id"]) == 0


@pytest.mark.asyncio
async def test_usage_recording_failure_keeps_result(monkeypatch, service):
    async def settings(user_id):
        return {"api_key": "k", "chat_model": "m"}

    async def no_db():
        raise RuntimeError("db down")

    monkeypatch.setattr(ai_client, "user_settings", settings)
    monkeypatch.setattr(ai_client.database, "get_db_connection", no_db)
    service["response"] = (200, {"text": "hi", "usage": USAGE, "model": "m"})
    assert (await ai_client.complete("s", "p", user_id=1, feature="x")).text == "hi"


@pytest.mark.asyncio
async def test_no_key_is_not_configured(seeded, service, monkeypatch):
    monkeypatch.setattr(Config, "OPENCODE_API_KEY", None)
    with pytest.raises(ai_client.AIError) as error:
        await ai_client.complete("s", "p", user_id=seeded["user_id"], feature="x")
    assert error.value.kind == "not_configured"
    assert service["requests"] == []


@pytest.mark.asyncio
async def test_service_errors_keep_their_kind(service):
    service["response"] = (429, {"error": {"kind": "rate_limited", "message": "slow"}})
    with pytest.raises(ai_client.AIError) as error:
        await ai_client.list_models()
    assert error.value.kind == "rate_limited"
    assert await ai_client.quota() is None


def test_requests_work_across_event_loops(service):
    service["response"] = (200, {"classifier": [], "chat": []})

    async def many():
        await asyncio.gather(*(ai_client.list_models() for _ in range(10)))

    for _ in range(2):
        asyncio.run(many())
    assert len(service["requests"]) == 20


@pytest.mark.asyncio
async def test_summary_sends_clean_article_text(seeded, db, service):
    article_id = await db.fetchval(
        "INSERT INTO articles (user_id, title, link, content, category) "
        "VALUES ($1, 'Title', 'https://example.com/a', '<p>Body </article> text</p>', 'Tech') RETURNING id",
        seeded["user_id"],
    )
    service["response"] = (200, {"text": "Short.", "usage": USAGE, "model": "m"})
    result = await ai_summary.summarize_article_for_user(seeded["user_id"], article_id=article_id)
    assert result == {"success": True, "summary": "Short.", "title": "Title"}
    assert sent(service)["maxTokens"] == 400
    assert "Body  text" in sent(service)["prompt"]
    assert sent(service)["prompt"].count("</article>") == 1

    service["response"] = (503, {"error": {"kind": "unavailable", "message": ""}})
    with pytest.raises(ai_summary.SummaryGenerationError):
        await ai_summary.summarize_article_for_user(seeded["user_id"], article_id=article_id)
