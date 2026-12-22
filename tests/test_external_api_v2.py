import sys
import types
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient


worker_stub = types.ModuleType("backend.worker")


async def _stub_extract_article_content_with_readability(url: str) -> str | None:
    return None


worker_stub.extract_article_content_with_readability = (
    _stub_extract_article_content_with_readability
)
sys.modules.setdefault("backend.worker", worker_stub)


# backend.keyword_filter and backend.reports pull in optional heavyweight
# dependencies (openai / markdown2); stub them so the lazily-imported helpers
# used by the Layer 3 endpoints can be exercised (and patched) in tests.
keyword_filter_stub = types.ModuleType("backend.keyword_filter")


async def _stub_get_filter_statistics(conn, user_id, category_id=None, days=30):
    return {"filters": [], "total_filters": 0, "days": days}


keyword_filter_stub.get_filter_statistics = _stub_get_filter_statistics
sys.modules.setdefault("backend.keyword_filter", keyword_filter_stub)

reports_stub = types.ModuleType("backend.reports")
reports_stub._scheduler = None
reports_stub.list_user_report_files = lambda user_id: []


def _stub_read_report_content(user_id, filename):
    return None


reports_stub.read_report_content = _stub_read_report_content


async def _stub_load_and_schedule_reports(scheduler):
    return None


reports_stub.load_and_schedule_reports = _stub_load_and_schedule_reports
sys.modules.setdefault("backend.reports", reports_stub)

from backend import external_api  # noqa: E402


def make_auth_mock(user=None, auth_method="session_cookie"):
    async def _mock_auth(request, *args, **kwargs):
        if user is None:
            return None
        request.state.auth_method = auth_method
        return user

    return _mock_auth


