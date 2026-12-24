"""Category + bulk feed management (service layer and external API)."""
import sys
import unittest
from contextlib import ExitStack, asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from tests.test_external_api_v2 import build_test_app, make_auth_mock  # stubs heavy deps
from backend import external_api, feed_management, feed_service
from backend.feed_service import (
    FeedValidationError,
    ResourceConflictError,
    ResourceNotFoundError,
)

import asyncio


def run(coro):
    return asyncio.run(coro)


class FakeConn:
    """Tiny in-memory stand-in for the tables touched by these helpers.

    Queries are dispatched on SQL fragments; every handler honours user_id so
    cross-account leakage would show up as a failed assertion.
    """

    def __init__(self):
        self.categories = [
            {"id": 1, "user_id": 7, "name": "Tech", "priority": 0, "is_default": True},
            {"id": 2, "user_id": 7, "name": "Empty", "priority": 1, "is_default": False},
            {"id": 3, "user_id": 8, "name": "Other", "priority": 0, "is_default": False},
        ]
        self.feeds = [
            {"id": 10, "user_id": 7, "name": "A", "url": "https://a.test/rss", "category_id": 1, "category": "Tech", "isActive": True},
            {"id": 11, "user_id": 7, "name": "B", "url": "https://b.test/rss", "category_id": 1, "category": "Tech", "isActive": False},
            {"id": 20, "user_id": 8, "name": "Foreign", "url": "https://f.test/rss", "category_id": 3, "category": "Other", "isActive": True},
        ]
        self.articles = [
            {"id": 100, "user_id": 7, "feed_id": 10, "category_id": 1, "category": "Tech"},
            {"id": 200, "user_id": 8, "feed_id": 20, "category_id": 3, "category": "Other"},
        ]
        self.schedules = [{"user_id": 7, "category_id": 1, "category": "Tech"}]
        self.next_category_id = 50
        self.executed = []

    def transaction(self):
        @asynccontextmanager
        async def tx():
            yield

        return tx()

    async def fetch(self, sql, *args):
        if "FROM categories" in sql:
            return [c for c in self.categories if c["user_id"] == args[0]]
        if "SELECT id, url FROM feeds" in sql:
            return [f for f in self.feeds if f["user_id"] == args[0]]
        if "FROM feeds WHERE user_id = $1 AND id = ANY" in sql:
            return [
                {**f, "is_active": f["isActive"]}
                for f in self.feeds
                if f["user_id"] == args[0] and f["id"] in args[1]
            ]
        raise AssertionError(f"unexpected fetch: {sql}")

    async def fetchrow(self, sql, *args):
        if "FROM categories WHERE user_id = $1 AND LOWER(name)" in sql:
            return next((c for c in self.categories if c["user_id"] == args[0] and c["name"].lower() == args[1].lower()), None)
        if "FROM feeds WHERE id = $1 AND user_id = $2" in sql:
            return next((f for f in self.feeds if f["id"] == args[0] and f["user_id"] == args[1]), None)
        if "FROM categories WHERE id = $1 AND user_id = $2" in sql:
            return next((c for c in self.categories if c["id"] == args[0] and c["user_id"] == args[1]), None)
        if "FROM categories WHERE id = $1" in sql:
            return next(c for c in self.categories if c["id"] == args[0])
        raise AssertionError(f"unexpected fetchrow: {sql}")

    async def fetchval(self, sql, *args):
        if "MAX(priority)" in sql:
            return 1
        if "INSERT INTO categories" in sql:
            row = {"id": self.next_category_id, "user_id": args[0], "name": args[1], "priority": args[2], "is_default": False}
            self.next_category_id += 1
            self.categories.append(row)
            return row["id"]
        if "SELECT id FROM categories" in sql:  # rename clash
            return next((c["id"] for c in self.categories if c["user_id"] == args[0] and c["name"].lower() == args[1].lower() and c["id"] != args[2]), None)
        if "article_filters" in sql:  # filters / AI matches referencing the category
            return False
        if "COUNT(*) FROM feeds" in sql:
            return sum(f["user_id"] == args[0] and f["category_id"] == args[1] for f in self.feeds)
        if "COUNT(*) FROM articles" in sql:
            return sum(a["user_id"] == args[0] and a["category_id"] == args[1] for a in self.articles)
        if "COUNT(*) FROM report_schedules" in sql:
            return sum(s["user_id"] == args[0] and s["category_id"] == args[1] for s in self.schedules)
        raise AssertionError(f"unexpected fetchval: {sql}")

    async def execute(self, sql, *args):
        self.executed.append(sql)
        if sql.startswith("UPDATE feeds SET category_id") and "WHERE id = $3" in sql:
            # single-feed partial update from update_feed_fields_for_user
            cid, name, fid, uid = args
            rows = [f for f in self.feeds if f["id"] == fid and f["user_id"] == uid]
            for f in rows:
                f.update(category_id=cid, category=name)
            return f"UPDATE {len(rows)}"
        if sql.startswith("UPDATE feeds SET category_id"):
            cid, name, uid, ids = args
            rows = [f for f in self.feeds if f["user_id"] == uid and f["id"] in ids]
            for f in rows:
                f.update(category_id=cid, category=name)
            return f"UPDATE {len(rows)}"
        if sql.startswith("UPDATE articles SET category_id"):
            cid, name, uid, ids = args
            for a in self.articles:
                if a["user_id"] == uid and a["feed_id"] in ids:
                    a.update(category_id=cid, category=name)
            return "UPDATE 1"
        if sql.startswith('UPDATE feeds SET "isActive"'):
            active, uid, ids = args
            rows = [f for f in self.feeds if f["user_id"] == uid and f["id"] in ids]
            for f in rows:
                f["isActive"] = active
            return f"UPDATE {len(rows)}"
        if sql.startswith("UPDATE categories SET name"):
            name, cid, uid = args
            for c in self.categories:
                if c["id"] == cid and c["user_id"] == uid:
                    c["name"] = name
            return "UPDATE 1"
        if sql.startswith(("UPDATE feeds SET category =", "UPDATE articles SET category =", "UPDATE report_schedules SET category =")):
            table = sql.split()[1]
            rows = {"feeds": self.feeds, "articles": self.articles, "report_schedules": self.schedules}[table]
            name, uid, cid = args
            for r in rows:
                if r["user_id"] == uid and r["category_id"] == cid:
                    r["category"] = name
            return "UPDATE 1"
        if sql.startswith("DELETE FROM categories"):
            self.categories = [c for c in self.categories if not (c["id"] == args[0] and c["user_id"] == args[1])]
            return "DELETE 1"
        raise AssertionError(f"unexpected execute: {sql}")


