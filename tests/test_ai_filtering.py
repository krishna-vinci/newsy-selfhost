import importlib

import pytest
import pytest_asyncio
from fastapi import HTTPException

pytestmark = pytest.mark.asyncio


ai_client = ai_api = ai_filter = None


@pytest.fixture(autouse=True)
def modules(real_modules):
    global ai_client, ai_api, ai_filter
    ai_client, ai_api, ai_filter = (
        importlib.import_module(f"backend.{n}") for n in ("ai_client", "ai_api", "ai_filter")
    )


class Fake:
    def __init__(self):
        self.calls, self.completes = [], []
        self.first, self.second = 0.95, 0.95  # relevance at stage 1 / stage 2
        self.model, self.options = "m1", {"second_opinion": True, "topics_everywhere": False}
        self.reply, self.fail, self.budget, self.used = "Yes.", None, 100000, 0

    async def classify(self, state, questions, *, user_id, feature):
        self.calls.append((state, sorted(questions)))
        if self.fail:
            raise ai_client.AIError(self.fail, "failed")
        answers = {}
        for name in questions:
            if name == "clickbait":
                answers[name] = {"type": "score", "score": 3, "confidence": 1}
            elif name == "important":
                answers[name] = {"type": "bool", "probability": 0.8}
            else:
                answers[name] = {"type": "bool", "probability": self.second if "excerpt" in state else self.first}
        return ai_client.ClassifyResult(answers, ai_client.Usage(10, 0, 0.0), "jev")

    async def complete(self, system, prompt, **kwargs):
        self.completes.append(prompt)
        return ai_client.CompleteResult(self.reply, ai_client.Usage(5, 1, 0.0), "ds")

    async def user_settings(self, user_id):
        roles = {f"{role}_{key}": value for role in ("classifier", "chat")
                 for key, value in (("provider", "p"), ("model", self.model), ("ready", True), ("needs_login", False))}
        return {**roles, "daily_token_budget": self.budget, **self.options}

    async def tokens_used_today(self, user_id):
        return self.used


@pytest.fixture
def fake(real_modules, monkeypatch):
    fake = Fake()
    # AIError's constructor differs between clients, so pin one here
    class AIError(Exception):
        def __init__(self, kind, message=""):
            super().__init__(message)
            self.kind = kind

    monkeypatch.setattr(ai_client, "AIError", AIError)
    for name in ("classify", "complete", "user_settings", "tokens_used_today"):
        monkeypatch.setattr(ai_client, name, getattr(fake, name))
    return fake


@pytest_asyncio.fixture
async def env(db, seeded):
    await db.execute("UPDATE categories SET ai_enabled = true, ai_prompt = 'rust' WHERE id = $1",
                     seeded["category_id"])
    return seeded


_links = iter(range(10**6))


async def article(db, env, title="Title", age="1 hour", group=None):
    return await db.fetchval(
        "INSERT INTO articles (user_id, category_id, feed_id, title, link, description, source, category, "
        "published_datetime) VALUES ($1, $2, $3, $4, $5, '<p>Body</p>', 'Src', 'Tech', "
        f"NOW() - INTERVAL '{age}') RETURNING id",
        env["user_id"], env["category_id"], env["feed_id"], title, f"https://e.com/{next(_links)}",
    )


async def run(db, env, article_id, ingestion=True):
    status, _ = await ai_filter.decide(
        db, article_id, env["user_id"], env["category_id"], ingestion=ingestion)
    return status


async def shown(db, article_id):
    return bool(await db.fetchval("SELECT 1 FROM article_ai_matches WHERE article_id = $1", article_id))


async def test_ai_disabled_category_never_calls(db, seeded, fake):
    a = await article(db, seeded)
    await ai_filter.process_new_articles([a], seeded["user_id"], seeded["category_id"])
    await db.execute("UPDATE categories SET ai_enabled = true, ai_prompt = ''")
    assert await run(db, seeded, a) is None
    assert not fake.calls and not fake.completes


