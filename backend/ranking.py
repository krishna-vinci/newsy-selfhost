"""
"For You" article ranking.

Scores a user's recent unread articles so the app can surface a personal
feed ahead of the plain chronological listing. Five signals combine into
one score (see WEIGHTS):

  recency       exponential decay with a 12-hour half-life
  affinity      how hot the candidate's feed is vs the user's hottest feed
                (saves, opens, reads over the last 30 days, max-normalized)
  keywords      overlap between the candidate text and terms mined from the
                titles of the user's saved articles (last 60 days)
  trending      whether the title carries this user's trending terms
                (top-3 terms score 1.0, top-10 score 0.5)
  filter_match  whether an enabled keyword rule filter matches the article
                (pg_search @@@ set query per filter, like the notification
                pipeline in keyword_filter.py)
plus a small logarithmic bonus for stories covered by several sources
(story_group_id groups, see story_dedup).

Pure helpers are unit-testable. DB access goes through asyncpg and never
raises — a failing signal scores 0 for that component.
"""

from __future__ import annotations

import logging
import math
from collections import Counter
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from backend.filter_rules import compile_rule
from backend.trending import get_trending, tokenize

if TYPE_CHECKING:  # pragma: no cover - asyncpg only exists in the app image
    import asyncpg

logger = logging.getLogger(__name__)

# score = 40*recency + 25*affinity + 20*keywords + 10*trending
#       + 5*filter_match + 0.05*log2(group_size)
WEIGHTS = {
    "recency": 40.0,
    "affinity": 25.0,
    "keywords": 20.0,
    "trending": 10.0,
    "filter_match": 5.0,
    "group_bonus": 0.05,
}

RECENCY_HALF_LIFE_HOURS = 12.0
FRESH_HOURS = 6.0                     # "Fresh" reason threshold

CANDIDATE_WINDOW_DAYS = 3             # candidates: unread articles, last 3 days
CANDIDATE_LIMIT = 300
RESULT_LIMIT = 50

AFFINITY_WINDOW_DAYS = 30
AFFINITY_SAVE_WEIGHT = 2.0            # saves*2 + opens*1.5 + reads*0.1 per feed
AFFINITY_OPEN_WEIGHT = 1.5
AFFINITY_READ_WEIGHT = 0.1
AFFINITY_REASON_THRESHOLD = 0.3       # normalized affinity that earns a reason

INTEREST_WINDOW_DAYS = 60             # saved-article titles mined for terms
INTEREST_TERM_LIMIT = 40
KEYWORD_FULL_SCORE_HITS = 5           # 5 distinct term hits = full keyword score
KEYWORD_REASON_THRESHOLD = 0.2

TRENDING_LIMIT = 10                   # top-3 vs top-10 tiers


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def recency_score(published_dt: Optional[datetime], now: datetime) -> float:
    """
    Exponential freshness decay: 2 ** (-age_hours / 12), clamped to 0..1.
    An article published right now scores 1.0, 12 hours ago 0.5.
    Naive datetimes are treated as UTC; a missing timestamp scores 0.
    """
    if published_dt is None or now is None:
        return 0.0
    if published_dt.tzinfo is None:
        published_dt = published_dt.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    age_hours = max((now - published_dt).total_seconds() / 3600.0, 0.0)
    return max(0.0, min(1.0, 2.0 ** (-age_hours / RECENCY_HALF_LIFE_HOURS)))


def normalize_affinity(feed_weights: dict, weight: float) -> float:
    """
    Max-normalize a per-feed engagement weight into 0..1 so the hottest
    feed is 1.0 regardless of how much the user interacts overall.
    An empty (or all-zero) map means no signal: 0.0.
    """
    if not feed_weights:
        return 0.0
    peak = max(feed_weights.values())
    if peak <= 0:
        return 0.0
    return max(0.0, min(1.0, (weight or 0.0) / peak))