class CategoryServiceTests(unittest.TestCase):
    def setUp(self):
        self.conn = FakeConn()

    def test_rename_updates_every_denormalized_copy(self):
        result = run(feed_service.rename_category_for_user(self.conn, 7, 1, "Technology"))
        self.assertTrue(result["changed"])
        self.assertEqual({f["category"] for f in self.conn.feeds if f["user_id"] == 7}, {"Technology"})
        self.assertEqual(self.conn.articles[0]["category"], "Technology")
        self.assertEqual(self.conn.schedules[0]["category"], "Technology")
        # other account untouched
        self.assertEqual(self.conn.feeds[2]["category"], "Other")

    def test_rename_rejects_case_insensitive_clash_and_foreign_category(self):
        with self.assertRaises(FeedValidationError):
            run(feed_service.rename_category_for_user(self.conn, 7, 2, "tech"))
        with self.assertRaises(ResourceNotFoundError):
            run(feed_service.rename_category_for_user(self.conn, 7, 3, "Mine"))
        self.assertEqual(self.conn.categories[2]["name"], "Other")

    def test_remove_only_when_empty(self):
        with self.assertRaises(ResourceConflictError):
            run(feed_service.remove_empty_category_for_user(self.conn, 7, 1))
        with self.assertRaises(ResourceNotFoundError):
            run(feed_service.remove_empty_category_for_user(self.conn, 7, 3))
        removed = run(feed_service.remove_empty_category_for_user(self.conn, 7, 2))
        self.assertEqual(removed["name"], "Empty")
        self.assertEqual(len(self.conn.feeds), 3)  # never deletes feeds

    def test_remove_refuses_default_and_category_with_only_articles(self):
        self.conn.categories[1]["is_default"] = True
        with self.assertRaises(ResourceConflictError):
            run(feed_service.remove_empty_category_for_user(self.conn, 7, 2))
        self.conn.categories[1]["is_default"] = False
        self.conn.articles.append({"id": 300, "user_id": 7, "feed_id": 99, "category_id": 2, "category": "Empty"})
        with self.assertRaises(ResourceConflictError):
            run(feed_service.remove_empty_category_for_user(self.conn, 7, 2))

    def test_single_feed_move_keeps_feed_and_article_names_consistent(self):
        ok = run(feed_service.update_feed_fields_for_user(self.conn, 7, 10, {"category_id": 2}))
        self.assertTrue(ok)
        self.assertEqual((self.conn.feeds[0]["category_id"], self.conn.feeds[0]["category"]), (2, "Empty"))
        self.assertEqual((self.conn.articles[0]["category_id"], self.conn.articles[0]["category"]), (2, "Empty"))


