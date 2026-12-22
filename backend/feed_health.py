"""Which feeds are failing, stale or paused."""

import logging

from fastapi import APIRouter, HTTPException, Request

from backend import database
from backend.auth import require_request_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/feed-health", tags=["feed_health"])

# The Go scheduler's default POLLING_ERROR_LIMIT: it stops polling at this count
GIVE_UP_AFTER = 10


@router.get("")
async def feed_health(request: Request):
    user = require_request_user(request)
    conn = await database.get_db_connection()
    try:
        rows = await conn.fetch(
            """
            SELECT f.id, f.name, f.url, f.category,
                   COALESCE(f."isActive", true) AS active,
                   COALESCE(f.parsing_error_count, 0) AS error_count,
                   f.parsing_error_msg AS error,
                   f.checked_at AS last_checked_at,
                   a.last_article_at,
                   COALESCE(a.articles_7d, 0) AS articles_7d,
                   COALESCE(a.last_article_at < NOW() - INTERVAL '30 days', true) AS quiet
            FROM feeds f
            LEFT JOIN (
                SELECT feed_id,
                       MAX(published_datetime) AS last_article_at,
                       COUNT(*) FILTER (
                           WHERE published_datetime >= NOW() - INTERVAL '7 days'
                       ) AS articles_7d
                FROM articles
                WHERE feed_id IN (SELECT id FROM feeds WHERE user_id = $1)
                GROUP BY feed_id
            ) a ON a.feed_id = f.id
            WHERE f.user_id = $1
            ORDER BY f.category, f.name
            """,
            user["id"],
        )
    finally:
        await database.release_db_connection(conn)

    feeds = []
    for row in rows:
        if not row["active"]:
            status = "paused"
        elif row["error_count"] > 0:
            status = "failing"
        elif row["quiet"] and not row["url"].startswith("newsletter://"):
            status = "stale"
        else:
            status = "ok"
        checked, latest = row["last_checked_at"], row["last_article_at"]
        feeds.append(
            {
                "id": row["id"],
                "name": row["name"],
                "url": row["url"],
                "category": row["category"],
                "status": status,
                "error_count": row["error_count"],
                "error": (row["error"] or "")[:300] or None,
                "gave_up": row["error_count"] >= GIVE_UP_AFTER,
                "last_checked_at": checked.isoformat() if checked else None,
                "last_article_at": latest.isoformat() if latest else None,
                "articles_7d": row["articles_7d"],
            }
        )
    return {"feeds": feeds}


@router.post("/{feed_id}/retry")
async def retry_feed(feed_id: int, request: Request):
    """Clear the error count so the scheduler picks the feed up on its next pass."""
    user = require_request_user(request)
    conn = await database.get_db_connection()
    try:
        found = await conn.fetchval(
            """
            UPDATE feeds
            SET parsing_error_count = 0, parsing_error_msg = '', next_check_at = NOW()
            WHERE id = $1 AND user_id = $2
            RETURNING id
            """,
            feed_id,
            user["id"],
        )
    finally:
        await database.release_db_connection(conn)
    if found is None:
        raise HTTPException(status_code=404, detail="Feed not found")
    return {"message": "Feed queued for retry"}
