"""Tags and notes (backend/library.py) against a real database."""

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request

from backend import library

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def api(db, seeded):
    app = FastAPI()

    @app.middleware("http")
    async def auth(request: Request, call_next):
        request.state.user = {"id": int(request.headers["x-user"])}
        return await call_next(request)

    app.include_router(library.router)

    other = await db.fetchval(
        "INSERT INTO users (username, email, password_hash, role) "
        "VALUES ('bob', 'bob@example.com', 'x', 'user') RETURNING id"
    )

    async def article(user_id, n):
        return await db.fetchval(
            "INSERT INTO articles (title, link, user_id, published_datetime) "
            "VALUES ($1, $2, $3, NOW() - make_interval(hours => $4)) RETURNING id",
            f"A{n}",
            f"https://example.com/{n}",
            user_id,
            n,
        )

    ann = seeded["user_id"]
    ids = {"a1": await article(ann, 1), "a2": await article(ann, 2), "b1": await article(other, 3)}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:

        def call(method, path, user=ann, **kwargs):
            return client.request(
                method, f"/api/library{path}", headers={"x-user": str(user)}, **kwargs
            )

        yield call, ids, other


def names(response):
    return [t["name"] for t in response.json()["tags"]]


async def test_put_replaces_tags_and_removes_unused_ones(api):
    call, ids, _ = api
    path = f"/articles/{ids['a1']}"
    r = await call("PUT", path, json={"tags": [" News ", "news", "Go", " "], "note": "hi"})
    assert names(r) == ["Go", "News"] and r.json()["note"] == "hi"
    await call("PUT", f"/articles/{ids['a2']}", json={"tags": ["NEWS"], "note": ""})
    assert names(await call("GET", "/tags")) == ["Go", "News"]

    r = await call("PUT", path, json={"tags": [], "note": "  "})
    assert r.json() == {"tags": [], "note": ""}
    # "News" is still used by a2; "Go" is gone.
    assert names(await call("GET", "/tags")) == ["News"]


@pytest.mark.parametrize(
    "body",
    [
        {"tags": ["x" * 51]},
        {"tags": [str(i) for i in range(21)]},
        {"tags": [], "note": "n" * 10001},
    ],
)
async def test_limits_leave_existing_data_alone(api, body):
    call, ids, _ = api
    path = f"/articles/{ids['a1']}"
    await call("PUT", path, json={"tags": ["keep"], "note": "keep"})
    assert (await call("PUT", path, json=body)).status_code == 422
    assert names(await call("GET", path)) == ["keep"]


async def test_users_cannot_reach_each_others_data(api):
    call, ids, bob = api
    path = f"/articles/{ids['a1']}"
    await call("PUT", path, json={"tags": ["mine"], "note": "secret"})
    tag_id = (await call("GET", "/tags")).json()["tags"][0]["id"]

    assert (await call("GET", path, user=bob)).status_code == 404
    assert (await call("PUT", path, user=bob, json={"tags": []})).status_code == 404
    assert (await call("DELETE", f"/tags/{tag_id}", user=bob)).status_code == 404
    assert (await call("GET", "/tags", user=bob)).json() == {"tags": []}
    assert (await call("GET", "/articles", user=bob)).json() == {"items": []}
    assert (await call("GET", "/articles?tag=mine", user=bob)).json() == {"items": []}
    assert (await call("GET", "/articles/99999999999")).status_code == 404
    assert (await call("GET", path)).json()["note"] == "secret"


async def test_browse_by_tag_and_everything(api):
    call, ids, _ = api
    await call("PUT", f"/articles/{ids['a2']}", json={"tags": ["Later"]})
    await call("PUT", f"/articles/{ids['a1']}", json={"tags": [], "note": "only a note"})

    items = (await call("GET", "/articles")).json()["items"]
    assert [i["id"] for i in items] == [ids["a1"], ids["a2"]]
    assert items[0]["note"] == "only a note" and items[1]["tags"] == ["Later"]
    assert set(items[0]) >= {"title", "link", "source", "thumbnail", "category", "starred"}

    tagged = (await call("GET", "/articles?tag=later")).json()["items"]
    assert [i["id"] for i in tagged] == [ids["a2"]]
    assert (await call("GET", "/articles?limit=1&offset=1")).json()["items"][0]["id"] == ids["a2"]

    tag_id = (await call("GET", "/tags")).json()["tags"][0]["id"]
    assert (await call("DELETE", f"/tags/{tag_id}")).status_code == 200
    assert (await call("GET", "/articles?tag=later")).json() == {"items": []}
