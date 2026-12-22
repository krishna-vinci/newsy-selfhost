"""
Feed management, shared by the session app and the external API.

`add_feed_for_user` / `update_feed_for_user` / `delete_feed_for_user` /
`mark_feed_articles_read_for_user` contain the database core that used to
live inline in main.py's `/api/add-feed`, `/api/feed/{id}` PUT/DELETE and
`/api/feed/mark-all-read` handlers. Functions take an asyncpg connection and
a user_id and keep every query user-scoped; HTTP concerns stay with the
callers. Validation problems raise `FeedValidationError` (a ValueError) and
callers map that to their own 4xx response.
"""

import logging
from urllib.parse import urlsplit
from datetime import datetime, timedelta

import httpx
import pytz

logger = logging.getLogger(__name__)

# Indian Standard Time
IST = pytz.timezone("Asia/Kolkata")


class FeedValidationError(ValueError):
    """Invalid feed input (bad URL, missing fields, duplicate). HTTP 400."""


class ResourceNotFoundError(FeedValidationError):
    """Feed or category missing or owned by another account. HTTP 404."""


class ResourceConflictError(FeedValidationError):
    """Operation refused because of current state (e.g. category not empty). HTTP 409."""


MAX_CATEGORY_NAME_LENGTH = 100


def clean_category_name(name: str | None) -> str:
    """Strip and validate a category name; raises FeedValidationError."""
    cleaned = (name or "").strip()
    if not cleaned:
        raise FeedValidationError("Category name is required")
    if len(cleaned) > MAX_CATEGORY_NAME_LENGTH:
        raise FeedValidationError(
            f"Category name must be at most {MAX_CATEGORY_NAME_LENGTH} characters"
        )
    return cleaned


def validate_feed_input(url: str | None, category_name: str | None) -> tuple[str, str]:
    """Shared URL/category validation used by single and bulk add."""
    url = (url or "").strip()
    category_name = (category_name or "").strip()
    if not url or not category_name:
        raise FeedValidationError("URL and category are required")
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.port == 0 or any(c.isspace() for c in parsed.netloc)):
            raise ValueError
    except ValueError:
        raise FeedValidationError("Invalid URL format") from None
    return url, clean_category_name(category_name)


async def get_or_create_user_category(conn, user_id: int, category_name: str):
    normalized_name = category_name.strip()
    existing = await conn.fetchrow(
        "SELECT id, name, priority FROM categories WHERE user_id = $1 AND LOWER(name) = LOWER($2)",
        user_id,
        normalized_name,
    )
    if existing:
        return existing

    max_priority = await conn.fetchval(
        "SELECT COALESCE(MAX(priority), -1) FROM categories WHERE user_id = $1",
        user_id,
    )
    category_id = await conn.fetchval(
        """
        INSERT INTO categories (user_id, name, priority)
        VALUES ($1, $2, $3)
        RETURNING id
        """,
        user_id,
        normalized_name,
        max_priority + 1,
    )
    return await conn.fetchrow(
        "SELECT id, name, priority FROM categories WHERE id = $1",
        category_id,
    )


async def get_user_feed_by_id(conn, user_id: int, feed_id: int):
    return await conn.fetchrow(
        "SELECT * FROM feeds WHERE id = $1 AND user_id = $2",
        feed_id,
        user_id,
    )


async def get_user_category_by_id(conn, user_id: int, category_id: int):
    return await conn.fetchrow(
        "SELECT * FROM categories WHERE id = $1 AND user_id = $2",
        category_id,
        user_id,
    )


async def upsert_user_article_state(
    conn,
    *,
    user_id: int,
    article_id: int,
    article_link: str,
    is_read: bool | None = None,
    is_saved: bool | None = None,
    opened: bool = False,
):
    existing = await conn.fetchrow(
        "SELECT is_read, is_saved FROM user_article_state WHERE user_id = $1 AND article_id = $2",
        user_id,
        article_id,
    )
    final_is_read = (
        existing["is_read"] if existing and is_read is None else bool(is_read)
    )
    final_is_saved = (
        existing["is_saved"] if existing and is_saved is None else bool(is_saved)
    )
    await conn.execute(
        """
        INSERT INTO user_article_state (user_id, article_id, article_link, is_read, read_at, is_saved, saved_at, opened_at)
        VALUES ($1, $2, $3, $4, CASE WHEN $4 THEN CURRENT_TIMESTAMP ELSE NULL END, $5, CASE WHEN $5 THEN CURRENT_TIMESTAMP ELSE NULL END, CASE WHEN $6 THEN CURRENT_TIMESTAMP ELSE NULL END)
        ON CONFLICT (user_id, article_link)
        DO UPDATE SET
            article_id = EXCLUDED.article_id,
            is_read = EXCLUDED.is_read,
            read_at = CASE WHEN EXCLUDED.is_read THEN CURRENT_TIMESTAMP ELSE user_article_state.read_at END,
            is_saved = EXCLUDED.is_saved,
            saved_at = CASE WHEN EXCLUDED.is_saved THEN CURRENT_TIMESTAMP ELSE NULL END,
            opened_at = COALESCE(user_article_state.opened_at, EXCLUDED.opened_at)
        """,
        user_id,
        article_id,
        article_link,
        final_is_read,
        final_is_saved,
        opened,
    )