def extract_interest_terms(titles: list[str], limit: int = INTEREST_TERM_LIMIT) -> list[str]:
    """
    Mine interest terms from saved-article titles: tokenize (words of 4+
    letters minus stopwords, via trending.tokenize), count in how many
    titles each term appears, return the most frequent up to `limit`
    (ties broken alphabetically for determinism).
    """
    counter: Counter = Counter()
    for title in titles or []:
        for term in set(tokenize(title or "")):
            counter[term] += 1
    ordered = sorted(counter.items(), key=lambda item: (-item[1], item[0]))
    return [term for term, _count in ordered[:limit]]


def keyword_overlap_score(article_text: str, interest_terms: list[str]) -> float:
    """
    Share of the interest vocabulary the candidate hits, where
    KEYWORD_FULL_SCORE_HITS distinct terms already mean a full score:
    matched / min(5, len(interest_terms)), capped at 1.0.
    """
    if not article_text or not interest_terms:
        return 0.0
    matched = set(tokenize(article_text)).intersection(interest_terms)
    denominator = min(KEYWORD_FULL_SCORE_HITS, len(interest_terms))
    if denominator <= 0:
        return 0.0
    return min(1.0, len(matched) / denominator)


def trending_score(title: str, top3: list[str], top10: list[str]) -> float:
    """
    1.0 when any top-3 trending term appears in the title tokens,
    0.5 for a top-10-only term, 0.0 otherwise.
    """
    tokens = set(tokenize(title or ""))
    if not tokens:
        return 0.0
    if any(term in tokens for term in top3 or []):
        return 1.0
    if any(term in tokens for term in top10 or []):
        return 0.5
    return 0.0


def score_article(
    published_dt: Optional[datetime],
    now: datetime,
    *,
    affinity: float = 0.0,
    keywords: float = 0.0,
    trending: float = 0.0,
    filter_match: float = 0.0,
    filter_name: Optional[str] = None,
    group_size: int = 1,
) -> tuple[float, list[str]]:
    """
    Assemble the final score and human reasons for one candidate.

    Reasons (at most one per nonzero component, fixed priority order):
    "From feeds you read", "Matches your interests", "Trending",
    "Matches filter '<name>'", "Covered by N sources", "Fresh".
    """
    recency = recency_score(published_dt, now)
    age_hours = _age_hours(published_dt, now)
    group_size = max(int(group_size or 1), 1)
    group_bonus = (
        WEIGHTS["group_bonus"] * math.log2(group_size) if group_size > 1 else 0.0
    )

    score = (
        WEIGHTS["recency"] * recency
        + WEIGHTS["affinity"] * max(affinity, 0.0)
        + WEIGHTS["keywords"] * max(keywords, 0.0)
        + WEIGHTS["trending"] * max(trending, 0.0)
        + WEIGHTS["filter_match"] * max(filter_match, 0.0)
        + group_bonus
    )

    reasons: list[str] = []
    if affinity >= AFFINITY_REASON_THRESHOLD:
        reasons.append("From feeds you read")
    if keywords >= KEYWORD_REASON_THRESHOLD:
        reasons.append("Matches your interests")
    if trending > 0:
        reasons.append("Trending")
    if filter_match > 0 and filter_name:
        reasons.append(f"Matches filter '{filter_name}'")
    if group_size >= 3:
        reasons.append(f"Covered by {group_size} sources")
    if age_hours <= FRESH_HOURS:
        reasons.append("Fresh")
    return score, reasons


def _age_hours(published_dt: Optional[datetime], now: datetime) -> float:
    """Hours since publication (inf when unknown, never negative)."""
    if published_dt is None or now is None:
        return float("inf")
    if published_dt.tzinfo is None:
        published_dt = published_dt.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return max((now - published_dt).total_seconds() / 3600.0, 0.0)


# ---------------------------------------------------------------------------
# DB access — the compute pipeline. Never raises: every signal query is
# wrapped and degrades to a 0 for that signal.
# ---------------------------------------------------------------------------