class BulkServiceTests(unittest.TestCase):
    def setUp(self):
        self.conn = FakeConn()

    def test_categorize_dry_run_previews_without_writing(self):
        results = run(feed_management.bulk_categorize_feeds(
            self.conn, 7,
            [{"feed_id": 10, "category": "news"}, {"feed_id": 11, "category": "tech"}, {"feed_id": 20, "category": "Tech"}],
            dry_run=True,
        ))
        self.assertEqual([r["status"] for r in results], ["would_move", "unchanged", "not_found"])
        self.assertEqual(results[0]["category_status"], "new")
        self.assertEqual(self.conn.executed, [])
        self.assertEqual(len(self.conn.categories), 3)

    def test_categorize_creates_category_and_moves_feeds_and_articles(self):
        results = run(feed_management.bulk_categorize_feeds(
            self.conn, 7, [{"feed_id": 10, "category": "News"}, {"feed_id": 10, "category": "News"}, {"feed_id": 20, "category": "News"}]
        ))
        self.assertEqual([r["status"] for r in results], ["moved", "duplicate_in_request", "not_found"])
        new = next(c for c in self.conn.categories if c["name"] == "News")
        self.assertEqual(new["user_id"], 7)
        self.assertEqual((self.conn.feeds[0]["category_id"], self.conn.feeds[0]["category"]), (new["id"], "News"))
        self.assertEqual((self.conn.articles[0]["category_id"], self.conn.articles[0]["category"]), (new["id"], "News"))
        # foreign feed + article untouched
        self.assertEqual(self.conn.feeds[2]["category"], "Other")
        self.assertEqual(self.conn.articles[1]["category"], "Other")

    def test_categorize_limits(self):
        with self.assertRaises(FeedValidationError):
            run(feed_management.bulk_categorize_feeds(self.conn, 7, []))
        too_many = [{"feed_id": i, "category": "x"} for i in range(feed_management.MAX_BULK_FEEDS + 1)]
        with self.assertRaises(FeedValidationError):
            run(feed_management.bulk_categorize_feeds(self.conn, 7, too_many))

    def test_pause_resume(self):
        results = run(feed_management.bulk_set_feeds_active(self.conn, 7, [10, 11, 20, 10], False, dry_run=True))
        self.assertEqual([r["status"] for r in results], ["would_pause", "unchanged", "not_found", "duplicate_in_request"])
        self.assertTrue(self.conn.feeds[0]["isActive"])
        results = run(feed_management.bulk_set_feeds_active(self.conn, 7, [10, 11, 20], False))
        self.assertEqual([r["status"] for r in results], ["paused", "unchanged", "not_found"])
        self.assertFalse(self.conn.feeds[0]["isActive"])
        self.assertTrue(self.conn.feeds[2]["isActive"])  # other account
        results = run(feed_management.bulk_set_feeds_active(self.conn, 7, [11], True))
        self.assertEqual(results[0]["status"], "resumed")
        self.assertTrue(self.conn.feeds[1]["isActive"])

    def test_bulk_add_dry_run_reports_duplicates_invalid_and_categories(self):
        items = [
            {"url": "https://new.test/rss", "category": "tech"},
            {"url": "https://NEW.test/rss/", "category": "Tech"},
            {"url": "https://a.test/rss/", "category": "Tech"},
            {"url": "ftp://x.test/feed", "category": "Tech"},
            {"url": "https://nocat.test/rss"},
            {"url": "https://fresh.test/rss", "category": "Brand New"},
        ]
        with patch.object(feed_service, "add_feed_for_user", new=AsyncMock()) as add:
            results = run(feed_management.bulk_add_feeds(self.conn, 7, items, dry_run=True))
        add.assert_not_awaited()
        self.assertEqual(
            [r["status"] for r in results],
            ["would_add", "duplicate_in_request", "duplicate", "invalid", "invalid", "would_add"],
        )
        self.assertEqual(results[0]["category"], "Tech")
        self.assertEqual(results[0]["category_status"], "existing")
        self.assertEqual(results[2]["existing_feed_id"], 10)
        self.assertEqual(results[5]["category_status"], "new")

    def test_bulk_add_default_category_limit_and_foreign_duplicate(self):
        # a URL held only by another account is not a duplicate for this user
        with patch.object(feed_service, "add_feed_for_user", new=AsyncMock(return_value={
            "feed_id": 77, "feed_name": "F", "url": "https://f.test/rss", "category": "Tech", "category_id": 1,
        })) as add:
            results = run(feed_management.bulk_add_feeds(
                self.conn, 7, [{"url": "https://f.test/rss"}], default_category="tech"
            ))
        self.assertEqual(results[0]["status"], "added")
        self.assertEqual(add.await_args.kwargs["category_name"], "Tech")
        with self.assertRaises(FeedValidationError):
            run(feed_management.bulk_add_feeds(self.conn, 7, [{"url": f"https://x{i}.test"} for i in range(26)]))

    def test_bulk_add_isolates_item_failures_and_fetch_failures(self):
        async def add(conn, uid, **kw):
            if "boom" in kw["url"]:
                raise RuntimeError("db down")
            if "race" in kw["url"]:
                raise FeedValidationError("Feed with this URL already exists")
            return {"feed_id": 5, "feed_name": "n", "url": kw["url"], "category": "Tech", "category_id": 1}

        fetch = AsyncMock(side_effect=[RuntimeError("bad xml")])
        items = [{"url": u, "category": "Tech"} for u in ("https://boom.test/r", "https://race.test/r", "https://ok.test/r")]
        with patch.object(feed_service, "add_feed_for_user", new=add):
            results = run(feed_management.bulk_add_feeds(self.conn, 7, items))
            run(feed_management.fetch_added_feeds(results, 7, fetch_fn=fetch))
        self.assertEqual([r["status"] for r in results], ["failed", "duplicate", "added"])
        self.assertIn("fetch_error", results[2])
        self.assertNotIn("_feed_info", results[2])


