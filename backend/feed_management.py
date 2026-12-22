"""
Agent-oriented bulk feed management for the external API / MCP server.

Everything here builds on `feed_service` (validation, category get-or-create,
feed insert, initial fetch) and keeps every query scoped to one user_id.
Each bulk operation returns one result per input item so an AI agent can see
exactly what happened (or, with dry_run=True, what *would* happen) without any
database writes.
"""

import asyncio
import logging
from collections import Counter
from urllib.parse import urlsplit, urlunsplit

from backend import feed_service
from backend.feed_service import FeedValidationError

logger = logging.getLogger(__name__)

MAX_BULK_ADD = 25
MAX_BULK_FEEDS = 100
INITIAL_FETCH_CONCURRENCY = 4


def normalize_feed_url(url: str) -> str:
    """Key used to detect duplicates: lowercase scheme/host, no fragment, no
    trailing slash on the path. The stored URL stays as the caller gave it."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        # A malformed legacy subscription must not prevent future imports.
        return url
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, ""))


def summarize(results: list[dict]) -> dict:
    counts = Counter(r["status"] for r in results)
    return {"total": len(results), **dict(counts)}


async def _category_index(conn, user_id: int) -> dict[str, dict]:
    rows = await conn.fetch(
        "SELECT id, name FROM categories WHERE user_id = $1", user_id
    )
    return {r["name"].lower(): {"id": r["id"], "name": r["name"]} for r in rows}


async def bulk_add_feeds(
    conn,
    user_id: int,
    items: list[dict],
    *,
    default_category: str | None = None,
    dry_run: bool = False,
) -> list[dict]:
    """Validate (and unless dry_run, insert) up to MAX_BULK_ADD feeds.

    Items: {url, category?, name?, polling_interval?, fetch_full_content?}.
    A missing item category falls back to `default_category`. Categories may
    be existing names (case-insensitive) or new names (created on add).
    Duplicates are reported, never errors: against the account's feeds
    ("duplicate") and within the batch ("duplicate_in_request").
    Statuses: would_add / added / duplicate / duplicate_in_request / invalid /
    failed. `_feed_info` (internal) carries created feeds for the fetch step.
    """
    if not items:
        raise FeedValidationError("At least one feed is required")
    if len(items) > MAX_BULK_ADD:
        raise FeedValidationError(f"At most {MAX_BULK_ADD} feeds per request")

    existing_rows = await conn.fetch("SELECT id, url FROM feeds WHERE user_id = $1", user_id)
    existing = {normalize_feed_url(r["url"]): r["id"] for r in existing_rows}
    categories = await _category_index(conn, user_id)
    seen_in_batch: dict[str, int] = {}
    results: list[dict] = []

    for index, item in enumerate(items):
        raw_url = (item.get("url") or "").strip()
        result = {"index": index, "url": raw_url, "status": "invalid"}
        results.append(result)
        try:
            url, category_name = feed_service.validate_feed_input(
                raw_url, item.get("category") or default_category
            )
        except FeedValidationError as exc:
            result["message"] = str(exc)
            continue

        key = normalize_feed_url(url)
        result["category"] = category_name
        if key in existing:
            result.update(status="duplicate", existing_feed_id=existing[key],
                          message="Feed with this URL already exists")
            continue
        if key in seen_in_batch:
            result.update(status="duplicate_in_request", duplicate_of_index=seen_in_batch[key],
                          message="Same URL appears earlier in this request")
            continue
        seen_in_batch[key] = index

        known = categories.get(category_name.lower())
        if known:
            category_name = known["name"]
            result["category"] = category_name
            result["category_status"] = "existing"
        else:
            result["category_status"] = "new"

        if dry_run:
            result.update(status="would_add", message="Would add feed")
            continue

        interval = item.get("polling_interval") or 60
        try:
            async with conn.transaction():
                info = await feed_service.add_feed_for_user(
                    conn, user_id, url=url, category_name=category_name,
                    name=item.get("name") or "", polling_interval=interval,
                    fetch_full_content=bool(item.get("fetch_full_content")),
                )
        except FeedValidationError as exc:
            lowered = str(exc).lower()
            result.update(status="duplicate" if "already exists" in lowered else "invalid",
                          message=str(exc))
            continue
        except Exception:  # one bad item must not abort the batch
            logger.exception("Bulk add failed at index %s", index)
            result.update(status="failed", message="Could not add feed")
            continue
        categories[info["category"].lower()] = {"id": info["category_id"], "name": info["category"]}
        result.update(status="added", feed_id=info["feed_id"], feed_name=info["feed_name"],
                      category=info["category"], category_id=info["category_id"],
                      message="Feed added")
        result["_feed_info"] = info
    return results


async def fetch_added_feeds(results: list[dict], user_id: int, *, fetch_fn=None) -> None:
    """Run the shared initial import for every freshly added item (bounded
    concurrency) and record articles_added / fetch_blocked / fetch errors on
    the item. Strips the internal `_feed_info` key. Failures never remove
    feeds; the scheduler retries later."""
    semaphore = asyncio.Semaphore(INITIAL_FETCH_CONCURRENCY)

    async def run(result: dict) -> None:
        info = result.pop("_feed_info", None)
        if info is None:
            return
        async with semaphore:
            try:
                fetched = await feed_service.run_initial_feed_fetch(info, user_id, fetch_fn=fetch_fn)
            except Exception as exc:
                logger.exception("Bulk initial fetch failed for %s", info["url"])
                result.update(articles_added=0, fetch_error=str(exc),
                              message="Feed added but initial fetch failed")
                return
        result["articles_added"] = fetched["articles_added"]
        result["fetch_blocked"] = fetched["fetch_blocked"]
        if fetched["fetch_blocked"]:
            result["message"] = "Feed added but initial fetch was blocked"
        else:
            result["message"] = f"Feed added with {fetched['articles_added']} articles"

    await asyncio.gather(*(run(r) for r in results))


async def _owned_feeds(conn, user_id: int, feed_ids: list[int]) -> dict[int, dict]:
    rows = await conn.fetch(
        'SELECT id, name, category_id, category, "isActive" AS is_active '
        "FROM feeds WHERE user_id = $1 AND id = ANY($2::int[])",
        user_id,
        feed_ids,
    )
    return {r["id"]: dict(r) for r in rows}


def _check_size(count: int, what: str) -> None:
    if count == 0:
        raise FeedValidationError(f"At least one {what} is required")
    if count > MAX_BULK_FEEDS:
        raise FeedValidationError(f"At most {MAX_BULK_FEEDS} {what}s per request")


async def bulk_categorize_feeds(
    conn, user_id: int, assignments: list[dict], *, dry_run: bool = False
) -> list[dict]:
    """Move existing feeds to categories chosen by name ({feed_id, category}).

    The category may be an existing one (case-insensitive) or a new name that
    is created on demand. Feeds not owned by the account are "not_found".
    Statuses: would_move / moved / unchanged / not_found / invalid /
    duplicate_in_request. Feed rows, their articles and category ids move
    together so denormalized names stay consistent.
    """
    _check_size(len(assignments), "assignment")
    owned = await _owned_feeds(conn, user_id, [a["feed_id"] for a in assignments])
    categories = await _category_index(conn, user_id)
    seen: set[int] = set()
    results: list[dict] = []
    plan: dict[str, list[int]] = {}

    for index, item in enumerate(assignments):
        feed_id = item["feed_id"]
        result = {"index": index, "feed_id": feed_id, "status": "invalid"}
        results.append(result)
        try:
            name = feed_service.clean_category_name(item.get("category"))
        except FeedValidationError as exc:
            result["message"] = str(exc)
            continue
        feed = owned.get(feed_id)
        if feed is None:
            result.update(status="not_found", message="Feed not found")
            continue
        if feed_id in seen:
            result.update(status="duplicate_in_request", message="Feed listed more than once")
            continue
        seen.add(feed_id)
        known = categories.get(name.lower())
        result.update(feed_name=feed["name"], from_category=feed["category"],
                      category=known["name"] if known else name,
                      category_status="existing" if known else "new")
        if known and known["id"] == feed["category_id"]:
            result.update(status="unchanged", message="Feed is already in this category")
            continue
        result["status"] = "would_move" if dry_run else "moved"
        result["message"] = "Would move feed" if dry_run else "Feed moved"
        plan.setdefault(name.lower(), []).append(index)

    if dry_run:
        return results

    for key, indexes in plan.items():
        try:
            async with conn.transaction():
                row = await feed_service.get_or_create_user_category(
                    conn, user_id, results[indexes[0]]["category"]
                )
                await feed_service.move_feeds_to_category(
                    conn, user_id, [results[i]["feed_id"] for i in indexes], row
                )
        except Exception:
            logger.exception("Bulk categorize failed for category %s", key)
            for i in indexes:
                results[i].update(status="failed", message="Could not move feed")
            continue
        for i in indexes:
            results[i]["category_id"] = row["id"]
    return results


async def bulk_set_feeds_active(
    conn, user_id: int, feed_ids: list[int], is_active: bool, *, dry_run: bool = False
) -> list[dict]:
    """Pause (is_active=False) or resume existing feeds. Statuses:
    would_pause/would_resume, paused/resumed, unchanged, not_found,
    duplicate_in_request."""
    _check_size(len(feed_ids), "feed")
    owned = await _owned_feeds(conn, user_id, feed_ids)
    verb = "resume" if is_active else "pause"
    done = "resumed" if is_active else "paused"
    seen: set[int] = set()
    results: list[dict] = []
    to_change: list[int] = []
    for index, feed_id in enumerate(feed_ids):
        result = {"index": index, "feed_id": feed_id}
        results.append(result)
        feed = owned.get(feed_id)
        if feed is None:
            result.update(status="not_found", message="Feed not found")
        elif feed_id in seen:
            result.update(status="duplicate_in_request", message="Feed listed more than once")
        else:
            seen.add(feed_id)
            result["feed_name"] = feed["name"]
            if bool(feed["is_active"]) == is_active:
                result.update(status="unchanged", message=f"Feed is already {done}")
            else:
                result.update(status=f"would_{verb}" if dry_run else done,
                              message=f"Would {verb} feed" if dry_run else f"Feed {done}")
                to_change.append(feed_id)
    if to_change and not dry_run:
        await feed_service.set_feeds_active(conn, user_id, to_change, is_active)
    return results
