from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock

from backend.feed_management import bulk_add_feeds


class ImportEdgeTests(IsolatedAsyncioTestCase):
    async def test_bad_url_isolated_and_preview_never_writes(self):
        conn = MagicMock()
        conn.fetch = AsyncMock(side_effect=[[{"id": 1, "url": "https://["}], []])
        urls = ["https://[", "http://", "https://x:bad/", "https://site/rss", "https://SITE/rss#x"]
        results = await bulk_add_feeds(
            conn, 7, [{"url": url} for url in urls], default_category="News", dry_run=True
        )
        self.assertEqual([r["status"] for r in results],
                         ["invalid"] * 3 + ["would_add", "duplicate_in_request"])
        conn.execute.assert_not_called()
        conn.transaction.assert_not_called()