async def test_cheap_steps_save_calls(db, env, fake):
    await db.execute(
        "INSERT INTO article_filters (user_id, name, filter_type, filter_value) "
        "VALUES ($1, 'm', 'mute', 'sponsored')", env["user_id"])
    assert await run(db, env, await article(db, env, "Sponsored post")) == "skipped"
    assert await run(db, env, await article(db, env, "Old", age="3 days")) == "skipped"
    assert not fake.calls

    first = await article(db, env, "A")
    assert await run(db, env, first) == "match"
    assert await run(db, env, await article(db, env, "A")) == "match"  # cache
    twin = await article(db, env, "A retold")
    await db.execute(
        "UPDATE articles SET story_group_id = (SELECT COALESCE(story_group_id, gen_random_uuid()) "
        "FROM articles WHERE id = $1) WHERE id = ANY($2::int[])", first, [first, twin])
    await db.execute(
        "UPDATE articles SET story_group_id = (SELECT story_group_id FROM articles WHERE id = $1) "
        "WHERE id = $2", first, twin)
    assert await run(db, env, twin) == "match"
    assert len(fake.calls) == 1  # settled on title alone
    assert await db.fetchval("SELECT decided_by FROM article_ai_decisions WHERE article_id = $1", twin) == "story"
    assert await db.fetchval("SELECT clickbait FROM article_ai_decisions WHERE article_id = $1", first) == 1.0


async def test_stages_threshold_and_second_look(db, env, fake):
    fake.first, fake.second = 0.5, 0.75
    assert await run(db, env, await article(db, env, "clear")) == "match"
    assert len(fake.calls) == 2 and fake.calls[1][1] == ["relevant"] and not fake.completes
    fake.second = 0.55
    assert await run(db, env, await article(db, env, "yes")) == "match"
    fake.reply = "Maybe"
    a = await article(db, env, "unsure")
    assert await run(db, env, a) == "unsure" and not await shown(db, a)
    assert len(fake.completes) == 2


@pytest.mark.parametrize("mode", ["open", "hold"])
async def test_budget_and_outage_follow_fail_mode(db, env, fake, mode):
    await db.execute("UPDATE categories SET ai_fail_mode = $1", mode)
    fake.used = fake.budget
    a = await article(db, env)
    assert await run(db, env, a) == "pending"
    assert not fake.calls and await shown(db, a) == (mode == "open")
    await ai_filter.run_pending()
    assert not fake.calls
    fake.used, fake.fail = 0, "unavailable"
    for _ in range(6):
        await ai_filter.run_pending()
    assert len(fake.calls) == 5
    assert await db.fetchval("SELECT status FROM article_ai_decisions") == "skipped"
    assert await shown(db, a) == (mode == "open")


async def test_retry_succeeds(db, env, fake):
    fake.fail = "unavailable"
    await run(db, env, await article(db, env))
    fake.fail = None
    await ai_filter.run_pending()
    assert await db.fetchval("SELECT status FROM article_ai_decisions") == "match"


async def test_topic_failure_is_not_a_match(db, env, fake):
    fake.fail = "unavailable"
    assert not await ai_filter.match_topic(db, env["user_id"], "t", "s", "d", "x")
    fake.fail = None
    assert await ai_filter.match_topic(db, env["user_id"], "t", "s", "d", "x")


async def test_notifications_only_matched(db, env, fake):
    good, bad = await article(db, env, "good"), await article(db, env, "bad")
    await run(db, env, good)
    fake.first = 0.01
    await run(db, env, bad)
    assert await ai_filter.notifiable(db, env["user_id"], env["category_id"], [good, bad]) == {good}
    await db.execute("UPDATE categories SET ai_notify_important_only = true")
    assert await ai_filter.notifiable(db, env["user_id"], env["category_id"], [good, bad]) == {good}


class Req:
    def __init__(self, body=None):
        self.body = body

    async def json(self):
        return self.body


