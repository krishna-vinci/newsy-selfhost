from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock

from backend import feed_service


class CategoryReferenceTests(IsolatedAsyncioTestCase):
    async def test_filter_or_ai_match_prevents_cascade(self):
        conn = MagicMock()
        conn.fetchrow = AsyncMock(return_value={"id": 5, "name": "Tech", "is_default": False})
        conn.fetchval = AsyncMock(side_effect=[0, 0, 0, True])
        conn.execute = AsyncMock()
        with self.assertRaisesRegex(feed_service.ResourceConflictError, "filters"):
            await feed_service.remove_empty_category_for_user(conn, 7, 5)
        conn.transaction.return_value.__aenter__.assert_awaited_once()
        self.assertIn("FOR UPDATE", conn.fetchrow.await_args.args[0])
        self.assertEqual(conn.fetchrow.await_args.args[1:], (5, 7))
        query = conn.fetchval.await_args.args[0]
        self.assertIn("article_filters", query)
        self.assertIn("article_ai_matches", query)
        conn.execute.assert_not_awaited()
