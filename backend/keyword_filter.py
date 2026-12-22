"""
Keyword and Topic-Based Filtering Module for RSS Newsapp

This module provides intelligent content filtering using keywords and AI-powered topics.
Articles matching filters can be automatically starred and trigger notifications.
"""

import logging
import asyncio
from typing import List, Dict, Any, Callable, Optional
import asyncpg

from backend.ai_filter import filter_article
from backend import database, notifications
from backend.filter_rules import compile_rule, evaluate_keep_cull
from backend.notification_templates import compose_filter_match

logger = logging.getLogger(__name__)


async def check_keyword_match(text: str, keyword: str) -> bool:
    """
    Check if keyword matches in text (case-insensitive).

    Args:
        text: Combined text (title + description)
        keyword: Keyword to search for

    Returns:
        True if keyword found, False otherwise
    """
    if not text or not keyword:
        return False

    return keyword.lower() in text.lower()


async def check_topic_match(title: str, description: str, topic: str) -> bool:
    """
    Use AI to determine if an article is relevant to a topic.

    Args:
        title: Article title
        description: Article description
        topic: Topic description (e.g., "impact of quantum computing on cybersecurity")

    Returns:
        True if article is relevant to topic, False otherwise
    """
    try:
        # Reuse the filter_article function from ai_filter.py
        # with topic as the prompt
        prompt = f"Articles about: {topic}"
        return await filter_article(title, description, prompt)
    except Exception as e:
        logger.error(f"Error checking topic match: {e}")
        return False