def build_test_app(auth_callable):
    app = FastAPI()

    @app.middleware("http")
    async def auth_guard(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api"):
            user = await auth_callable(request)
            if not user:
                return JSONResponse({"detail": "Authentication required"}, status_code=401)
            request.state.user = user
            if (
                getattr(request.state, "auth_method", None) == "api_token"
                and not path.startswith("/api/external")
            ):
                return JSONResponse(
                    {
                        "detail": "API tokens can only access dedicated external API endpoints"
                    },
                    status_code=403,
                )

        return await call_next(request)

    app.include_router(external_api.router)
    return app


SETTINGS_ENABLED = {
    "is_enabled": True,
    "sse_enabled": True,
    "write_enabled": False,
}

SETTINGS_WRITE_ENABLED = {
    "is_enabled": True,
    "sse_enabled": True,
    "write_enabled": True,
}


class ExternalApiV2Tests(unittest.TestCase):
    def setUp(self):
        self.user = {"id": 7, "role": "user", "username": "alice"}

    def _client(self, auth_method="api_token"):
        return TestClient(
            build_test_app(make_auth_mock(self.user, auth_method=auth_method))
        )

    def _request(self, method, path, *, conn, guard=None, extra_patches=(), **kwargs):
        """PATCH the DB helpers (and optionally the enabled-guard) around one call."""
        auth_method = kwargs.pop("auth_method", "api_token")
        with ExitStack() as stack:
            stack.enter_context(
                patch(
                    "backend.external_api.database.get_db_connection",
                    new=AsyncMock(return_value=conn),
                )
            )
            stack.enter_context(
                patch(
                    "backend.external_api.database.release_db_connection",
                    new=AsyncMock(),
                )
            )
            if guard is not None:
                stack.enter_context(
                    patch(
                        "backend.external_api._require_external_api_enabled",
                        new=AsyncMock(return_value=guard),
                    )
                )
            for entered in extra_patches:
                stack.enter_context(entered)
            return getattr(self._client(auth_method=auth_method), method)(path, **kwargs)

    @staticmethod
    def _article_row(article_id, title):
        return {
            "id": article_id,
            "title": title,
            "link": f"https://example.com/{article_id}",
            "description": "desc",
            "thumbnail": None,
            "published": "Wed",
            "published_datetime": None,
            "category": "Markets",
            "source": "Reuters",
            "story_group_id": None,
            "starred": False,
            "is_read": False,
            "feed_id": 10,
            "feed_name": "Feed A",
            "feed_url": "https://example.com/rss",
            "content": "<p>body</p>",
        }

    # --- Gates ---------------------------------------------------------------

    def test_trending_blocked_when_api_disabled(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = None  # no settings row -> enabled=False

        response = self._request("get", "/api/external/trending", conn=conn)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json()["detail"], "External API is disabled for this account"
        )

    def test_write_endpoints_blocked_without_write_toggle(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = dict(SETTINGS_ENABLED)

        star = self._request(
            "post", "/api/external/articles/5/star", conn=conn, json={"starred": True}
        )
        mark = self._request(
            "post", "/api/external/articles/mark-read", conn=conn, json={"article_ids": [5]}
        )

        self.assertEqual(star.status_code, 403)
        self.assertEqual(mark.status_code, 403)
        self.assertEqual(
            star.json()["detail"],
            "External API write operations are disabled for this account",
        )
        self.assertEqual(mark.json()["detail"], star.json()["detail"])
        conn.execute.assert_not_awaited()

    # --- Config (write toggle persistence) ------------------------------------

    def test_put_config_persists_write_enabled(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = {
            "is_enabled": True,
            "sse_enabled": False,
            "write_enabled": False,
        }

        response = self._request(
            "put",
            "/api/external/config",
            conn=conn,
            auth_method="session_cookie",
            json={"write_enabled": True},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["enabled"])
        self.assertFalse(payload["sse_enabled"])
        self.assertTrue(payload["write_enabled"])

        sql = conn.execute.call_args[0][0]
        self.assertIn("write_enabled", sql)
        self.assertEqual(conn.execute.call_args[0][1:], (7, True, False, True))

    def test_get_config_returns_write_enabled(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = dict(SETTINGS_WRITE_ENABLED)

        response = self._request(
            "get",
            "/api/external/config",
            conn=conn,
            auth_method="session_cookie",
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["write_enabled"])
        self.assertEqual(payload["endpoints"]["for_you"], "/api/external/for-you")
        self.assertEqual(
            payload["endpoints"]["articles_mark_read"],
            "/api/external/articles/mark-read",
        )

    # --- Trending --------------------------------------------------------------

    def test_trending_returns_stored_terms(self):
        conn = AsyncMock()
        conn.fetch.return_value = [
            {
                "category": "Markets",
                "term": "inflation",
                "article_count": 8,
                "source_count": 4,
            }
        ]

        response = self._request(
            "get", "/api/external/trending", conn=conn, guard=self.user
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["items"],
            [
                {
                    "category": "Markets",
                    "term": "inflation",
                    "article_count": 8,
                    "source_count": 4,
                }
            ],
        )
        sql, *params = conn.fetch.call_args[0]
        self.assertIn("trending_topics", sql)
        self.assertEqual(params, [7, 12])

    # --- For you ---------------------------------------------------------------

    def test_for_you_preserves_ranking_order_and_attaches_score(self):
        conn = AsyncMock()
        conn.fetch.return_value = [
            self._article_row(2, "Second"),
            self._article_row(5, "First"),
        ]
        ranked = [
            (5, 12.5, ["Fresh", "Trending"]),
            (2, 3.25, []),
        ]

        response = self._request(
            "get",
            "/api/external/for-you?limit=10",
            conn=conn,
            guard=self.user,
            extra_patches=[
                patch(
                    "backend.ranking.compute_for_you",
                    new=AsyncMock(return_value=ranked),
                )
            ],
        )

        self.assertEqual(response.status_code, 200)
        items = response.json()["items"]
        self.assertEqual([item["id"] for item in items], [5, 2])
        self.assertEqual([item["score"] for item in items], [12.5, 3.25])
        self.assertEqual(items[0]["reasons"], ["Fresh", "Trending"])
        self.assertEqual(items[1]["reasons"], [])
        self.assertEqual(items[0]["title"], "First")
        self.assertIn("feed", items[0])

        sql = conn.fetch.call_args[0][0]
        self.assertIn("ANY($2)", sql)

    # --- Updates ---------------------------------------------------------------

    def test_updates_counts_new_articles_since_timestamp(self):
        conn = AsyncMock()
        conn.fetchval.return_value = 4
        conn.fetch.return_value = [
            {"category": "Markets", "count": 3},
            {"category": "Tech", "count": 1},
        ]

        response = self._request(
            "get",
            "/api/external/updates?since=2026-09-07T00:00:00Z",
            conn=conn,
            guard=self.user,
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["total"], 4)
        self.assertEqual(payload["by_category"], {"Markets": 3, "Tech": 1})
        self.assertIn("timestamp", payload)
        # counted strictly after `since`, scoped to the token owner
        count_sql = conn.fetchval.call_args[0][0]
        self.assertIn("published_datetime > $2", count_sql)
        self.assertIn("user_id = $1", count_sql)

    def test_updates_rejects_bad_timestamp(self):
        conn = AsyncMock()

        response = self._request(
            "get", "/api/external/updates?since=not-a-date", conn=conn, guard=self.user
        )

        self.assertEqual(response.status_code, 400)

    # --- Notifications ---------------------------------------------------------

    def test_notifications_paginates_newest_first(self):
        conn = AsyncMock()
        sent_at = datetime(2026, 9, 8, 10, 0, tzinfo=timezone.utc)
        conn.fetch.return_value = [
            {
                "id": 11,
                "kind": "article_match",
                "channel": "telegram",
                "title": "Alert",
                "body": "Body",
                "link": "https://example.com/5",
                "article_id": 5,
                "is_read": False,
                "sent_at": sent_at,
            }
        ]
        conn.fetchval.return_value = 45

        response = self._request(
            "get", "/api/external/notifications?limit=40", conn=conn, guard=self.user
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(
            payload["items"][0],
            {
                "id": 11,
                "kind": "article_match",
                "channel": "telegram",
                "title": "Alert",
                "body": "Body",
                "link": "https://example.com/5",
                "article_id": 5,
                "is_read": False,
                "sent_at": "2026-09-08T10:00:00+00:00",
            },
        )
        self.assertEqual(
            payload["pagination"],
            {"limit": 40, "offset": 0, "total": 45, "has_more": True},
        )
        sql, *params = conn.fetch.call_args[0]
        self.assertIn("ORDER BY sent_at DESC", sql)
        self.assertIn("user_id = $1", sql)
        self.assertEqual(params, [7, 40, 0])

    def test_notifications_unread_only_adds_filter(self):
        conn = AsyncMock()
        conn.fetch.return_value = []
        conn.fetchval.return_value = 0

        response = self._request(
            "get",
            "/api/external/notifications?unread_only=true",
            conn=conn,
            guard=self.user,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["items"], [])
        sql = conn.fetch.call_args[0][0]
        self.assertIn("is_read = false", sql)

    # --- Summarize -------------------------------------------------------------

    def test_summarize_success(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = {
            "title": "Big story",
            "description": "short",
            "content": "<p>Hello world body</p>",
        }
        create = AsyncMock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="  A summary.  "))]
            )
        )

        response = self._request(
            "post",
            "/api/external/articles/5/summarize",
            conn=conn,
            guard=self.user,
            extra_patches=[
                patch(
                    "backend.ai_summary._build_openai_client",
                    new=lambda: SimpleNamespace(
                        chat=SimpleNamespace(
                            completions=SimpleNamespace(create=create)
                        )
                    ),
                )
            ],
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["success"])
        self.assertEqual(payload["summary"], "A summary.")
        self.assertEqual(payload["title"], "Big story")
        self.assertEqual(payload["article_id"], 5)

        fetch_sql = conn.fetchrow.call_args[0][0]
        self.assertIn("user_id = $1 AND id = $2", fetch_sql)
        prompt = create.call_args.kwargs["messages"][1]["content"]
        self.assertIn("Hello world body", prompt)
        self.assertNotIn("<p>", prompt)

    def test_summarize_returns_404_for_missing_article(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = None

        response = self._request(
            "post",
            "/api/external/articles/999/summarize",
            conn=conn,
            guard=self.user,
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Article not found")

    def test_summarize_returns_500_on_ai_failure(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = {
            "title": "Big story",
            "description": "short",
            "content": "<p>Hello world body</p>",
        }

        response = self._request(
            "post",
            "/api/external/articles/5/summarize",
            conn=conn,
            guard=self.user,
            extra_patches=[
                patch(
                    "backend.ai_summary._build_openai_client",
                    side_effect=RuntimeError("no api key"),
                )
            ],
        )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"error": "Failed to generate summary"})

    # --- Star ------------------------------------------------------------------

    def test_star_upserts_user_article_state(self):
        conn = AsyncMock()
        conn.fetchrow.side_effect = [
            dict(SETTINGS_WRITE_ENABLED),  # write guard settings
            {"id": 5, "link": "https://example.com/5"},  # owned article
            None,  # no existing user_article_state row
        ]

        response = self._request(
            "post", "/api/external/articles/5/star", conn=conn, json={"starred": True}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"success": True, "article_id": 5, "starred": True}
        )

        sql, *params = conn.execute.call_args[0]
        self.assertIn("INSERT INTO user_article_state", sql)
        self.assertIn("ON CONFLICT (user_id, article_link)", sql)
        self.assertEqual(params, [7, 5, "https://example.com/5", False, True, False])

    def test_star_returns_404_for_foreign_article(self):
        conn = AsyncMock()
        conn.fetchrow.side_effect = [
            dict(SETTINGS_WRITE_ENABLED),
            None,  # article lookup misses
        ]

        response = self._request(
            "post", "/api/external/articles/5/star", conn=conn, json={"starred": True}
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Article not found")
        conn.execute.assert_not_awaited()

    # --- Mark read ---------------------------------------------------------------

    def test_mark_read_upserts_owned_articles_only(self):
        conn = AsyncMock()
        conn.fetch.return_value = [
            {"id": 5, "link": "https://example.com/5"},
            {"id": 6, "link": "https://example.com/6"},
        ]
        conn.fetchrow.side_effect = [
            dict(SETTINGS_WRITE_ENABLED),  # write guard settings
            None,  # existing state for article 5
            None,  # existing state for article 6
        ]

        response = self._request(
            "post", "/api/external/articles/mark-read", conn=conn, json={"article_ids": [5, 6, 99]}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"success": True, "marked": 2})

        fetch_sql, *fetch_params = conn.fetch.call_args[0]
        self.assertIn("user_id = $1 AND id = ANY($2)", fetch_sql)
        self.assertEqual(fetch_params, [7, [5, 6, 99]])

        self.assertEqual(conn.execute.await_count, 2)
        for call in conn.execute.await_args_list:
            sql, *params = call[0]
            self.assertIn("INSERT INTO user_article_state", sql)
            self.assertTrue(params[3])  # is_read
            self.assertEqual(params[0], 7)

    def test_mark_read_counts_only_articles_owned_by_user(self):
        conn = AsyncMock()
        conn.fetch.return_value = [{"id": 6, "link": "https://example.com/6"}]
        conn.fetchrow.side_effect = [
            dict(SETTINGS_WRITE_ENABLED),
            None,
        ]

        response = self._request(
            "post", "/api/external/articles/mark-read", conn=conn, json={"article_ids": [5, 6]}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"success": True, "marked": 1})

    def test_mark_read_rejects_empty_or_oversized_batches(self):
        conn = AsyncMock()

        empty = self._request(
            "post", "/api/external/articles/mark-read", conn=conn, json={"article_ids": []}
        )
        oversized = self._request(
            "post",
            "/api/external/articles/mark-read",
            conn=conn,
            json={"article_ids": list(range(1, 202))},
        )

        self.assertEqual(empty.status_code, 422)
        self.assertEqual(oversized.status_code, 422)


