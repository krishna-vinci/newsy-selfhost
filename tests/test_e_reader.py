"""Google Reader API behaviour against real Postgres."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from backend import auth, reader_api

BASE = "/api/greader"
API = BASE + "/reader/api/0"
TOKEN, OTHER = "nsy_ann", "nsy_bob"
NOW = datetime.now(timezone.utc).replace(microsecond=123456)


async def _token(db, user_id, token, **cols):
    await db.execute(
        "INSERT INTO api_tokens (user_id, name, token_hash, revoked_at, expires_at) VALUES ($1,'t',$2,$3,$4)",
        user_id, auth._hash_api_token(token), cols.get("revoked_at"), cols.get("expires_at"),
    )


async def _settings(db, user_id, enabled=True, write=True):
    await db.execute(
        "INSERT INTO user_external_api_settings (user_id, is_enabled, write_enabled) VALUES ($1,$2,$3) "
        "ON CONFLICT (user_id) DO UPDATE SET is_enabled=$2, write_enabled=$3",
        user_id, enabled, write,
    )


async def _article(db, user_id, feed_id, n, published):
    return await db.fetchval(
        "INSERT INTO articles (user_id, feed_id, title, link, content, published_datetime) "
        "VALUES ($1,$2,$3,$4,'<p>x</p>',$5) RETURNING id",
        user_id, feed_id, f"t{n}", f"https://example.com/{user_id}/{n}", published,
    )


@pytest_asyncio.fixture
async def env(db, seeded):
    ann = seeded["user_id"]
    bob = await db.fetchval(
        "INSERT INTO users (username, email, password_hash) VALUES ('bob','bob@example.com','x') RETURNING id"
    )
    bob_feed = await db.fetchval(
        "INSERT INTO feeds (name, url, category, user_id) VALUES ('B','https://b.example/rss','x',$1) RETURNING id", bob
    )
    for user_id, token in ((ann, TOKEN), (bob, OTHER)):
        await _token(db, user_id, token)
        await _settings(db, user_id)
    # Three share a timestamp, to exercise the keyset tie-break.
    times = [NOW, NOW, NOW, NOW - timedelta(hours=1), NOW - timedelta(hours=2)]
    ids = [await _article(db, ann, seeded["feed_id"], n, t) for n, t in enumerate(times)]
    bob_id = await _article(db, bob, bob_feed, 0, NOW)
    app = FastAPI()
    app.include_router(reader_api.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t",
        headers={"Authorization": f"GoogleLogin auth={TOKEN}"},
    ) as client:
        yield {**seeded, "c": client, "ids": ids, "bob": bob, "bob_id": bob_id, "bob_feed": bob_feed, "db": db}


@pytest.mark.asyncio
async def test_login_and_auth_failures(env):
    c, db = env["c"], env["db"]
    ok = await c.post(BASE + "/accounts/ClientLogin", data={"Email": "ann@example.com", "Passwd": TOKEN})
    assert f"Auth={TOKEN}" in ok.text
    assert (await c.get(BASE + "/accounts/ClientLogin", params={"Email": "ANN", "Passwd": TOKEN})).status_code == 200
    for email, password in (("ann", "nsy_nope"), ("ann", OTHER), ("bob", TOKEN), ("ann", "secret")):
        r = await c.post(BASE + "/accounts/ClientLogin", data={"Email": email, "Passwd": password})
        assert r.status_code == 401
    assert (await c.get(API + "/user-info", headers={"Authorization": ""})).status_code == 401
    await _token(db, env["user_id"], "nsy_revoked", revoked_at=NOW)
    await _token(db, env["user_id"], "nsy_old", expires_at=NOW - timedelta(days=1))
    for bad in ("nsy_revoked", "nsy_old"):
        r = await c.get(API + "/user-info", headers={"Authorization": f"GoogleLogin auth={bad}"})
        assert r.status_code == 401
    await db.execute("UPDATE users SET is_active=false WHERE id=$1", env["user_id"])
    assert (await c.get(API + "/user-info")).status_code == 401


@pytest.mark.asyncio
async def test_external_api_settings_gate(env):
    c = env["c"]
    await _settings(env["db"], env["user_id"], write=False)
    assert (await c.get(API + "/subscription/list")).status_code == 200
    r = await c.post(API + "/edit-tag", data={"i": str(env["ids"][0]), "a": "user/-/state/com.google/read"})
    assert r.status_code == 403
    await _settings(env["db"], env["user_id"], enabled=False)
    assert (await c.get(API + "/subscription/list")).status_code == 403


@pytest.mark.asyncio
async def test_sync_round_trip_and_id_forms(env):
    c, ids = env["c"], env["ids"]
    listing = (await c.get(API + "/stream/items/ids", params={"s": "user/-/state/com.google/reading-list", "n": 100})).json()
    assert {int(r["id"]) for r in listing["itemRefs"]} == set(ids)
    long_form = f"tag:google.com,2005:reader/item/{ids[0]:016x}"
    r = await c.post(API + "/edit-tag", data={"i": [long_form, str(ids[1]), f"{ids[2]:016x}"],
                                               "a": "user/1/state/com.google/read"})
    assert r.text == "OK"
    await c.post(API + "/edit-tag", data={"i": str(ids[0]), "a": "user/-/state/com.google/starred"})
    unread = (await c.get(API + "/stream/items/ids", params={"xt": "user/-/state/com.google/read"})).json()
    assert {int(r["id"]) for r in unread["itemRefs"]} == set(ids[3:])
    item = (await c.post(API + "/stream/items/contents", data={"i": long_form})).json()["items"][0]
    assert item["id"] == long_form
    assert {"user/-/state/com.google/read", "user/-/state/com.google/starred", "user/-/label/Tech"} <= set(item["categories"])
    # Unstar and unread leave the other flag alone.
    await c.post(API + "/edit-tag", data={"i": str(ids[0]), "r": "user/-/state/com.google/starred"})
    state = await env["db"].fetchrow("SELECT is_read, is_saved, article_link FROM user_article_state WHERE article_id=$1", ids[0])
    assert state["is_read"] and not state["is_saved"] and state["article_link"].endswith("/0")

    await c.post(API + "/mark-all-as-read", data={"s": "user/-/label/Tech", "ts": str(reader_api._usec(NOW - timedelta(hours=1)))})
    unread = (await c.get(API + "/stream/items/ids", params={"xt": "user/-/state/com.google/read"})).json()
    assert unread["itemRefs"] == []
    await c.post(API + "/edit-tag", data={"i": str(ids[3]), "a": "user/-/state/com.google/kept-unread"})
    counts = (await c.get(API + "/unread-count")).json()["unreadcounts"]
    assert {x["id"]: x["count"] for x in counts}["user/-/label/Tech"] == 1


@pytest.mark.parametrize("order", ["d", "o"])
@pytest.mark.asyncio
async def test_continuation_has_no_gaps_or_repeats(env, order):
    seen, params = [], {"n": 2, "r": order}
    while True:
        page = (await env["c"].get(API + f"/stream/contents/feed/{env['feed_id']}", params=params)).json()
        seen += [reader_api.parse_item_id(i["id"]) for i in page["items"]]
        if "continuation" not in page:
            break
        params["c"] = page["continuation"]
    assert sorted(seen) == sorted(env["ids"]) and len(seen) == len(set(seen))


@pytest.mark.asyncio
async def test_cross_user_isolation(env):
    c, bob_id = env["c"], env["bob_id"]
    assert (await c.post(API + "/stream/items/contents", data={"i": str(bob_id)})).json()["items"] == []
    assert (await c.get(API + f"/stream/contents/feed/{env['bob_feed']}")).json()["items"] == []
    await c.post(API + "/edit-tag", data={"i": str(bob_id), "a": "user/-/state/com.google/read"})
    await c.post(API + "/mark-all-as-read", data={"s": f"feed/{env['bob_feed']}"})
    assert await env["db"].fetchval("SELECT COUNT(*) FROM user_article_state WHERE article_id=$1", bob_id) == 0
    r = await c.post(API + "/subscription/edit", data={"ac": "unsubscribe", "s": f"feed/{env['bob_feed']}"})
    assert r.status_code == 404
    subs = (await c.get(API + "/subscription/list")).json()["subscriptions"]
    assert [s["id"] for s in subs] == [f"feed/{env['feed_id']}"]


@pytest.mark.asyncio
async def test_subscribe_edit_unsubscribe(env, monkeypatch):
    async def fake_fetch(*args):
        return 0

    monkeypatch.setattr(reader_api.feed_service, "default_initial_fetch", fake_fetch)
    c = env["c"]
    assert (await c.post(API + "/subscription/quickadd", data={"quickadd": "file:///etc/passwd"})).status_code == 400
    added = (await c.post(API + "/subscription/quickadd", data={"quickadd": "https://new.example/rss"})).json()
    stream = added["streamId"]
    await c.post(API + "/subscription/edit", data={"ac": "edit", "s": stream, "t": "Renamed", "a": "user/-/label/News"})
    subs = {s["id"]: s for s in (await c.get(API + "/subscription/list")).json()["subscriptions"]}
    assert subs[stream]["title"] == "Renamed" and subs[stream]["categories"][0]["label"] == "News"
    await c.post(API + "/subscription/edit", data={"ac": "unsubscribe", "s": stream})
    assert len((await c.get(API + "/subscription/list")).json()["subscriptions"]) == 1


@pytest.mark.asyncio
async def test_sync_since_includes_late_fetched_articles(env):
    since = int((NOW - timedelta(minutes=30)).timestamp())
    refs = (await env["c"].get(API + "/stream/items/ids", params={"ot": since, "n": 100})).json()["itemRefs"]
    # Published hours ago, but only just fetched
    assert {int(r["id"]) for r in refs} == set(env["ids"])