async def get_active_filters(
    conn: asyncpg.Connection,
    user_id: int,
    category_id: Optional[int] = None,
    feed_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Get all active filters, optionally filtered by category and/or feed.
    Filters with NULL category/feed apply everywhere; otherwise they apply
    only to their scoped category/feed.
    """
    try:
        if category_id:
            # Get category-specific filters and global filters
            query = """
                SELECT f.id, f.name, f.category_id, f.feed_id, f.filter_type, f.filter_value,
                       f.mode, f.auto_star, f.auto_notify, f.enabled
                FROM article_filters f
                WHERE f.user_id = $1
                AND f.enabled = true
                AND (f.category_id = $2 OR f.category_id IS NULL)
            """
            params: list = [user_id, category_id]
            if feed_id is not None:
                query += " AND (f.feed_id IS NULL OR f.feed_id = $3)"
                params.append(feed_id)
            filters = await conn.fetch(query, *params)
        else:
            # Get all active filters
            query = """
                SELECT id, name, category_id, feed_id, filter_type, filter_value,
                       mode, auto_star, auto_notify, enabled
                FROM article_filters
                WHERE user_id = $1 AND enabled = true
            """
            params = [user_id]
            if feed_id is not None:
                query += " AND (feed_id IS NULL OR feed_id = $2)"
                params.append(feed_id)
            filters = await conn.fetch(query, *params)

        return [dict(f) for f in filters]
    except Exception as e:
        logger.error(f"Error getting active filters: {e}")
        return []


async def check_article_against_filters(
    article_id: int,
    user_id: int,
    title: str,
    description: str,
    category_id: Optional[int],
    conn: asyncpg.Connection,
) -> List[Dict[str, Any]]:
    """
    Check an article against all active filters and return matching filters.

    Args:
        article_id: Article ID
        title: Article title
        description: Article description
        category_name: Article category
        conn: Database connection

    Returns:
        List of matching filter dictionaries
    """
    try:
        # Get active filters for this category
        filters = await get_active_filters(conn, user_id, category_id)

        if not filters:
            logger.debug(f"No active filters found for category_id: {category_id}")
            return []

        matching_filters = []
        combined_text = f"{title} {description}"

        for filter_dict in filters:
            matched = False

            if filter_dict["filter_type"] == "keyword":
                # Simple keyword matching
                matched = await check_keyword_match(
                    combined_text, filter_dict["filter_value"]
                )
                logger.debug(
                    f"Keyword filter '{filter_dict['name']}' matched: {matched}"
                )

            elif filter_dict["filter_type"] == "topic":
                # AI-powered topic matching
                matched = await check_topic_match(
                    title, description, filter_dict["filter_value"]
                )
                logger.debug(f"Topic filter '{filter_dict['name']}' matched: {matched}")

            if matched:
                matching_filters.append(filter_dict)

                # Record the match in database
                try:
                    await conn.execute(
                        """
                        INSERT INTO article_filter_matches (article_id, filter_id, user_id)
                        VALUES ($1, $2, $3)
                        ON CONFLICT (article_id, filter_id) DO NOTHING
                    """,
                        article_id,
                        filter_dict["id"],
                        user_id,
                    )
                except Exception as e:
                    logger.warning(f"Error recording filter match: {e}")

        return matching_filters

    except Exception as e:
        logger.error(f"Error checking article against filters: {e}")
        return []


async def process_article_filters(
    article_id: int,
    user_id: int,
    title: str,
    link: str,
    description: str,
    content: Optional[str],
    category_name: str,
    category_id: Optional[int],
    source: str,
    conn: asyncpg.Connection,
    feed_id: Optional[int] = None,
) -> None:
    """
    Process an article through all filters and take appropriate actions.

    This function:
    1. Checks keep-only filters (culling articles that match none of them)
    2. Checks article against all active rule/mute filters
    3. Auto-stars if any filter matches with auto_star=true
    4. Sends full content notification if any filter matches with auto_notify=true

    Filters scoped to a feed/category only apply to articles of that
    feed/category; NULL scope applies everywhere.

    Args:
        article_id: Article ID
        title: Article title
        link: Article link
        description: Article description
        content: Full article content (HTML)
        category_name: Article category
        source: Article source
        conn: Database connection
        feed_id: Article's feed (for feed-scoped filters)
    """
    try:
        pg_search = await database.pg_search_available()

        # ---- 1. Rule + mute/keep filters (pg_search matching, regex in Python) ----
        if pg_search:
            rule_rows = await conn.fetch(
                """
                SELECT f.id, f.name, f.filter_type, f.filter_value,
                       f.mode, f.auto_star, f.auto_notify
                FROM article_filters f, articles a
                WHERE a.id = $2
                  AND f.user_id = $1
                  AND f.enabled
                  AND f.filter_type IN ('keyword', 'mute')
                  AND (f.category_id IS NULL OR f.category_id = $3)
                  AND (f.feed_id IS NULL OR f.feed_id = a.feed_id)
                  AND (f.query_dsl IS NULL OR a.id @@@ f.query_dsl::varchar)
                """,
                user_id,
                article_id,
                category_id,
            )
        else:
            rule_rows = await conn.fetch(
                """
                SELECT id, name, filter_type, filter_value, mode, auto_star, auto_notify
                FROM article_filters
                WHERE user_id = $1 AND enabled AND filter_type IN ('keyword', 'mute')
                  AND (category_id IS NULL OR category_id = $2)
                  AND (feed_id IS NULL OR feed_id = $3)
                """,
                user_id,
                category_id,
                feed_id,
            )

        combined_text = f"{title} {description}"
        mute_hits: List[Dict[str, Any]] = []
        keyword_hits: List[Dict[str, Any]] = []
        keep_hits: List[Dict[str, Any]] = []
        for row in rule_rows:
            filter_dict = dict(row)
            if pg_search:
                # regex clauses (re:(...)) ride along in Python
                regex_fn = _regex_fn_for(filter_dict["filter_value"])
                if regex_fn and not regex_fn(title, description):
                    continue
            else:
                # legacy substring fallback
                if filter_dict["filter_value"].lower() not in combined_text.lower():
                    continue
            if filter_dict["filter_type"] == "mute":
                if filter_dict.get("mode") == "keep":
                    keep_hits.append(filter_dict)
                else:
                    mute_hits.append(filter_dict)
            else:
                keyword_hits.append(filter_dict)

        # ---- 2. Keep-only cull: if keep filters are in scope and none matched,
        #         the article is noise by definition — silently mark read. ----
        keep_inventory = await conn.fetchval(
            """
            SELECT count(*) FROM article_filters
            WHERE user_id = $1 AND enabled AND filter_type = 'mute' AND mode = 'keep'
              AND (category_id IS NULL OR category_id = $2)
              AND (feed_id IS NULL OR feed_id = $3)
            """,
            user_id,
            category_id,
            feed_id,
        )
        decision = evaluate_keep_cull(int(keep_inventory or 0), bool(keep_hits))
        if decision == "cull":
            try:
                await conn.execute(
                    """
                    INSERT INTO user_article_state (user_id, article_id, article_link, is_read)
                    VALUES ($1, $2, $3, true)
                    ON CONFLICT (user_id, article_link)
                    DO UPDATE SET article_id = EXCLUDED.article_id, is_read = true
                    """,
                    user_id,
                    article_id,
                    link,
                )
                logger.info(
                    f"Culled article {article_id}: keep-only filters active and none matched"
                )
            except Exception as e:
                logger.error(f"Error culling article {article_id}: {e}")
            return
        if decision == "keep":
            for filter_dict in keep_hits:
                await _record_filter_match(conn, article_id, filter_dict["id"], user_id)
            logger.info(
                f"Article {article_id} kept by keep-only filter(s) "
                f"{[f['name'] for f in keep_hits]}"
            )

        # ---- 3. Mute wins: mark read, record, and stop everything else ----
        if mute_hits:
            for filter_dict in mute_hits:
                await _record_filter_match(conn, article_id, filter_dict["id"], user_id)
            try:
                await conn.execute(
                    """
                    INSERT INTO user_article_state (user_id, article_id, article_link, is_read)
                    VALUES ($1, $2, $3, true)
                    ON CONFLICT (user_id, article_link)
                    DO UPDATE SET article_id = EXCLUDED.article_id, is_read = true
                    """,
                    user_id,
                    article_id,
                    link,
                )
                logger.info(
                    f"Muted article {article_id} via filters "
                    f"{[f['name'] for f in mute_hits]} — marked read, no alert"
                )
            except Exception as e:
                logger.error(f"Error muting article {article_id}: {e}")
            return

        if not keyword_hits:
            logger.debug(f"Article {article_id} did not match any rule filters")
        else:
            logger.info(f"Article {article_id} matched {len(keyword_hits)} rule filter(s)")
            for filter_dict in keyword_hits:
                await _record_filter_match(conn, article_id, filter_dict["id"], user_id)

            auto_star_filter = next((f for f in keyword_hits if f["auto_star"]), None)
            if auto_star_filter:
                try:
                    await conn.execute(
                        """
                        INSERT INTO user_article_state (user_id, article_id, article_link, is_read, is_saved, saved_at)
                        VALUES ($1, $2, $3, false, true, CURRENT_TIMESTAMP)
                        ON CONFLICT (user_id, article_link)
                        DO UPDATE SET article_id = EXCLUDED.article_id, is_saved = true, saved_at = CURRENT_TIMESTAMP
                        """,
                        user_id,
                        article_id,
                        link,
                    )
                    logger.info(
                        f"Auto-starred article {article_id} by filter '{auto_star_filter['name']}'"
                    )
                except Exception as e:
                    logger.error(f"Error auto-starring article {article_id}: {e}")

            notify_filters = [f for f in keyword_hits if f["auto_notify"]]
            if notify_filters and not await _story_already_notified(
                conn, user_id, article_id
            ):
                await send_filter_notification(
                    article_id,
                    title,
                    link,
                    description,
                    content,
                    category_name,
                    source,
                    notify_filters,
                    user_id,
                    category_id,
                )
            elif notify_filters:
                logger.info(
                    f"Suppressed repeat notification for article {article_id} — "
                    "its story group was already notified"
                )

        # ---- 4. Topic (AI) filters — unchanged, skipped when muted ----
        topic_filters = [
            f
            for f in await get_active_filters(conn, user_id, category_id, feed_id)
            if f["filter_type"] == "topic"
        ]
        for filter_dict in topic_filters:
            matched = await check_topic_match(title, description, filter_dict["filter_value"])
            if not matched:
                continue
            await _record_filter_match(conn, article_id, filter_dict["id"], user_id)
            logger.info(f"Article {article_id} matched topic filter '{filter_dict['name']}'")
            if filter_dict.get("auto_star"):
                try:
                    await conn.execute(
                        """
                        INSERT INTO user_article_state (user_id, article_id, article_link, is_read, is_saved, saved_at)
                        VALUES ($1, $2, $3, false, true, CURRENT_TIMESTAMP)
                        ON CONFLICT (user_id, article_link)
                        DO UPDATE SET article_id = EXCLUDED.article_id, is_saved = true, saved_at = CURRENT_TIMESTAMP
                        """,
                        user_id,
                        article_id,
                        link,
                    )
                except Exception as e:
                    logger.error(f"Error auto-starring article {article_id}: {e}")
            if filter_dict.get("auto_notify"):
                await send_filter_notification(
                    article_id,
                    title,
                    link,
                    description,
                    content,
                    category_name,
                    source,
                    [filter_dict],
                    user_id,
                    category_id,
                )

    except Exception as e:
        logger.error(f"Error processing article filters for article {article_id}: {e}")


_regex_cache: Dict[str, Optional[Callable[[str, str], bool]]] = {}


def _regex_fn_for(filter_value: str):
    """Compile (cached) the regex clause of a rule, or None when it has none."""
    if filter_value in _regex_cache:
        return _regex_cache[filter_value]
    try:
        compiled = compile_rule(filter_value)
        result = compiled.regex_fn
    except Exception:
        result = None
    _regex_cache[filter_value] = result
    return result


async def _record_filter_match(
    conn: asyncpg.Connection, article_id: int, filter_id: int, user_id: int
) -> None:
    try:
        await conn.execute(
            """
            INSERT INTO article_filter_matches (article_id, filter_id, user_id)
            VALUES ($1, $2, $3)
            ON CONFLICT (article_id, filter_id) DO NOTHING
            """,
            article_id,
            filter_id,
            user_id,
        )
    except Exception as e:
        logger.warning(f"Error recording filter match: {e}")


async def _story_already_notified(
    conn: asyncpg.Connection, user_id: int, article_id: int, window_hours: int = 48
) -> bool:
    """True when another article in the same story group was already notified."""
    try:
        already = await conn.fetchval(
            """
            SELECT 1
            FROM user_notifications n
            JOIN articles a ON a.id = n.article_id
            WHERE a.user_id = $1
              AND a.story_group_id = (SELECT story_group_id FROM articles WHERE id = $2)
              AND a.id <> $2
              AND n.kind = 'filter_match'
              AND n.sent_at > NOW() - ($3 || ' hours')::interval
            LIMIT 1
            """,
            user_id,
            article_id,
            str(window_hours),
        )
        return bool(already)
    except Exception as e:
        logger.warning(f"Story notification check failed for article {article_id}: {e}")
        return False


async def send_filter_notification(
    article_id: int,
    title: str,
    link: str,
    description: str,
    content: Optional[str],
    category: str,
    source: str,
    matching_filters: List[Dict[str, Any]],
    user_id: int,
    category_id: Optional[int],
) -> None:
    """
    Send an internal/browser/Telegram priority notification when filters match.

    Args:
        title: Article title
        link: Article link
        description: Article description
        content: Full article content (HTML)
        category: Article category
        source: Article source
        matching_filters: List of matching filters
    """
    try:
        filter_names = ", ".join([f["name"] for f in matching_filters])
        import re

        if content:
            clean_content = re.sub("<[^<]+?>", "", content)
            clean_content = clean_content.strip()[:1000]
        else:
            clean_content = description

        composed = compose_filter_match(
            title, filter_names, clean_content, source, link
        )
        await notifications.deliver_notification(
            user_id,
            category_id,
            composed["title"],
            composed["body"],
            link,
            article_id=article_id,
            kind="filter_match",
            push_tag=f"filter-{article_id}",
            button_text=composed["telegram"]["button_text"],
        )
        logger.info(f"Sent filter notification for article: {title[:50]}...")

    except Exception as e:
        logger.error(f"Error sending filter notification: {e}")


async def get_filter_statistics(
    conn: asyncpg.Connection,
    user_id: int,
    category_id: Optional[int] = None,
    days: int = 30,
) -> Dict[str, Any]:
    """
    Get statistics about filter matches.

    Args:
        conn: Database connection
        category_id: Optional category ID to filter by
        days: Number of days to look back

    Returns:
        Dictionary with filter statistics
    """
    try:
        from datetime import datetime, timedelta
        import pytz

        IST = pytz.timezone("Asia/Kolkata")
        threshold = datetime.now(IST) - timedelta(days=days)

        if category_id:
            query = """
                SELECT 
                    f.id,
                    f.name,
                    f.filter_type,
                    f.filter_value,
                    COUNT(DISTINCT afm.article_id) as match_count,
                    COUNT(DISTINCT CASE WHEN COALESCE(uas.is_saved, false) = true THEN afm.article_id END) as starred_count
                FROM article_filters f
                LEFT JOIN article_filter_matches afm ON f.id = afm.filter_id
                LEFT JOIN articles a ON afm.article_id = a.id
                LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1
                WHERE f.user_id = $1 AND f.category_id = $2 AND (afm.matched_at >= $3 OR afm.matched_at IS NULL)
                GROUP BY f.id, f.name, f.filter_type, f.filter_value
                ORDER BY match_count DESC
            """
            stats = await conn.fetch(query, user_id, category_id, threshold)
        else:
            query = """
                SELECT 
                    f.id,
                    f.name,
                    f.filter_type,
                    f.filter_value,
                    c.name as category_name,
                    COUNT(DISTINCT afm.article_id) as match_count,
                    COUNT(DISTINCT CASE WHEN COALESCE(uas.is_saved, false) = true THEN afm.article_id END) as starred_count
                FROM article_filters f
                LEFT JOIN categories c ON f.category_id = c.id
                LEFT JOIN article_filter_matches afm ON f.id = afm.filter_id
                LEFT JOIN articles a ON afm.article_id = a.id
                LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1
                WHERE f.user_id = $1 AND (afm.matched_at >= $2 OR afm.matched_at IS NULL)
                GROUP BY f.id, f.name, f.filter_type, f.filter_value, c.name
                ORDER BY match_count DESC
            """
            stats = await conn.fetch(query, user_id, threshold)

        return {
            "filters": [dict(s) for s in stats],
            "total_filters": len(stats),
            "days": days,
        }

    except Exception as e:
        logger.error(f"Error getting filter statistics: {e}")
        return {"filters": [], "total_filters": 0, "days": days}
