"""
Trending topic detection over recent articles.

Every hour, terms from the last 6 hours of article titles/descriptions are
scored against their 7-day baseline frequency (the lightweight member of
the burst-detection family: recency-weighted term frequency vs baseline).
Terms that spike — and appear across several sources — are stored in
trending_topics for the /api/trending endpoint and the feeds-page strip.

Pure helpers (tokenizer, scoring) are unit-testable.
"""

from __future__ import annotations

import logging
import math
from collections import Counter, defaultdict
from typing import Optional

logger = logging.getLogger(__name__)

RECENT_WINDOW_HOURS = 6
BASELINE_WINDOW_DAYS = 7
MIN_RECENT_COUNT = 3          # a term needs this many recent articles to trend
MIN_SOURCE_COUNT = 2          # across at least this many distinct sources
MAX_TERMS_PER_BUCKET = 10
MIN_WORD_LEN = 4

STOPWORDS = {
    "this", "that", "with", "from", "have", "has", "had", "will", "would",
    "could", "should", "their", "them", "they", "been", "were", "what",
    "when", "where", "which", "while", "who", "whose", "your", "yours",
    "about", "after", "before", "being", "over", "under", "again",
    "than", "then", "them", "these", "those", "upon", "into", "onto",
    "said", "says", "say", "more", "most", "some", "such", "only",
    "also", "just", "like", "make", "made", "make", "much", "many",
    "amid", "among", "here", "there", "very", "well", "even", "ever",
    "first", "last", "next", "new", "old", "two", "three", "five",
    "amid", "despite", "against", "between", "through", "during",
    "years", "year", "week", "month", "days", "time", "part",
    "report", "reports", "reported", "update", "updates", "live",
}


def tokenize(text: str) -> list[str]:
    """Lowercase words of 4+ letters, minus stopwords."""
    import re

    if not text:
        return []
    return [
        w
        for w in (t.lower() for t in re.findall(r"[A-Za-z]{%d,}" % MIN_WORD_LEN, text))
        if w not in STOPWORDS
    ]


def score_terms(
    recent_docs: list[tuple[str, str]],
    baseline_docs: list[tuple[str, str]],
) -> list[dict]:
    """
    Score terms from recent docs against the baseline.

    recent_docs / baseline_docs: (source, combined_text) tuples.
    Returns [{"term", "article_count", "source_count", "score"}] sorted by
    score desc, filtered to MIN_RECENT_COUNT / MIN_SOURCE_COUNT.
    """
    recent_counter: Counter = Counter()
    recent_sources: dict[str, set] = defaultdict(set)
    for source, text in recent_docs:
        for term in set(tokenize(text)):
            recent_counter[term] += 1
            recent_sources[term].add(source or "unknown")

    baseline_counter: Counter = Counter()
    for _source, text in baseline_docs:
        for term in set(tokenize(text)):
            baseline_counter[term] += 1

    baseline_days = max(BASELINE_WINDOW_DAYS, 1)
    recent_fraction = RECENT_WINDOW_HOURS / 24
    scored = []
    for term, count in recent_counter.items():
        if count < MIN_RECENT_COUNT:
            continue
        source_count = len(recent_sources[term])
        if source_count < MIN_SOURCE_COUNT:
            continue
        baseline_daily = baseline_counter.get(term, 0) / baseline_days
        # spike = how much hotter the recent window runs vs the daily baseline
        baseline_daily = max(baseline_daily, 0.25)
        spike = (count / recent_fraction) / baseline_daily
        scored.append(
            {
                "term": term,
                "article_count": count,
                "source_count": source_count,
                "score": round(spike * (1 + math.log(count)), 3),
            }
        )

    scored.sort(key=lambda item: (-item["score"], -item["article_count"]))
    return scored[:MAX_TERMS_PER_BUCKET]


async def refresh_trending(conn, user_id: int) -> int:
    """Recompute trending terms for one user; returns terms stored."""
    recent_rows = await conn.fetch(
        """
        SELECT a.category, a.source, a.title, a.description
        FROM articles a
        WHERE a.user_id = $1
          AND a.published_datetime > NOW() - ($2 || ' hours')::interval
        """,
        user_id,
        str(RECENT_WINDOW_HOURS),
    )
    baseline_rows = await conn.fetch(
        """
        SELECT a.category, a.source, a.title, a.description
        FROM articles a
        WHERE a.user_id = $1
          AND a.published_datetime > NOW() - ($2 || ' days')::interval
        """,
        user_id,
        str(BASELINE_WINDOW_DAYS),
    )

    def bucket(rows):
        per_category: dict[str, list] = defaultdict(list)
        for row in rows:
            text = f"{row['title'] or ''} {row['description'] or ''}"
            per_category[(row["category"] or "").strip()].append(
                (row["source"], text)
            )
        return per_category

    recent_buckets = bucket(recent_rows)
    baseline_buckets = bucket(baseline_rows)

    results: list[tuple[str, dict]] = []
    for category, docs in recent_buckets.items():
        baseline = baseline_buckets.get(category, []) + baseline_buckets.get("", [])
        for item in score_terms(docs, baseline):
            results.append((category, item))

    async with conn.transaction():
        await conn.execute("DELETE FROM trending_topics WHERE user_id = $1", user_id)
        for category, item in results:
            await conn.execute(
                """
                INSERT INTO trending_topics
                    (user_id, category, term, article_count, source_count)
                VALUES ($1, $2, $3, $4, $5)
                """,
                user_id,
                category,
                item["term"],
                item["article_count"],
                item["source_count"],
            )
    return len(results)


async def refresh_all_trending(conn) -> None:
    """Hourly job: recompute for every user that has recent articles."""
    try:
        user_ids = await conn.fetch(
            "SELECT DISTINCT user_id FROM articles WHERE published_datetime > NOW() - INTERVAL '2 days'"
        )
        total = 0
        for row in user_ids:
            total += await refresh_trending(conn, row["user_id"])
        if total:
            logger.info(f"Trending refresh stored {total} terms")
    except Exception as e:
        logger.warning(f"Trending refresh failed: {e}")


async def get_trending(
    conn, user_id: int, category: Optional[str] = None, limit: int = 12
) -> list[dict]:
    """Stored trending terms for the strip, newest compute first."""
    if category:
        rows = await conn.fetch(
            """
            SELECT category, term, article_count, source_count, computed_at
            FROM trending_topics
            WHERE user_id = $1 AND category = $2
            ORDER BY article_count DESC LIMIT $3
            """,
            user_id,
            category,
            limit,
        )
    else:
        rows = await conn.fetch(
            """
            SELECT DISTINCT ON (term) category, term, article_count, source_count, computed_at
            FROM trending_topics
            WHERE user_id = $1
            ORDER BY term, article_count DESC
            LIMIT $3
            """,
            user_id,
            limit,
        )
    return [
        {
            "category": row["category"],
            "term": row["term"],
            "article_count": row["article_count"],
            "source_count": row["source_count"],
        }
        for row in rows
    ]