async def compute_for_you(
    conn: "asyncpg.Connection",
    user_id: int,
    category: Optional[str] = None,
    feed_url: Optional[str] = None,
) -> list[tuple[int, float, list[str]]]:
    """
    Rank the user's unread articles of the last 3 days.

    Returns up to RESULT_LIMIT (article_id, score, reasons) tuples, score
    descending (ties broken by published_datetime descending). Only the
    primary copy of each story group is kept (smallest article id; NULL
    groups count as their own group).
    """
    now = datetime.now(timezone.utc)

    candidates = await _fetch_candidates(conn, user_id, category, feed_url)
    if not candidates:
        return []

    feed_weights = await _fetch_feed_affinity(conn, user_id)
    interest_terms = await _fetch_interest_terms(conn, user_id)

    trending_rows = await _fetch_trending_terms(conn, user_id, category)
    top3 = [row["term"] for row in trending_rows[:3]]
    top10 = [row["term"] for row in trending_rows[:TRENDING_LIMIT]]

    filters = await _fetch_keyword_filters(conn, user_id)
    group_sizes = await _fetch_group_sizes(conn, user_id)
    filter_hits = await _filter_match_sets(conn, user_id, filters, candidates)

    scored: list[tuple[float, float, int, list[str]]] = []
    for article in candidates:
        affinity = normalize_affinity(
            feed_weights, feed_weights.get(article["feed_id"], 0.0)
        )
        text = f"{article['title'] or ''} {article['description'] or ''}"
        keywords = keyword_overlap_score(text, interest_terms)
        trending = trending_score(article["title"] or "", top3, top10)
        filter_match, filter_name = _match_filters(
            filters, filter_hits, article, pg_ok=filter_hits is not None
        )
        group_size = (
            group_sizes.get(article["story_group_id"], 1)
            if article["story_group_id"]
            else 1
        )
        score, reasons = score_article(
            article["published_datetime"],
            now,
            affinity=affinity,
            keywords=keywords,
            trending=trending,
            filter_match=filter_match,
            filter_name=filter_name,
            group_size=group_size,
        )
        scored.append(
            (score, _sort_ts(article["published_datetime"]), article["id"], reasons)
        )

    primaries = _primary_candidate_ids(candidates)
    scored = [entry for entry in scored if entry[2] in primaries]
    scored.sort(key=lambda entry: (-entry[0], -entry[1]))

    return [
        (article_id, round(score, 4), reasons)
        for score, _ts, article_id, reasons in scored[:RESULT_LIMIT]
    ]


async def _fetch_candidates(
    conn: "asyncpg.Connection",
    user_id: int,
    category: Optional[str],
    feed_url: Optional[str],
) -> list[dict[str, Any]]:
    """
    Unread, active articles of the last 3 days — same SELECT/JOIN shape as
    the /api/feeds listing (active-feed join + unread state), capped.
    """
    try:
        query = [
            """
            SELECT a.id, a.title, a.description, a.category, a.category_id,
                   a.source, a.feed_id, a.published_datetime, a.story_group_id
            FROM articles a
            JOIN feeds f ON a.feed_id = f.id AND f."isActive" = true
            LEFT JOIN user_article_state uas
                   ON uas.article_id = a.id AND uas.user_id = $1
            WHERE a.user_id = $1
              AND a.published_datetime > NOW() - ($2 || ' days')::interval
              AND (uas.is_read IS NULL OR uas.is_read = false)
            """
        ]
        params: list[Any] = [user_id, str(CANDIDATE_WINDOW_DAYS)]
        if category:
            params.append(category)
            query.append(f"AND a.category = ${len(params)}")
        if feed_url:
            params.append(feed_url)
            query.append(f"AND f.url = ${len(params)}")
        query.append("ORDER BY a.published_datetime DESC")
        params.append(CANDIDATE_LIMIT)
        query.append(f"LIMIT ${len(params)}")
        rows = await conn.fetch(" ".join(query), *params)
        return [dict(row) for row in rows]
    except Exception as e:
        logger.warning(f"For You candidate fetch failed: {e}")
        return []