async def test_feedback_preview_and_isolation(db, env, fake, monkeypatch):
    user = {"id": env["user_id"]}
    monkeypatch.setattr(ai_api, "require_request_user", lambda r: user)
    a = await article(db, env)
    await run(db, env, a)
    body = {"article_id": a, "category_id": env["category_id"], "verdict": "down"}
    assert await ai_api.feedback(Req(body)) == {"ai_threshold": 0.52, "status": "reject"}
    assert (await ai_api.feedback(Req(body)))["ai_threshold"] == 0.52
    assert not await shown(db, a)
    assert (await ai_api.feedback(Req({**body, "verdict": "up"})))["ai_threshold"] == 0.5
    assert await shown(db, a)
    await ai_api.update_category_ai_settings(
        env["category_id"], Req({"ai_prompt": "go", "ai_enabled": True}))
    got = await ai_api.get_category_ai_settings(env["category_id"], Req())
    assert got["ai_prompt"] == "go" and got["ai_fail_mode"] == "open"
    preview = await ai_api.preview(env["category_id"], Req({"ai_prompt": "zig"}))
    assert preview["items"][0]["passes"] and preview["tokens"] == 10
    # general answers were already cached; only the new prompt was asked
    assert fake.calls[-1][1] == ["relevant"]
    assert (await ai_api.get_status(Req()))["state"] == "ok"
    await ai_api.put_ai_settings(Req({"daily_token_budget": 5, "topics_everywhere": True}))
    assert await db.fetchval("SELECT topics_everywhere FROM user_ai_settings")
    await db.execute(
        "INSERT INTO ai_usage (user_id, kind, feature, model, input_tokens) VALUES ($1, 'classify', 'filter', 'jev', 7)",
        env["user_id"])

    async def quota(user_id):
        return {"for": user_id}

    monkeypatch.setattr(ai_client, "quota", quota)
    usage = await ai_api.get_usage(Req())
    assert usage["month"][0]["input_tokens"] == 7 and usage["quota"] == {"for": user["id"]}

    user["id"] = await db.fetchval(
        "INSERT INTO users (username, email, password_hash) VALUES ('bo', 'bo@e.com', 'x') RETURNING id")
    for call in (
        ai_api.feedback(Req(body)),
        ai_api.get_category_ai_settings(env["category_id"], Req()),
        ai_api.update_category_ai_settings(env["category_id"], Req({"ai_enabled": False})),
        ai_api.preview(env["category_id"], Req({"ai_prompt": "x"})),
    ):
        with pytest.raises(HTTPException) as e:
            await call
        assert e.value.status_code == 404
    assert (await ai_api.get_unsure(Req()))["items"] == []


async def test_feed_items_carry_id_and_ai(db, env, fake):
    main = importlib.import_module("backend.main")

    a = await article(db, env)
    await run(db, env, a)
    for items in (
        await main.get_all_articles_paginated(env["user_id"]),
        await main.get_articles_for_category_db(env["user_id"], "Tech"),
        await main.get_articles_by_ids_ordered(env["user_id"], [a]),
        await main.search_articles(env["user_id"], "Title"),
    ):
        assert items[0]["id"] == a and items[0]["ai"]["status"] == "match"


async def test_worker_poll_filters_and_notifies_only_matches(db, env, fake, monkeypatch):
    worker = importlib.import_module("backend.worker")

    feed = b"""<rss version="2.0"><channel><title>f</title>
      <item><title>keep me</title><link>https://e.com/k</link></item>
      <item><title>drop me</title><link>https://e.com/d</link></item></channel></rss>"""
    sent = []

    async def fetch(*args):
        return feed, 200, None, None

    async def deliver(*args, **kwargs):
        sent.append(kwargs["articles"])

    async def classify(state, questions, **kwargs):
        fake.first = 0.95 if state["title"] == "keep me" else 0.01
        return await fake.classify(state, questions, **kwargs)

    monkeypatch.setattr(worker, "fetch_feed_with_caching", fetch)
    monkeypatch.setattr(worker.notifications, "deliver_notification", deliver)
    monkeypatch.setattr(ai_client, "classify", classify)
    await worker.parse_and_store_rss_feed(env["feed_id"])
    assert len(sent) == 1 and len(sent[0]) == 1
    rows = await db.fetch("SELECT status FROM article_ai_decisions ORDER BY status")
    assert [r["status"] for r in rows] == ["match", "reject"]


async def test_new_model_does_not_reuse_old_answers(db, env, fake):
    a = await article(db, env)
    await run(db, env, a)
    fake.model, fake.first = "m2", 0.05
    assert await run(db, env, a) == "reject"
    assert len(fake.calls) == 2


async def test_second_opinion_can_be_turned_off(db, env, fake):
    fake.first = fake.second = 0.52
    fake.options["second_opinion"] = False
    assert await run(db, env, await article(db, env)) == "match"
    assert not fake.completes


async def test_topic_filters_follow_the_category_switch(db, env, fake):
    from backend import keyword_filter

    await db.execute(
        "INSERT INTO article_filters (user_id, name, filter_type, filter_value) VALUES ($1, 't', 'topic', 'rust')",
        env["user_id"])
    await db.execute("UPDATE categories SET ai_enabled = false")

    async def check():
        a = await article(db, env, title=f"T{next(_links)}")
        await keyword_filter.process_article_filters(
            a, env["user_id"], "T", "l", "d", "", "Tech", env["category_id"], "Src", db, feed_id=env["feed_id"])
        return len(fake.calls)

    assert await check() == 0
    fake.options["topics_everywhere"] = True
    assert await check() == 1
    fake.options["topics_everywhere"] = False
    await db.execute("UPDATE categories SET ai_enabled = true")
    assert await check() == 1  # the same text was answered already