async def add_feed_for_user(
    conn,
    user_id: int,
    *,
    url: str,
    category_name: str,
    name: str = "",
    retention_days: int | None = None,
    polling_interval: int = 60,
    fetch_full_content: bool = False,
) -> dict:
    """Validate and insert a feed row (no initial fetch).

    Returns {"feed_id", "feed_name", "url", "category", "category_id"} for the
    created feed. Raises FeedValidationError with a client-facing message for
    missing fields, bad URL format, or a duplicate URL.
    """
    url, category_name = validate_feed_input(url, category_name)
    name = (name or "").strip()

    feed_name = name or url.split("/")[-1] or "Custom Feed"

    category_row = await get_or_create_user_category(conn, user_id, category_name)

    max_priority = await conn.fetchval(
        "SELECT COALESCE(MAX(priority), -1) FROM feeds WHERE user_id = $1 AND category_id = $2",
        user_id,
        category_row["id"],
    )

    result = await conn.execute(
        """
        INSERT INTO feeds (user_id, category_id, name, url, category, "isActive", priority, display_order, retention_days, polling_interval, fetch_full_content)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
        ON CONFLICT (user_id, url)
        WHERE user_id IS NOT NULL
        DO NOTHING;
        """,
        user_id,
        category_row["id"],
        feed_name,
        url,
        category_row["name"],
        True,
        max_priority + 1,
        max_priority + 1,
        retention_days,
        polling_interval,
        fetch_full_content,
    )
    if result == "INSERT 0 0":
        raise FeedValidationError("Feed with this URL already exists")

    feed_id = await conn.fetchval(
        "SELECT id FROM feeds WHERE user_id = $1 AND url = $2",
        user_id,
        url,
    )

    # Set next_check_at for future updates by the batch scheduler
    next_check = datetime.now(IST) + timedelta(minutes=polling_interval)
    await conn.execute(
        "UPDATE feeds SET next_check_at = $1 WHERE id = $2", next_check, feed_id
    )

    return {
        "feed_id": feed_id,
        "feed_name": feed_name,
        "url": url,
        "category": category_row["name"],
        "category_id": category_row["id"],
    }


async def default_initial_fetch(
    feed_id: int, rss_url: str, category: str, source_name: str, user_id: int, category_id: int
):
    """Initial synchronous import used when no fetch_fn is injected.

    Imported lazily because parse_and_store_rss_feed_initial lives in
    main.py, which imports this module.
    """
    from backend.main import parse_and_store_rss_feed_initial

    return await parse_and_store_rss_feed_initial(
        feed_id, rss_url, category, source_name, user_id, category_id
    )


async def run_initial_feed_fetch(
    feed_info: dict, user_id: int, *, fetch_fn=None
) -> dict:
    """Run the synchronous initial import for a freshly created feed.

    Returns {"articles_added": n, "fetch_blocked": bool}. A source that
    blocks the initial import with HTTP 403 keeps the feed (the scheduler
    retries later) and reports fetch_blocked instead of raising. Any other
    failure propagates to the caller.
    """
    if fetch_fn is None:
        fetch_fn = default_initial_fetch

    try:
        articles_added = await fetch_fn(
            feed_info["feed_id"],
            feed_info["url"],
            feed_info["category"],
            feed_info["feed_name"],
            user_id,
            feed_info["category_id"],
        )
        return {"articles_added": articles_added, "fetch_blocked": False}
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 403:
            raise
        # Keep the feed after a source blocks only the initial import. The
        # scheduler can retry it later, and the client can show an accurate
        # non-fatal status instead of reporting the add operation as failed.
        return {"articles_added": 0, "fetch_blocked": True}