async def _fetch_feed_affinity(conn, user_id: int) -> dict[int, float]:
    """
    Per-feed engagement weight over the last 30 days:
    saves*2 + opens*1.5 + reads*0.1. Each signal is windowed on its own
    timestamp (saved_at / opened_at / read_at).
    """
    try:
        rows = await conn.fetch(
            """
            SELECT a.feed_id AS feed_id,
                   (COUNT(*) FILTER (
                        WHERE uas.is_saved
                          AND uas.saved_at > NOW() - ($2 || ' days')::interval
                    )) * $3
                 + (COUNT(*) FILTER (
                        WHERE uas.opened_at IS NOT NULL
                          AND uas.opened_at > NOW() - ($2 || ' days')::interval
                    )) * $4
                 + (COUNT(*) FILTER (
                        WHERE uas.is_read
                          AND uas.read_at > NOW() - ($2 || ' days')::interval
                    )) * $5
                   AS weight
            FROM user_article_state uas
            JOIN articles a ON a.id = uas.article_id AND a.user_id = uas.user_id
            WHERE uas.user_id = $1
            GROUP BY a.feed_id
            """,
            user_id,
            str(AFFINITY_WINDOW_DAYS),
            AFFINITY_SAVE_WEIGHT,
            AFFINITY_OPEN_WEIGHT,
            AFFINITY_READ_WEIGHT,
        )
        return {
            row["feed_id"]: float(row["weight"] or 0.0)
            for row in rows
            if row["feed_id"] is not None
        }
    except Exception as e:
        logger.warning(f"For You affinity fetch failed: {e}")
        return {}


async def _fetch_interest_terms(conn, user_id: int) -> list[str]:
    """Terms from titles the user saved in the last 60 days."""
    try:
        rows = await conn.fetch(
            """
            SELECT a.title
            FROM user_article_state uas
            JOIN articles a ON a.id = uas.article_id AND a.user_id = uas.user_id
            WHERE uas.user_id = $1
              AND uas.is_saved
              AND COALESCE(uas.saved_at, a.published_datetime)
                    > NOW() - ($2 || ' days')::interval
            """,
            user_id,
            str(INTEREST_WINDOW_DAYS),
        )
        return extract_interest_terms([row["title"] or "" for row in rows])
    except Exception as e:
        logger.warning(f"For You interest-term fetch failed: {e}")
        return []


async def _fetch_trending_terms(
    conn, user_id: int, category: Optional[str]
) -> list[dict]:
    """Stored trending terms (same pattern as trending.get_trending)."""
    try:
        return await get_trending(conn, user_id, category, TRENDING_LIMIT)
    except Exception as e:
        logger.warning(f"For You trending fetch failed: {e}")
        return []


async def _fetch_keyword_filters(conn, user_id: int) -> list[dict[str, Any]]:
    """Enabled keyword rule filters, compiled (DSL for pg_search + regex)."""
    try:
        rows = await conn.fetch(
            """
            SELECT id, name, category_id, filter_value
            FROM article_filters
            WHERE user_id = $1 AND enabled AND filter_type = 'keyword'
            """,
            user_id,
        )
    except Exception as e:
        logger.warning(f"For You filter fetch failed: {e}")
        return []

    filters: list[dict[str, Any]] = []
    for row in rows:
        entry = dict(row)
        try:
            compiled = compile_rule(entry["filter_value"])
        except Exception:
            continue
        entry["dsl"] = compiled.dsl
        entry["regex_fn"] = compiled.regex_fn
        if compiled.dsl is None and compiled.regex_fn is None:
            continue
        filters.append(entry)
    return filters