class ApiGateTests(unittest.TestCase):
    user = {"id": 7, "role": "user", "username": "alice"}

    def _call(self, method, path, *, settings, conn=None, **kw):
        conn = conn or FakeConn()
        conn.fetchrow_orig = conn.fetchrow

        async def fetchrow(sql, *args):
            if "external_api" in sql or "FROM user_external_api_settings" in sql:
                return settings
            return await conn.fetchrow_orig(sql, *args)

        conn.fetchrow = fetchrow
        client = TestClient(build_test_app(make_auth_mock(self.user, auth_method="api_token")))
        with ExitStack() as stack:
            stack.enter_context(patch("backend.external_api.database.get_db_connection", new=AsyncMock(return_value=conn)))
            stack.enter_context(patch("backend.external_api.database.release_db_connection", new=AsyncMock()))
            stack.enter_context(patch("backend.external_api.cache.invalidate_feeds_cache"))
            return getattr(client, method)(path, **kw), conn

    def _settings(self, write):
        return {"is_enabled": True, "sse_enabled": True, "write_enabled": write}

    def test_real_writes_need_write_toggle_but_dry_run_does_not(self):
        calls = [
            ("post", "/api/external/categories", {"name": "X"}),
            ("put", "/api/external/categories/2", {"name": "Y"}),
            ("post", "/api/external/feeds/bulk-add", {"feeds": [{"url": "https://z.test/r", "category": "Tech"}]}),
            ("post", "/api/external/feeds/bulk-categorize", {"assignments": [{"feed_id": 10, "category": "X"}]}),
            ("post", "/api/external/feeds/bulk-status", {"feed_ids": [10], "is_active": False}),
        ]
        for method, path, body in calls:
            resp, conn = self._call(method, path, settings=self._settings(False), json=body)
            self.assertEqual(resp.status_code, 403, path)
            self.assertEqual(conn.executed, [], path)
            resp, conn = self._call(method, path, settings=self._settings(False), json={**body, "dry_run": True})
            self.assertEqual(resp.status_code, 200, path)
            self.assertTrue(resp.json()["dry_run"])
            self.assertEqual(conn.executed, [], path)
        resp, _ = self._call("delete", "/api/external/categories/2", settings=self._settings(False))
        self.assertEqual(resp.status_code, 403)

    def test_disabled_api_blocks_even_dry_run(self):
        resp, _ = self._call("post", "/api/external/feeds/bulk-status", settings={"is_enabled": False, "sse_enabled": False, "write_enabled": False},
                             json={"feed_ids": [10], "is_active": False, "dry_run": True})
        self.assertEqual(resp.status_code, 403)

    def test_category_lifecycle_status_codes(self):
        s = self._settings(True)
        resp, conn = self._call("post", "/api/external/categories", settings=s, json={"name": " tech "})
        self.assertEqual(resp.json()["created"], False)
        self.assertEqual(resp.json()["category"]["name"], "Tech")
        resp, conn = self._call("post", "/api/external/categories", settings=s, json={"name": "Fresh"})
        self.assertTrue(resp.json()["created"])
        resp, _ = self._call("put", "/api/external/categories/3", settings=s, json={"name": "Mine"})
        self.assertEqual(resp.status_code, 404)
        resp, _ = self._call("put", "/api/external/categories/2", settings=s, json={"name": "TECH"})
        self.assertEqual(resp.status_code, 400)
        resp, _ = self._call("delete", "/api/external/categories/1", settings=s)
        self.assertEqual(resp.status_code, 409)
        resp, _ = self._call("delete", "/api/external/categories/2", settings=s)
        self.assertEqual(resp.status_code, 200)

    def test_bulk_add_endpoint_fetches_and_returns_per_item_results(self):
        s = self._settings(True)
        info = {"feed_id": 77, "feed_name": "N", "url": "https://n.test/r", "category": "Tech", "category_id": 1}
        fetch = AsyncMock(return_value=3)
        resp, _ = self._call(
            "post", "/api/external/feeds/bulk-add", settings=s,
            json={"feeds": [{"url": "https://n.test/r"}, {"url": "https://a.test/rss"}], "default_category": "Tech"},
            extra=None,
        ) if False else (None, None)
        with patch.object(feed_service, "add_feed_for_user", new=AsyncMock(return_value=info)), \
             patch.object(feed_service, "default_initial_fetch", new=fetch):
            resp, _ = self._call(
                "post", "/api/external/feeds/bulk-add", settings=s,
                json={"feeds": [{"url": "https://n.test/r"}, {"url": "https://a.test/rss"}], "default_category": "Tech"},
            )
        body = resp.json()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(body["summary"], {"total": 2, "added": 1, "duplicate": 1})
        self.assertEqual(body["results"][0]["articles_added"], 3)

    def test_bulk_request_size_validation(self):
        s = self._settings(True)
        resp, _ = self._call("post", "/api/external/feeds/bulk-add", settings=s,
                             json={"feeds": [{"url": f"https://x{i}.test"} for i in range(26)], "default_category": "T"})
        self.assertEqual(resp.status_code, 422)
        resp, _ = self._call("post", "/api/external/feeds/bulk-status", settings=s, json={"feed_ids": [], "is_active": True})
        self.assertEqual(resp.status_code, 422)

    def test_update_feed_by_category_name_and_conflict(self):
        s = self._settings(True)
        resp, conn = self._call("put", "/api/external/feeds/10", settings=s, json={"category": "Empty"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(conn.feeds[0]["category"], "Empty")
        self.assertEqual(conn.articles[0]["category"], "Empty")
        resp, _ = self._call("put", "/api/external/feeds/10", settings=s, json={"category": "X", "category_id": 2})
        self.assertEqual(resp.status_code, 400)
        resp, conn = self._call("put", "/api/external/feeds/20", settings=s, json={"category": "Brand New"})
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(any(c["name"] == "Brand New" for c in conn.categories))


if __name__ == "__main__":
    unittest.main()