async def update_feed_for_user(
    conn,
    user_id: int,
    feed_id: int,
    *,
    name: str,
    url: str,
    category_name: str,
    priority: int | None = None,
    retention_days: int | None = None,
    polling_interval: int = 60,
    fetch_full_content: bool = False,
) -> str:
    """Full feed update (mirrors /api/feed/{id} PUT). Returns the execute()
    result string; "UPDATE 0" means the feed does not belong to the user.
    Resets next_check_at so the batch scheduler refreshes it immediately.
    """
    category_row = await get_or_create_user_category(conn, user_id, category_name)

    next_check = datetime.now(IST)
    return await conn.execute(
        "UPDATE feeds SET name = $1, url = $2, category = $3, category_id = $4, priority = $5, retention_days = $6, polling_interval = $7, fetch_full_content = $8, next_check_at = $9 WHERE id = $10 AND user_id = $11",
        name,
        url,
        category_row["name"],
        category_row["id"],
        priority,
        retention_days,
        polling_interval,
        fetch_full_content,
        next_check,
        feed_id,
        user_id,
    )


async def update_feed_fields_for_user(
    conn,
    user_id: int,
    feed_id: int,
    fields: dict,
) -> bool:
    """Partial feed update for the external API.

    `fields` may contain name, category_id, polling_interval,
    fetch_full_content and is_active. Only provided keys are written. Returns
    False when the feed does not exist or belongs to another user; raises
    FeedValidationError when a provided category_id is not one of the user's.
    """
    # DB column for each accepted field ("isActive" is case-sensitive in SQL).
    column_map = {
        "name": "name",
        "category_id": "category_id",
        "polling_interval": "polling_interval",
        "fetch_full_content": "fetch_full_content",
        "is_active": '"isActive"',
    }
    updates = {column_map[key]: value for key, value in fields.items() if key in column_map}
    if not updates:
        existing = await get_user_feed_by_id(conn, user_id, feed_id)
        return existing is not None

    category_id = updates.get("category_id")
    category = None
    if category_id is not None:
        category = await get_user_category_by_id(conn, user_id, category_id)
        if not category:
            raise FeedValidationError("Category not found")
        # Keep the denormalized feeds.category text in step with category_id.
        updates["category"] = category["name"]

    set_parts = []
    params: list = []
    for column, value in updates.items():
        params.append(value)
        set_parts.append(f'{column} = ${len(params)}')

    params.extend([feed_id, user_id])
    sql = f'UPDATE feeds SET {", ".join(set_parts)} WHERE id = ${len(params) - 1} AND user_id = ${len(params)}'
    if category is None:
        result = await conn.execute(sql, *params)
        return result != "UPDATE 0"

    async with conn.transaction():
        result = await conn.execute(sql, *params)
        if result == "UPDATE 0":
            return False
        await _sync_article_category(conn, user_id, [feed_id], category)
    return True


async def _sync_article_category(conn, user_id: int, feed_ids: list[int], category) -> None:
    """Re-stamp denormalized article category fields for moved feeds."""
    await conn.execute(
        "UPDATE articles SET category_id = $1, category = $2 WHERE user_id = $3 AND feed_id = ANY($4::int[])",
        category["id"],
        category["name"],
        user_id,
        list(feed_ids),
    )


async def move_feeds_to_category(conn, user_id: int, feed_ids: list[int], category) -> int:
    """Move the user's feeds to `category` (a row with id/name), updating
    feeds.category_id, feeds.category and their articles atomically. Returns
    the number of feeds moved; ids not owned by the user are ignored."""
    if not feed_ids:
        return 0
    async with conn.transaction():
        result = await conn.execute(
            "UPDATE feeds SET category_id = $1, category = $2 WHERE user_id = $3 AND id = ANY($4::int[])",
            category["id"],
            category["name"],
            user_id,
            list(feed_ids),
        )
        await _sync_article_category(conn, user_id, feed_ids, category)
    return int(result.rsplit(" ", 1)[-1])


async def set_feeds_active(conn, user_id: int, feed_ids: list[int], is_active: bool) -> int:
    """Pause/resume the user's feeds. Returns the number of rows changed."""
    if not feed_ids:
        return 0
    result = await conn.execute(
        'UPDATE feeds SET "isActive" = $1 WHERE user_id = $2 AND id = ANY($3::int[])',
        is_active,
        user_id,
        list(feed_ids),
    )
    return int(result.rsplit(" ", 1)[-1])