async def _fetch_group_sizes(conn, user_id: int) -> dict[Any, int]:
    """Members per story group (NULL groups never appear here)."""
    try:
        rows = await conn.fetch(
            """
            SELECT story_group_id, COUNT(*) AS members
            FROM articles
            WHERE user_id = $1 AND story_group_id IS NOT NULL
            GROUP BY story_group_id
            """,
            user_id,
        )
        return {row["story_group_id"]: int(row["members"]) for row in rows}
    except Exception as e:
        logger.warning(f"For You story-group count failed: {e}")
        return {}


async def _filter_match_sets(
    conn,
    user_id: int,
    filters: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
) -> Optional[dict[int, set[int]]]:
    """
    Per filter, the ids of last-3-days articles matching its pg_search DSL
    (one set query per filter, capped by the candidate cap upstream).
    Returns None when pg_search is unavailable — callers then score
    filter_match = 0.0 for everyone. Regex-only rules still evaluate in
    Python via _match_filters.
    """
    if not any(entry.get("dsl") for entry in filters):
        return {}
    if not await _pg_search_available():
        return None
    hits: dict[int, set[int]] = {}
    for entry in filters:
        if not entry.get("dsl"):
            continue
        try:
            rows = await conn.fetch(
                """
                SELECT a.id
                FROM articles a
                WHERE a.user_id = $1
                  AND a.id @@@ $2::varchar
                  AND a.published_datetime > NOW() - INTERVAL '3 days'
                """,
                user_id,
                entry["dsl"],
            )
            hits[entry["id"]] = {row["id"] for row in rows}
        except Exception as e:
            logger.warning(f"For You filter '{entry.get('name')}' match failed: {e}")
            hits[entry["id"]] = set()
    return hits


async def _pg_search_available() -> bool:
    """database.pg_search_available(), guarded so this module imports
    cleanly without asyncpg (the import is function-local)."""
    try:
        from backend.database import pg_search_available

        return bool(await pg_search_available())
    except Exception:
        return False


def _match_filters(
    filters: list[dict[str, Any]],
    filter_hits: Optional[dict[int, set[int]]],
    article: dict[str, Any],
    pg_ok: bool,
) -> tuple[float, Optional[str]]:
    """
    First matching keyword filter for the candidate, scoped like the
    notification pipeline: the filter's category is NULL or the
    candidate's category. An article matches iff its DSL set contains it
    AND its regex clause (when any) passes; regex-only rules match on the
    regex alone. pg_search unavailable -> no filter ever matches.
    """
    if not filters or not pg_ok:
        return 0.0, None
    title = article.get("title") or ""
    description = article.get("description") or ""
    for entry in filters:
        if entry.get("category_id") is not None and (
            entry["category_id"] != article.get("category_id")
        ):
            continue
        regex_fn = entry.get("regex_fn")
        regex_ok = regex_fn is None or bool(regex_fn(title, description))
        if not regex_ok:
            continue
        dsl = entry.get("dsl")
        if dsl is None:
            return 1.0, entry["name"]  # regex-only rule
        if article["id"] in (filter_hits or {}).get(entry["id"], set()):
            return 1.0, entry["name"]
    return 0.0, None


def _primary_candidate_ids(candidates: list[dict[str, Any]]) -> set[int]:
    """Ids of candidates that lead their story group (smallest id); NULL
    groups always pass through."""
    min_id_by_group: dict[Any, int] = {}
    for article in candidates:
        group_id = article["story_group_id"]
        if group_id is None:
            continue
        current = min_id_by_group.get(group_id)
        if current is None or article["id"] < current:
            min_id_by_group[group_id] = article["id"]
    return {
        article["id"]
        for article in candidates
        if article["story_group_id"] is None
        or article["id"] == min_id_by_group[article["story_group_id"]]
    }


def _sort_ts(dt: Optional[datetime]) -> float:
    """Sort key for published_datetime (0 for unknown, naive treated UTC)."""
    if dt is None:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()