class ExternalApiLayer3Tests(unittest.TestCase):
    """Feed discovery, feed/filter management, and report endpoints."""

    def setUp(self):
        self.user = {"id": 7, "role": "user", "username": "alice"}

    def _client(self, auth_method="api_token"):
        return TestClient(
            build_test_app(make_auth_mock(self.user, auth_method=auth_method))
        )

    def _request(self, method, path, *, conn, guard=None, write_guard=None, extra_patches=(), **kwargs):
        """PATCH the DB helpers (and optionally the guards) around one call."""
        auth_method = kwargs.pop("auth_method", "api_token")
        with ExitStack() as stack:
            stack.enter_context(
                patch(
                    "backend.external_api.database.get_db_connection",
                    new=AsyncMock(return_value=conn),
                )
            )
            stack.enter_context(
                patch(
                    "backend.external_api.database.release_db_connection",
                    new=AsyncMock(),
                )
            )
            if guard is not None:
                stack.enter_context(
                    patch(
                        "backend.external_api._require_external_api_enabled",
                        new=AsyncMock(return_value=guard),
                    )
                )
            if write_guard is not None:
                stack.enter_context(
                    patch(
                        "backend.external_api._require_external_write_enabled",
                        new=AsyncMock(return_value=write_guard),
                    )
                )
            for entered in extra_patches:
                stack.enter_context(entered)
            return getattr(self._client(auth_method=auth_method), method)(path, **kwargs)

    # --- Gates ---------------------------------------------------------------

    def test_discovery_blocked_when_api_disabled(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = None  # no settings row -> enabled=False

        response = self._request("get", "/api/external/discovery?query=ai", conn=conn)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json()["detail"], "External API is disabled for this account"
        )

    def test_management_writes_blocked_without_write_toggle(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = dict(SETTINGS_ENABLED)

        calls = [
            ("post", "/api/external/feeds", {"url": "https://example.com/rss", "category": "Tech"}),
            ("put", "/api/external/feeds/5", {"polling_interval": 120}),
            ("delete", "/api/external/feeds/5", None),
            ("post", "/api/external/feeds/5/mark-all-read", None),
            ("post", "/api/external/filters", {"name": "F", "filter_type": "keyword", "filter_value": "ai"}),
            ("put", "/api/external/filters/5", {"name": "F", "filter_type": "keyword", "filter_value": "ai"}),
            ("delete", "/api/external/filters/5", None),
            ("post", "/api/external/reports/schedules", {"category": "Tech", "schedule_type": "daily"}),
            ("put", "/api/external/reports/schedules/5", {"category": "Tech", "schedule_type": "daily"}),
            ("delete", "/api/external/reports/schedules/5", None),
        ]
        for method, path, body in calls:
            kwargs = {"json": body} if body is not None else {}
            response = self._request(method, path, conn=conn, **kwargs)
            self.assertEqual(response.status_code, 403, f"{method} {path}")
            self.assertEqual(
                response.json()["detail"],
                "External API write operations are disabled for this account",
                f"{method} {path}",
            )
        conn.execute.assert_not_awaited()

    # --- Discovery -------------------------------------------------------------

    def test_discovery_proxies_and_normalizes_response(self):
        conn = AsyncMock()
        upstream = AsyncMock(
            return_value={
                "source": "smart",
                "input": "ai",
                "entity_name": "AI News",
                "entity_url": "https://example.com",
                "feeds": [
                    {"url": "https://example.com/rss", "label": "Example RSS", "score": 2},
                    {"url": "https://example.com/rss", "label": "Example RSS better", "score": 5},
                    {"url": "https://other.com/feed", "title": "Other Feed"},
                ],
                "preview_items": [{"title": "Preview", "url": "https://example.com/p"}],
            }
        )

        response = self._request(
            "get",
            "/api/external/discovery?query=ai&mode=smart",
            conn=conn,
            guard=self.user,
            extra_patches=[patch("backend.discovery.fetch_discovery_service_payload", new=upstream)],
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["mode"], "smart")
        self.assertEqual(payload["entity_name"], "AI News")
        self.assertEqual(
            [feed["url"] for feed in payload["feeds"]],
            ["https://example.com/rss", "https://other.com/feed"],
        )
        self.assertEqual(payload["feeds"][0]["label"], "Example RSS better")
        self.assertEqual(payload["metadata"]["result_count"], 2)
        self.assertEqual(payload["preview_items"][0]["title"], "Preview")

        path, params = upstream.call_args[0]
        self.assertEqual(path, "/api/v1/resolve")
        self.assertEqual(params["query"], "ai")

    def test_discovery_rejects_invalid_mode(self):
        conn = AsyncMock()

        response = self._request(
            "get", "/api/external/discovery?query=ai&mode=podcast", conn=conn, guard=self.user
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["detail"],
            "Invalid discovery mode. Use smart, website, youtube, or reddit.",
        )

    def test_discovery_maps_upstream_failure(self):
        conn = AsyncMock()
        from backend.discovery import DiscoveryServiceError

        response = self._request(
            "get",
            "/api/external/discovery?query=ai",
            conn=conn,
            guard=self.user,
            extra_patches=[
                patch(
                    "backend.discovery.fetch_discovery_service_payload",
                    new=AsyncMock(side_effect=DiscoveryServiceError(503, "discovery down")),
                )
            ],
        )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"], "discovery down")

    # --- Feed management -------------------------------------------------------

    def test_create_feed_runs_initial_fetch_and_returns_feed_info(self):
        conn = AsyncMock()
        conn.fetchrow.side_effect = [
            None,  # no existing category -> create one
            {"id": 42, "name": "Tech", "priority": 5},  # created category row
        ]
        conn.fetchval.side_effect = [
            5,  # category max priority
            42,  # INSERT category RETURNING id
            3,  # feed max priority
            101,  # created feed id
        ]
        conn.execute.return_value = "INSERT 0 1"
        initial_fetch = AsyncMock(return_value=7)

        response = self._request(
            "post",
            "/api/external/feeds",
            conn=conn,
            write_guard=self.user,
            json={
                "url": "https://example.com/rss",
                "name": "Custom Feed",
                "category": "Tech",
                "polling_interval_hours": 2,
            },
            extra_patches=[
                patch.object(external_api.feed_service, "default_initial_fetch", new=initial_fetch)
            ],
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["articles_added"], 7)
        self.assertFalse(payload["fetch_blocked"])
        self.assertEqual(payload["message"], "Feed added successfully with 7 articles")
        self.assertEqual(payload["feed_id"], 101)
        self.assertEqual(
            payload["feed"],
            {
                "id": 101,
                "name": "Custom Feed",
                "url": "https://example.com/rss",
                "category": "Tech",
                "category_id": 42,
                "polling_interval": 120,
                "fetch_full_content": False,
            },
        )
        # initial fetch ran with the shared core's arguments
        self.assertEqual(
            initial_fetch.call_args[0], (101, "https://example.com/rss", "Tech", "Custom Feed", 7, 42)
        )
        insert_sql = conn.execute.call_args_list[0][0][0]
        self.assertIn("INSERT INTO feeds", insert_sql)

    def test_create_feed_duplicate_url_returns_400(self):
        conn = AsyncMock()
        conn.fetchrow.side_effect = [
            None,
            {"id": 42, "name": "Tech", "priority": 5},
        ]
        conn.fetchval.side_effect = [5, 42, 3]
        conn.execute.return_value = "INSERT 0 0"

        response = self._request(
            "post",
            "/api/external/feeds",
            conn=conn,
            write_guard=self.user,
            json={"url": "https://example.com/rss", "category": "Tech"},
            extra_patches=[
                patch.object(
                    external_api.feed_service,
                    "default_initial_fetch",
                    new=AsyncMock(return_value=0),
                )
            ],
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "Feed with this URL already exists")

    def test_create_feed_invalid_url_returns_400(self):
        conn = AsyncMock()

        response = self._request(
            "post",
            "/api/external/feeds",
            conn=conn,
            write_guard=self.user,
            json={"url": "ftp://example.com/rss", "category": "Tech"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "Invalid URL format")
        conn.execute.assert_not_awaited()

    def test_update_feed_writes_only_provided_fields(self):
        conn = AsyncMock()
        conn.execute.return_value = "UPDATE 1"

        response = self._request(
            "put",
            "/api/external/feeds/5",
            conn=conn,
            write_guard=self.user,
            json={"polling_interval": 120, "isActive": False},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"success": True, "feed_id": 5})

        sql, *params = conn.execute.call_args[0]
        self.assertIn("UPDATE feeds", sql)
        self.assertIn("polling_interval = $1", sql)
        self.assertIn('"isActive" = $2', sql)
        self.assertIn("user_id = $4", sql)
        self.assertEqual(params, [120, False, 5, 7])

    def test_update_feed_unknown_category_returns_400(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = None  # category lookup misses

        response = self._request(
            "put",
            "/api/external/feeds/5",
            conn=conn,
            write_guard=self.user,
            json={"category_id": 99},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "Category not found")

    def test_update_feed_missing_returns_404(self):
        conn = AsyncMock()
        conn.execute.return_value = "UPDATE 0"

        response = self._request(
            "put",
            "/api/external/feeds/5",
            conn=conn,
            write_guard=self.user,
            json={"polling_interval": 120},
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Feed not found")

    def test_delete_feed_and_articles(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = {"id": 5, "user_id": 7}
        conn.execute.return_value = "DELETE 1"

        response = self._request(
            "delete", "/api/external/feeds/5", conn=conn, write_guard=self.user
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"success": True, "deleted": 5})

        articles_sql, *articles_params = conn.execute.call_args_list[0][0]
        feed_sql, *feed_params = conn.execute.call_args_list[1][0]
        self.assertIn("DELETE FROM articles", articles_sql)
        self.assertIn("DELETE FROM feeds", feed_sql)
        self.assertEqual(articles_params, [5, 7])
        self.assertEqual(feed_params, [5, 7])

    def test_delete_feed_missing_returns_404(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = None

        response = self._request(
            "delete", "/api/external/feeds/5", conn=conn, write_guard=self.user
        )

        self.assertEqual(response.status_code, 404)
        conn.execute.assert_not_awaited()

    def test_mark_all_read_marks_unread_articles(self):
        conn = AsyncMock()
        conn.fetchrow.side_effect = [
            {"id": 5},  # owned feed lookup
            None,  # no existing user_article_state row
        ]
        conn.fetch.return_value = [{"id": 11, "link": "https://example.com/11"}]

        response = self._request(
            "post", "/api/external/feeds/5/mark-all-read", conn=conn, write_guard=self.user
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"success": True, "feed_id": 5, "marked": 1})

        fetch_sql, *fetch_params = conn.fetch.call_args[0]
        self.assertIn("a.feed_id = $1", fetch_sql)
        self.assertIn("a.user_id = $3", fetch_sql)
        self.assertIn("uas.is_read IS NULL OR uas.is_read = false", fetch_sql)
        upsert_sql, *upsert_params = conn.execute.call_args[0]
        self.assertIn("INSERT INTO user_article_state", upsert_sql)
        self.assertTrue(upsert_params[3])  # is_read

    def test_mark_all_read_feed_missing_returns_404(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = None

        response = self._request(
            "post", "/api/external/feeds/5/mark-all-read", conn=conn, write_guard=self.user
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Feed not found")

    # --- Filters ---------------------------------------------------------------

    def test_list_filters_with_match_counts(self):
        conn = AsyncMock()
        conn.fetch.return_value = [
            {
                "id": 3,
                "name": "AI watch",
                "category_id": 42,
                "category_name": "Tech",
                "feed_id": None,
                "feed_name": None,
                "mode": "mute",
                "filter_type": "keyword",
                "filter_value": "ai",
                "auto_star": True,
                "auto_notify": True,
                "enabled": True,
                "created_at": datetime(2026, 9, 8, 9, 0, tzinfo=timezone.utc),
                "match_count": 12,
            }
        ]

        response = self._request(
            "get", "/api/external/filters?feed_id=10", conn=conn, guard=self.user
        )

        self.assertEqual(response.status_code, 200)
        items = response.json()["items"]
        self.assertEqual(items[0]["id"], 3)
        self.assertEqual(items[0]["match_count"], 12)
        self.assertEqual(items[0]["created_at"], "2026-09-08T09:00:00+00:00")

        sql, *params = conn.fetch.call_args[0]
        self.assertIn("article_filter_matches", sql)
        self.assertIn("f.feed_id = $2", sql)
        self.assertIn("f.user_id = $1", sql)
        self.assertEqual(params, [7, 10])

    def test_create_filter_compiles_rule_and_inserts(self):
        conn = AsyncMock()
        conn.fetchval.return_value = 9

        response = self._request(
            "post",
            "/api/external/filters",
            conn=conn,
            write_guard=self.user,
            json={"name": "AI watch", "filter_type": "keyword", "filter_value": 'ai AND "regulation"'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"message": "Filter created successfully", "filter_id": 9}
        )

        sql, *params = conn.fetchval.call_args[0]
        self.assertIn("INSERT INTO article_filters", sql)
        self.assertIn("user_id", sql)
        self.assertEqual(params[0], 7)
        self.assertIsNotNone(params[-1])  # compiled query_dsl stored

    def test_create_filter_invalid_rule_returns_400(self):
        conn = AsyncMock()

        response = self._request(
            "post",
            "/api/external/filters",
            conn=conn,
            write_guard=self.user,
            json={"name": "Broken", "filter_type": "keyword", "filter_value": "AND ("},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("Unexpected 'AND'", response.json()["detail"])
        conn.fetchval.assert_not_awaited()

    def test_update_filter_missing_returns_404(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = None

        response = self._request(
            "put",
            "/api/external/filters/5",
            conn=conn,
            write_guard=self.user,
            json={"name": "AI watch", "filter_type": "keyword", "filter_value": "ai"},
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Filter not found")

    def test_delete_filter(self):
        conn = AsyncMock()
        conn.execute.return_value = "DELETE 1"

        response = self._request(
            "delete", "/api/external/filters/5", conn=conn, write_guard=self.user
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"success": True, "deleted": 5})
        sql, *params = conn.execute.call_args[0]
        self.assertIn("DELETE FROM article_filters", sql)
        self.assertEqual(params, [5, 7])

    def test_delete_filter_missing_returns_404(self):
        conn = AsyncMock()
        conn.execute.return_value = "DELETE 0"

        response = self._request(
            "delete", "/api/external/filters/5", conn=conn, write_guard=self.user
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Filter not found")

    def test_statistics_all_wraps_get_filter_statistics(self):
        conn = AsyncMock()
        stats = {
            "filters": [{"id": 3, "name": "AI watch", "match_count": 4}],
            "total_filters": 1,
            "days": 14,
        }

        response = self._request(
            "get",
            "/api/external/filters/statistics/all?days=14",
            conn=conn,
            guard=self.user,
            extra_patches=[
                patch.object(
                    keyword_filter_stub, "get_filter_statistics", new=AsyncMock(return_value=stats)
                )
            ],
        )

        # route-order sanity: the literal path must resolve, not 422 on {filter_id}
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["items"], stats["filters"])
        self.assertEqual(payload["total_filters"], 1)
        self.assertEqual(payload["days"], 14)

    def test_single_filter_statistics_selects_entry(self):
        conn = AsyncMock()
        stats = {
            "filters": [
                {"id": 3, "name": "AI watch", "match_count": 4},
                {"id": 4, "name": "Other", "match_count": 0},
            ],
            "total_filters": 2,
            "days": 30,
        }
        stats_mock = AsyncMock(return_value=stats)

        response = self._request(
            "get",
            "/api/external/filters/3/statistics",
            conn=conn,
            guard=self.user,
            extra_patches=[patch.object(keyword_filter_stub, "get_filter_statistics", new=stats_mock)],
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"id": 3, "name": "AI watch", "match_count": 4})

    def test_single_filter_statistics_missing_returns_404(self):
        conn = AsyncMock()
        stats = {"filters": [], "total_filters": 0, "days": 30}

        response = self._request(
            "get",
            "/api/external/filters/999/statistics",
            conn=conn,
            guard=self.user,
            extra_patches=[
                patch.object(
                    keyword_filter_stub, "get_filter_statistics", new=AsyncMock(return_value=stats)
                )
            ],
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Filter not found")

    # --- Reports ---------------------------------------------------------------

    def test_report_files_list(self):
        conn = AsyncMock()
        files = [
            {
                "filename": "report_Tech_starred_2026-09-08_10-00-00.md",
                "category": "Tech",
                "report_type": "starred",
                "generated_at": "2026-09-08_10-00-00",
                "file_size": 512,
                "path": "reports/user_7/report_Tech_starred_2026-09-08_10-00-00.md",
            }
        ]
        list_mock = unittest.mock.MagicMock(return_value=files)

        response = self._request(
            "get",
            "/api/external/reports/files",
            conn=conn,
            guard=self.user,
            extra_patches=[patch.object(reports_stub, "list_user_report_files", new=list_mock)],
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"items": files})
        list_mock.assert_called_once_with(7)

    def test_report_file_content_returns_markdown(self):
        conn = AsyncMock()
        read_mock = unittest.mock.MagicMock(return_value="# Report\n\nBody")

        response = self._request(
            "get",
            "/api/external/reports/files/report_Tech_starred_2026-09-08_10-00-00.md/content",
            conn=conn,
            guard=self.user,
            extra_patches=[patch.object(reports_stub, "read_report_content", new=read_mock)],
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "filename": "report_Tech_starred_2026-09-08_10-00-00.md",
                "content": "# Report\n\nBody",
            },
        )
        read_mock.assert_called_once_with(7, "report_Tech_starred_2026-09-08_10-00-00.md")

    def test_report_file_content_rejects_invalid_filenames(self):
        conn = AsyncMock()

        response = self._request(
            "get",
            "/api/external/reports/files/notes.txt/content",
            conn=conn,
            guard=self.user,
            extra_patches=[
                patch.object(
                    reports_stub,
                    "read_report_content",
                    new=unittest.mock.MagicMock(side_effect=ValueError("Invalid filename format")),
                )
            ],
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "Invalid filename format")

    def test_report_file_content_missing_returns_404(self):
        conn = AsyncMock()

        response = self._request(
            "get",
            "/api/external/reports/files/report_Tech_starred_2026-09-08_10-00-00.md/content",
            conn=conn,
            guard=self.user,
            extra_patches=[
                patch.object(reports_stub, "read_report_content", new=unittest.mock.MagicMock(return_value=None))
            ],
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Report file not found")

    def test_report_schedules_list(self):
        conn = AsyncMock()
        conn.fetch.return_value = [
            {
                "id": 5,
                "category": "Tech",
                "schedule_type": "daily",
                "schedule_hour": 8,
                "schedule_minute": 30,
                "enabled": True,
                "created_at": datetime(2026, 9, 1, 8, 30, tzinfo=timezone.utc),
                "updated_at": datetime(2026, 9, 1, 8, 30, tzinfo=timezone.utc),
            }
        ]

        response = self._request(
            "get", "/api/external/reports/schedules", conn=conn, guard=self.user
        )

        self.assertEqual(response.status_code, 200)
        items = response.json()["items"]
        self.assertEqual(items[0]["id"], 5)
        self.assertEqual(items[0]["schedule_hour"], 8)
        self.assertEqual(items[0]["created_at"], "2026-09-01T08:30:00+00:00")

        sql, *params = conn.fetch.call_args[0]
        self.assertIn("FROM report_schedules", sql)
        self.assertIn("user_id = $1", sql)

    def test_report_schedule_create_and_duplicate(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = {"id": 1, "name": "Tech"}
        conn.fetchval.side_effect = [
            None,  # no duplicate schedule
            77,  # INSERT RETURNING id
        ]

        response = self._request(
            "post",
            "/api/external/reports/schedules",
            conn=conn,
            write_guard=self.user,
            json={"category": "Tech", "schedule_type": "daily", "schedule_hour": 8, "schedule_minute": 30},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["id"], 77)
        self.assertEqual(payload["message"], "Schedule created successfully")
        insert_sql, *insert_params = conn.fetchval.call_args[0]
        self.assertIn("INSERT INTO report_schedules", insert_sql)
        self.assertEqual(insert_params[0], 7)

        # duplicate schedule for the same category/type
        dup_conn = AsyncMock()
        dup_conn.fetchrow.return_value = {"id": 1, "name": "Tech"}
        dup_conn.fetchval.return_value = 55  # existing schedule id

        dup = self._request(
            "post",
            "/api/external/reports/schedules",
            conn=dup_conn,
            write_guard=self.user,
            json={"category": "Tech", "schedule_type": "daily"},
        )

        self.assertEqual(dup.status_code, 400)
        self.assertIn("Schedule already exists", dup.json()["detail"])

    def test_report_schedule_create_unknown_category_returns_400(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = None

        response = self._request(
            "post",
            "/api/external/reports/schedules",
            conn=conn,
            write_guard=self.user,
            json={"category": "Nope", "schedule_type": "daily"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("does not exist", response.json()["detail"])

    def test_report_schedule_update_and_delete_not_found(self):
        conn = AsyncMock()
        conn.fetchrow.return_value = {"id": 1, "name": "Tech"}
        conn.fetchval.return_value = False  # schedule exists check fails

        update = self._request(
            "put",
            "/api/external/reports/schedules/5",
            conn=conn,
            write_guard=self.user,
            json={"category": "Tech", "schedule_type": "daily"},
        )
        self.assertEqual(update.status_code, 404)
        self.assertEqual(update.json()["detail"], "Schedule not found")

        delete_conn = AsyncMock()
        delete_conn.execute.return_value = "DELETE 0"

        delete = self._request(
            "delete",
            "/api/external/reports/schedules/5",
            conn=delete_conn,
            write_guard=self.user,
        )
        self.assertEqual(delete.status_code, 404)
        self.assertEqual(delete.json()["detail"], "Schedule not found")

    def test_report_schedule_delete_success(self):
        conn = AsyncMock()
        conn.execute.return_value = "DELETE 1"

        response = self._request(
            "delete",
            "/api/external/reports/schedules/5",
            conn=conn,
            write_guard=self.user,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"success": True, "deleted": 5})
        sql, *params = conn.execute.call_args[0]
        self.assertIn("DELETE FROM report_schedules", sql)
        self.assertEqual(params, [5, 7])


if __name__ == "__main__":
    unittest.main()
