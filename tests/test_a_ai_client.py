import asyncio
import json
import time

import httpx
import pytest

from backend import ai_client, ai_summary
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
    assert sent(service)["credential"] == {"type": "api_key", "key": "server-key"}
    assert sent(service)["model"] == Config.AI_CLASSIFIER_MODEL
    assert service["requests"][-1].headers["x-internal-api-key"] == "internal"

    await ai_client.save_connection(user_id, "opencode-go", {"type": "api_key", "key": "own-key"})
    assert "own-key" not in await db.fetchval("SELECT credential_encrypted FROM ai_connections")
    result = await ai_client.classify({}, {}, user_id=user_id, feature="filter")
    assert sent(service)["credential"]["key"] == "own-key"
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
    async def target(user_id, role):
        return {"provider": "p", "model": "m", "credential": {}}

    async def no_db():
        raise RuntimeError("db down")

    monkeypatch.setattr(ai_client, "_target", target)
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
        await ai_client._request("GET", "/x", timeout=5)
    assert error.value.kind == "rate_limited"


def test_requests_work_across_event_loops(service):
    service["response"] = (200, {})

    async def many():
        await asyncio.gather(*(ai_client._request("GET", "/x", timeout=5) for _ in range(10)))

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


def oauth(access, minutes):
    return {"type": "oauth", "access": access, "refresh": f"r-{access}", "expires": (time.time() + minutes * 60) * 1000}


@pytest.mark.asyncio
async def test_expiring_sign_in_is_renewed_once(seeded, db, service):
    user_id = seeded["user_id"]
    await ai_client.save_connection(user_id, "xai", oauth("old", 1))
    service["response"] = (200, {"credential": oauth("new", 60)})
    found = await asyncio.gather(*(ai_client.credential_for(user_id, "xai") for _ in range(5)))
    assert {c["access"] for c in found} == {"new"}
    assert len(service["requests"]) == 1
    assert (await ai_client.connections(user_id))["xai"]["credential"]["refresh"] == "r-new"


@pytest.mark.asyncio
async def test_outage_keeps_the_sign_in_and_rejection_ends_it(seeded, service):
    user_id = seeded["user_id"]
    await ai_client.save_connection(user_id, "xai", oauth("old", 1))
    for status, kind, needs_login in ((503, "unavailable", False), (401, "auth", True)):
        service["response"] = (status, {"error": {"kind": kind, "message": ""}})
        with pytest.raises(ai_client.AIError) as error:
            await ai_client.credential_for(user_id, "xai")
        assert error.value.kind == kind
        assert (await ai_client.connections(user_id))["xai"]["needs_login"] is needs_login
    with pytest.raises(ai_client.AIError):
        await ai_client.credential_for(user_id, "xai")
    assert len(service["requests"]) == 2  # a dead sign-in isn't retried


@pytest.mark.asyncio
async def test_finished_login_is_saved_and_not_returned(seeded, service):
    user_id = seeded["user_id"]
    service["response"] = (200, {"id": "x", "provider": "openai", "state": "done", "credential": oauth("t", 60)})
    view = await ai_client.poll_login(user_id, "x", "http://127.0.0.1/?code=1")
    assert view == {"id": "x", "provider": "openai", "state": "done"}
    assert sent(service)["owner"] == str(user_id)
    assert (await ai_client.connections(user_id))["openai"]["credential"]["access"] == "t"


@pytest.mark.asyncio
async def test_provider_endpoints(real_modules, seeded, db, service, monkeypatch):
    from backend import ai_api

    user_id = seeded["user_id"]
    monkeypatch.setattr(Config, "OPENCODE_API_KEY", None)
    monkeypatch.setattr(ai_api, "require_request_user", lambda request: {"id": user_id})
    acme = {"id": "acme", "name": "Acme", "api_key": True, "classifier": [], "chat": ["c1", "c2"],
            "default_classifier": None, "default_chat": "c1"}
    service["response"] = (200, {"providers": [acme]})

    class Req:
        def __init__(self, body):
            self.body = body

        async def json(self):
            return self.body

    async def rejected(call, status):
        with pytest.raises(ai_api.HTTPException) as e:
            await call
        assert e.value.status_code == status

    await rejected(ai_api.put_ai_settings(Req({"chat_provider": "acme", "chat_model": "c1"})), 400)
    await rejected(ai_api.put_provider_key("nope", Req({"api_key": "k"})), 404)
    await ai_api.put_provider_key("acme", Req({"api_key": " k "}))
    settings = await ai_client.user_settings(user_id)
    # Used for writing at once; it has no filtering model
    assert (settings["chat_provider"], settings["chat_model"], settings["chat_ready"]) == ("acme", "c1", True)
    assert settings["classifier_provider"] == "opencode-go" and not settings["classifier_ready"]
    assert (await ai_api.get_status(None))["state"] == "not_configured"
    assert (await ai_api.put_ai_settings(Req({"chat_provider": "acme", "chat_model": "c2"})))["chat_model"] == "c2"
    await rejected(ai_api.put_ai_settings(Req({"chat_provider": "acme", "chat_model": "zz"})), 400)
    listed = (await ai_api.get_providers(None))["providers"][0]
    assert listed["connected"] == "api_key" and "credential" not in json.dumps(listed)
    await ai_api.delete_provider("acme", None)
    assert (await ai_client.user_settings(user_id))["chat_provider"] == "opencode-go"
