"""
Same-story detection: link canonicalization + story group assignment.

Syndicated copies of one news story share most of their words. When a new
article arrives, we compare its title/description (trigram similarity)
against articles from the last 48 hours and join them into a story group
(shared UUID). The feed then renders one card per group, and keyword
notifications fire once per story instead of once per source copy.

Pure helpers are unit-testable; DB access goes through asyncpg.
"""

from __future__ import annotations

import logging
import uuid
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from typing import Optional

logger = logging.getLogger(__name__)

STORY_WINDOW_HOURS = 48
TITLE_SIMILARITY_THRESHOLD = 0.45
DESCRIPTION_WORD_SIMILARITY_THRESHOLD = 0.7

# Tracking params that make the same article look like a different link.
_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "dclid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "si",
    "spm",
    "mkt_tok",
    "ref",
    "ref_src",
    "ref_url",
    "cmpid",
    "ncid",
    "xid",
}


def canonicalize_url(url: str) -> str:
    """
    Normalize an article link so the same story is stored once:
    lowercase scheme/host, drop fragments and tracking params, sort the
    rest. Returns the input unchanged when parsing fails.
    """
    if not url:
        return url
    try:
        parsed = urlparse(url.strip())
        if not parsed.scheme or not parsed.netloc:
            return url
        query = sorted(
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if key.lower() not in _TRACKING_PARAMS
            and not key.lower().startswith(_TRACKING_PARAM_PREFIXES)
        )
        return urlunparse(
            (
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                parsed.path or "/",
                parsed.params,
                urlencode(query),
                "",  # drop fragment
            )
        )
    except Exception:
        return url


async def assign_story_group(
    conn, user_id: int, article_id: int, title: Optional[str], description: Optional[str]
) -> Optional[str]:
    """
    Join the article into an existing 48h story group (trigram match on
    title or description), or start a new group seeded by this article.
    Returns the group id, or None when no group applies (e.g. empty title).
    Failures are logged and swallowed — grouping must never break ingestion.
    """
    if not title or not title.strip():
        return None
    try:
        candidate = await conn.fetchrow(
            """
            SELECT a.id, a.story_group_id,
                   GREATEST(
                       similarity(a.title, $3),
                       COALESCE(word_similarity($4, a.description), 0)
                   ) AS score
            FROM articles a
            WHERE a.user_id = $1
              AND a.id <> $2
              AND a.published_datetime > NOW() - ($5 || ' hours')::interval
              AND (
                    similarity(a.title, $3) > $6
                 OR ($4 IS NOT NULL AND $4 <> '' AND word_similarity($4, a.description) > $7)
                  )
            ORDER BY score DESC
            LIMIT 1
            """,
            user_id,
            article_id,
            title,
            description or "",
            str(STORY_WINDOW_HOURS),
            TITLE_SIMILARITY_THRESHOLD,
            DESCRIPTION_WORD_SIMILARITY_THRESHOLD,
        )

        if candidate is None:
            return None

        if candidate["story_group_id"]:
            group_id = candidate["story_group_id"]
        else:
            # first member of a new story seeds the group
            group_id = uuid.uuid4()
            await conn.execute(
                "UPDATE articles SET story_group_id = $1 WHERE id = $2",
                group_id,
                candidate["id"],
            )

        await conn.execute(
            "UPDATE articles SET story_group_id = $1 WHERE id = $2",
            group_id,
            article_id,
        )
        return str(group_id)
    except Exception as e:
        logger.warning(f"Story grouping failed for article {article_id}: {e}")
        return None