async def rename_category_for_user(conn, user_id: int, category_id: int, new_name: str) -> dict:
    """Rename an account category and every denormalized copy of its name
    (feeds, articles, report schedules). Case-insensitive uniqueness is
    enforced. Returns {"id", "old_name", "name", "changed"}."""
    new_name = clean_category_name(new_name)
    row = await get_user_category_by_id(conn, user_id, category_id)
    if not row:
        raise ResourceNotFoundError("Category not found")
    clash = await conn.fetchval(
        "SELECT id FROM categories WHERE user_id = $1 AND LOWER(name) = LOWER($2) AND id != $3",
        user_id,
        new_name,
        category_id,
    )
    if clash:
        raise FeedValidationError("A category with this name already exists")
    if row["name"] == new_name:
        return {"id": category_id, "old_name": row["name"], "name": new_name, "changed": False}

    async with conn.transaction():
        await conn.execute(
            "UPDATE categories SET name = $1 WHERE id = $2 AND user_id = $3",
            new_name, category_id, user_id,
        )
        for table in ("feeds", "articles", "report_schedules"):
            await conn.execute(
                f"UPDATE {table} SET category = $1 WHERE user_id = $2 AND category_id = $3",
                new_name, user_id, category_id,
            )
    return {"id": category_id, "old_name": row["name"], "name": new_name, "changed": True}


async def remove_empty_category_for_user(conn, user_id: int, category_id: int) -> dict:
    """Lock the parent before checking references so concurrent inserts
    cannot race the check and be lost to ON DELETE CASCADE."""
    async with conn.transaction():
        row = await conn.fetchrow(
            "SELECT id, name, is_default FROM categories WHERE id = $1 AND user_id = $2 FOR UPDATE",
            category_id, user_id,
        )
        return await _remove_locked_category(conn, user_id, category_id, row)


async def _remove_locked_category(conn, user_id: int, category_id: int, row) -> dict:
    if not row:
        raise ResourceNotFoundError("Category not found")
    if row["is_default"]:
        raise ResourceConflictError("The default category cannot be removed")
    feeds = await conn.fetchval(
        "SELECT COUNT(*) FROM feeds WHERE user_id = $1 AND category_id = $2", user_id, category_id
    )
    if feeds:
        raise ResourceConflictError(
            f"Category still has {feeds} feed(s); move them to another category first"
        )
    articles = await conn.fetchval(
        "SELECT COUNT(*) FROM articles WHERE user_id = $1 AND category_id = $2", user_id, category_id
    )
    schedules = await conn.fetchval(
        "SELECT COUNT(*) FROM report_schedules WHERE user_id = $1 AND category_id = $2", user_id, category_id
    )
    if articles or schedules:
        raise ResourceConflictError(
            "Category still has articles or report schedules attached; it is not empty"
        )
    # AI matches have no user_id. Ownership was checked on the locked parent.
    if await conn.fetchval(
        """SELECT EXISTS (SELECT 1 FROM article_filters WHERE category_id = $1)
               OR EXISTS (SELECT 1 FROM article_ai_matches WHERE category_id = $1)""",
        category_id,
    ):
        raise ResourceConflictError("Category still has filters or AI matches attached")
    await conn.execute(
        "DELETE FROM categories WHERE id = $1 AND user_id = $2", category_id, user_id
    )
    return {"id": category_id, "name": row["name"]}


async def delete_feed_for_user(conn, user_id: int, feed_id: int) -> bool:
    """Delete a feed and its articles. Returns False when the feed does not
    exist or belongs to another user."""
    feed = await get_user_feed_by_id(conn, user_id, feed_id)
    if not feed:
        return False

    # Delete articles first (explicit, though CASCADE should handle this)
    await conn.execute(
        "DELETE FROM articles WHERE feed_id = $1 AND user_id = $2",
        feed_id,
        user_id,
    )

    await conn.execute(
        "DELETE FROM feeds WHERE id = $1 AND user_id = $2", feed_id, user_id
    )
    return True


async def mark_feed_articles_read_for_user(conn, user_id: int, feed_id: int) -> int:
    """Mark all unread articles from the last 7 days of one feed as read for
    the user. Returns how many articles were marked."""
    threshold = datetime.now(IST) - timedelta(days=7)

    articles = await conn.fetch(
        """
        SELECT a.id, a.link
        FROM articles a
        LEFT JOIN user_article_state uas
            ON a.id = uas.article_id AND uas.user_id = $3
        WHERE a.feed_id = $1
        AND a.user_id = $3
        AND a.published_datetime > $2
        AND (uas.is_read IS NULL OR uas.is_read = false)
        """,
        feed_id,
        threshold,
        user_id,
    )

    count = 0
    for article in articles:
        await upsert_user_article_state(
            conn,
            user_id=user_id,
            article_id=article["id"],
            article_link=article["link"],
            is_read=True,
        )
        count += 1
    return count
