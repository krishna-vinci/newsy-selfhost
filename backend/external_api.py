import asyncio
import asyncpg
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from backend import cache, database, discovery, feed_management, feed_service, filter_service, ranking, trending
from backend.ai_summary import SummaryGenerationError, summarize_article_for_user
from backend.auth import authenticate_request, require_request_user, require_session_user
from backend.config import Config
from backend.feed_service import (
    FeedValidationError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from backend.filter_service import FilterScopeError, FilterValidationError
from backend.worker import extract_article_content_with_readability
from backend.youtube_embed import convert_links_to_embeds

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/external", tags=["external-api"])

STREAM_POLL_INTERVAL_SECONDS = 2
STREAM_HEARTBEAT_SECONDS = 15
STREAM_CURSOR_PATTERN = re.compile(r"^a(?P<article_id>\d+)-n(?P<notification_id>\d+)$")


class ExternalApiConfigPayload(BaseModel):
    enabled: bool | None = None
    sse_enabled: bool | None = None
    write_enabled: bool | None = None


class ExternalArticleExtractPayload(BaseModel):
    force_refresh: bool = Field(default=False)


class ExternalArticleStarPayload(BaseModel):
    starred: bool = Field(default=True)


class ExternalArticlesMarkReadPayload(BaseModel):
    article_ids: list[int] = Field(min_length=1, max_length=200)


class ExternalFeedCreatePayload(BaseModel):
    url: str = Field(min_length=1, max_length=2000)
    name: str | None = Field(default=None, max_length=200)
    category: str = Field(min_length=1, max_length=100)
    polling_interval_hours: float | None = Field(default=None, gt=0, le=24 * 30)
    fetch_full_content: bool = False


class ExternalFeedUpdatePayload(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    category_id: int | None = None
    category: str | None = Field(default=None, min_length=1, max_length=100)
    polling_interval: int | None = Field(default=None, gt=0, le=24 * 60)
    fetch_full_content: bool | None = None
    isActive: bool | None = None
    is_active: bool | None = None


class ExternalCategoryPayload(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    dry_run: bool = False


class ExternalBulkFeedItem(BaseModel):
    url: str = Field(min_length=1, max_length=2000)
    name: str | None = Field(default=None, max_length=200)
    category: str | None = Field(default=None, max_length=100)
    polling_interval_hours: float | None = Field(default=None, gt=0, le=24 * 30)
    fetch_full_content: bool = False


class ExternalBulkAddPayload(BaseModel):
    feeds: list[ExternalBulkFeedItem] = Field(min_length=1, max_length=feed_management.MAX_BULK_ADD)
    default_category: str | None = Field(default=None, max_length=100)
    dry_run: bool = False


class ExternalFeedAssignment(BaseModel):
    feed_id: int
    category: str = Field(min_length=1, max_length=100)


class ExternalBulkCategorizePayload(BaseModel):
    assignments: list[ExternalFeedAssignment] = Field(
        min_length=1, max_length=feed_management.MAX_BULK_FEEDS
    )
    dry_run: bool = False


class ExternalBulkStatusPayload(BaseModel):
    feed_ids: list[int] = Field(min_length=1, max_length=feed_management.MAX_BULK_FEEDS)
    is_active: bool
    dry_run: bool = False


class ExternalFilterPayload(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    filter_type: str | None = None  # keyword (default on create) | topic | mute
    filter_value: str = Field(min_length=1, max_length=2000)
    mode: str | None = None
    category_id: int | None = None
    feed_id: int | None = None
    auto_star: bool = True
    auto_notify: bool = True
    enabled: bool = True


class ExternalReportSchedulePayload(BaseModel):
    category: str = Field(min_length=1, max_length=100)
    schedule_type: str = Field(pattern="^(daily|weekly)$")
    schedule_hour: int = Field(default=0, ge=0, le=23)
    schedule_minute: int = Field(default=0, ge=0, le=59)
    enabled: bool = True


def _default_external_api_settings() -> dict[str, bool]:
    return {"enabled": False, "sse_enabled": True, "write_enabled": False}


async def _get_external_api_settings(conn: Any, user_id: int) -> dict[str, bool]:
    row = await conn.fetchrow(
        "SELECT is_enabled, sse_enabled, write_enabled FROM user_external_api_settings WHERE user_id = $1",
        user_id,
    )
    if not row:
        return _default_external_api_settings()
    return {
        "enabled": bool(row["is_enabled"]),
        "sse_enabled": bool(row["sse_enabled"]),
        "write_enabled": bool(row["write_enabled"]),
    }


async def _save_external_api_settings(
    conn: Any, user_id: int, *, enabled: bool, sse_enabled: bool, write_enabled: bool
) -> dict[str, bool]:
    await conn.execute(
        """
        INSERT INTO user_external_api_settings (user_id, is_enabled, sse_enabled, write_enabled, updated_at)
        VALUES ($1, $2, $3, $4, NOW())
        ON CONFLICT (user_id)
        DO UPDATE SET is_enabled = $2, sse_enabled = $3, write_enabled = $4, updated_at = NOW()
        """,
        user_id,
        enabled,
        sse_enabled,
        write_enabled,
    )
    return {"enabled": enabled, "sse_enabled": sse_enabled, "write_enabled": write_enabled}


def _build_external_api_config_response(request: Request, settings: dict[str, bool]) -> dict[str, Any]:
    public_base_url = Config.PUBLIC_URL.rstrip("/") if Config.PUBLIC_URL else None
    return {
        **settings,
        "public_base_url": public_base_url,
        "endpoints": {
            "categories": "/api/external/categories",
            "feeds": "/api/external/feeds",
            "articles": "/api/external/articles",
            "article_detail": "/api/external/articles/{article_id}",
            "article_extract": "/api/external/articles/{article_id}/extract",
            "article_summarize": "/api/external/articles/{article_id}/summarize",
            "article_star": "/api/external/articles/{article_id}/star",
            "articles_mark_read": "/api/external/articles/mark-read",
            "trending": "/api/external/trending",
            "for_you": "/api/external/for-you",
            "updates": "/api/external/updates",
            "notifications": "/api/external/notifications",
            "stream": "/api/external/stream",
            "saved_searches": "/api/external/saved-searches",
            "discovery": "/api/external/discovery",
            "filters": "/api/external/filters",
            "filter_statistics": "/api/external/filters/statistics/all",
            "report_files": "/api/external/reports/files",
            "report_schedules": "/api/external/reports/schedules",
        },
        "auth": {
            "scheme": "Bearer",
            "token_prefix": "nsy_",
            "note": "Use a personal API token in the Authorization header.",
        },
    }


async def _require_external_api_enabled(request: Request, *, require_sse: bool = False) -> dict[str, Any]:
    user = require_request_user(request)
    conn = await database.get_db_connection()
    try:
        settings = await _get_external_api_settings(conn, user["id"])
    finally:
        await database.release_db_connection(conn)

    if not settings["enabled"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="External API is disabled for this account",
        )
    if require_sse and not settings["sse_enabled"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="External API streaming is disabled for this account",
        )
    return user


async def _require_external_write_enabled(request: Request) -> dict[str, Any]:
    user = require_request_user(request)
    conn = await database.get_db_connection()
    try:
        settings = await _get_external_api_settings(conn, user["id"])
    finally:
        await database.release_db_connection(conn)

    if not settings["enabled"] or not settings["write_enabled"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="External API write operations are disabled for this account",
        )
    return user


async def _require_gate(request: Request, *, dry_run: bool) -> dict[str, Any]:
    """Writes need the write toggle; a dry-run preview changes nothing, so it
    only needs the external API enabled."""
    if dry_run:
        return await _require_external_api_enabled(request)
    return await _require_external_write_enabled(request)


def _validation_http_error(exc: FeedValidationError) -> HTTPException:
    if isinstance(exc, ResourceNotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, ResourceConflictError):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    return HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))


def _parse_since(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid ISO 8601 timestamp") from exc


def _append_article_filters(
    query_parts: list[str],
    params: list[Any],
    *,
    article_id: int | None = None,
    category: str | None = None,
    feed_url: str | None = None,
    starred: bool = False,
    search_query: str | None = None,
    since: datetime | None = None,
) -> None:
    if article_id is not None:
        params.append(article_id)
        query_parts.append(f"AND a.id = ${len(params)}")

    if category:
        params.append(category)
        query_parts.append(f"AND a.category = ${len(params)}")

    if feed_url:
        params.append(feed_url)
        query_parts.append(f"AND f.url = ${len(params)}")

    if since is not None:
        params.append(since)
        query_parts.append(f"AND a.published_datetime >= ${len(params)}")

    if starred:
        query_parts.append("AND COALESCE(uas.is_saved, false) = true")

    if search_query:
        params.append(f"%{search_query}%")
        query_parts.append(
            f"AND (a.title ILIKE ${len(params)} OR a.description ILIKE ${len(params)} OR a.content ILIKE ${len(params)})"
        )


def _serialize_article_row(row: Any, *, include_content: bool = False) -> dict[str, Any]:
    has_full_content = _has_full_content(row["content"])
    payload = {
        "id": row["id"],
        "title": row["title"],
        "link": row["link"],
        "description": row["description"],
        "thumbnail": row["thumbnail"],
        "published": row["published"],
        "published_at": row["published_datetime"].isoformat()
        if row["published_datetime"]
        else None,
        "category": row["category"],
        "source": row["source"] or "Unknown",
        "story_group_id": str(row["story_group_id"]) if row.get("story_group_id") else None,
        "starred": bool(row["starred"]),
        "read": bool(row["is_read"]),
        "has_full_content": has_full_content,
        "feed": {
            "id": row["feed_id"],
            "name": row["feed_name"],
            "url": row["feed_url"],
        },
    }
    if include_content:
        payload["content"] = row["content"]
    return payload


def _has_full_content(content: str | None) -> bool:
    if not content or not content.strip():
        return False

    normalized = content.strip().lower()
    invalid_markers = (
        "<p>no content could be extracted.</p>",
        "<p>request timed out while fetching article.</p>",
    )
    if normalized in invalid_markers:
        return False
    if normalized.startswith("<p>failed to fetch article"):
        return False
    if normalized.startswith("<p>error extracting content"):
        return False
    return True


def _article_select_columns(*, include_content: bool) -> list[str]:
    columns = [
        "a.id",
        "a.title",
        "a.link",
        "a.description",
        "a.thumbnail",
        "a.published",
        "a.published_datetime",
        "a.category",
        "a.source",
        "a.story_group_id",
        "COALESCE(uas.is_saved, false) AS starred",
        "COALESCE(uas.is_read, false) AS is_read",
        "f.id AS feed_id",
        "f.name AS feed_name",
        "f.url AS feed_url",
    ]
    if include_content:
        columns.append("a.content")
    else:
        columns.append("NULL::TEXT AS content")
    return columns


def _article_query_header(include_content: bool) -> list[str]:
    return [
        f"SELECT {', '.join(_article_select_columns(include_content=include_content))}",
        "FROM articles a",
        'JOIN feeds f ON f.id = a.feed_id AND f.user_id = $1 AND f."isActive" = true',
        "LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1",
        "WHERE a.user_id = $1",
    ]


async def _fuzzy_article_rows(
    conn,
    user_id: int,
    *,
    include_content: bool,
    category: str | None,
    feed_url: str | None,
    since_dt: datetime | None,
    starred: bool,
    q: str,
    limit: int,
) -> list[Any]:
    """One edit-distance-1 retry over title/description when the exact search
    barely hit. Same shape as the listing rows; never raises — on any failure
    the caller just serves the exact rows."""
    from backend.filter_rules import (
        FUZZY_DISTANCE,
        RuleSyntaxError,
        compile_rule,
        split_search_query,
    )

    loose_tokens, residual_text = split_search_query(q)
    if not loose_tokens:
        return []
    query_parts = _article_query_header(include_content)
    params: list[Any] = [user_id]
    _append_article_filters(
        query_parts,
        params,
        category=category,
        feed_url=feed_url,
        starred=starred,
        since=since_dt,
    )
    token_clauses = []
    for token in loose_tokens:
        params.append(token)
        p = len(params)
        token_clauses.append(
            f"(a.id @@@ paradedb.fuzzy_term('title', ${p}, distance => {FUZZY_DISTANCE}) "
            f"OR a.id @@@ paradedb.fuzzy_term('description', ${p}, distance => {FUZZY_DISTANCE}))"
        )
    query_parts.append("AND " + " AND ".join(token_clauses))
    residual = residual_text.strip()
    if residual:
        try:
            residual_dsl = compile_rule(residual).dsl
        except RuleSyntaxError:
            return []
        if residual_dsl:
            params.append(residual_dsl)
            query_parts.append(f"AND a.id @@@ ${len(params)}::varchar")
    query_parts.append("ORDER BY a.published_datetime DESC NULLS LAST, a.id DESC")
    params.append(limit)
    query_parts.append(f"LIMIT ${len(params)}")
    try:
        return await conn.fetch("\n".join(query_parts), *params)
    except Exception as exc:
        logger.warning("External fuzzy retry failed for user %s: %s", user_id, exc)
        return []


async def _get_article_row(
    conn: Any, user_id: int, article_id: int, *, include_content: bool = True
) -> Any:
    query_parts = [
        f"SELECT {', '.join(_article_select_columns(include_content=include_content))}",
        "FROM articles a",
        'JOIN feeds f ON f.id = a.feed_id AND f.user_id = $1 AND f."isActive" = true',
        "LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1",
        "WHERE a.user_id = $1",
    ]
    params: list[Any] = [user_id]
    _append_article_filters(query_parts, params, article_id=article_id)
    return await conn.fetchrow("\n".join(query_parts), *params)


async def _upsert_user_article_state(
    conn: Any,
    *,
    user_id: int,
    article_id: int,
    article_link: str,
    is_read: bool | None = None,
    is_saved: bool | None = None,
) -> None:
    """
    Mirror of main.py's upsert_user_article_state for the external write
    endpoints (main.py pulls in the whole app, so it cannot be imported
    here). None keeps the stored flag, otherwise the flag — and its
    timestamp — is set/cleared.
    """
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
        False,
    )


def _serialize_notification_row(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "channel": row["channel"],
        "kind": row["kind"],
        "title": row["title"],
        "body": row["body"],
        "link": row["link"],
        "article_id": row["article_id"],
        "sent_at": row["sent_at"].isoformat() if row["sent_at"] else None,
    }


def _parse_stream_cursor(last_event_id: str | None) -> tuple[int, int]:
    if not last_event_id:
        return 0, 0

    match = STREAM_CURSOR_PATTERN.fullmatch(last_event_id.strip())
    if not match:
        return 0, 0

    return int(match.group("article_id")), int(match.group("notification_id"))


def _format_stream_cursor(article_id: int, notification_id: int) -> str:
    return f"a{article_id}-n{notification_id}"


def _format_sse(event: str, data: dict[str, Any], event_id: str | None = None) -> str:
    message_parts = []
    if event_id:
        message_parts.append(f"id: {event_id}")
    if event:
        message_parts.append(f"event: {event}")
    message_parts.append(f"data: {json.dumps(data, separators=(',', ':'))}")
    return "\n".join(message_parts) + "\n\n"


async def _fetch_stream_articles(
    conn: Any,
    user_id: int,
    article_cursor: int,
    *,
    category: str | None,
    feed_url: str | None,
    since: datetime | None,
) -> list[Any]:
    query_parts = [
        """
        SELECT a.id, a.title, a.link, a.description, a.thumbnail, a.published, a.published_datetime,
               a.category, a.content, a.source,
               COALESCE(uas.is_saved, false) AS starred,
               COALESCE(uas.is_read, false) AS is_read,
               f.id AS feed_id, f.name AS feed_name, f.url AS feed_url
        FROM articles a
        JOIN feeds f ON f.id = a.feed_id AND f.user_id = $1
        LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1
        WHERE a.user_id = $1
        """
    ]
    params: list[Any] = [user_id]

    if article_cursor > 0:
        params.append(article_cursor)
        query_parts.append(f"AND a.id > ${len(params)}")
    elif since is not None:
        params.append(since)
        query_parts.append(f"AND a.published_datetime >= ${len(params)}")

    if category:
        params.append(category)
        query_parts.append(f"AND a.category = ${len(params)}")

    if feed_url:
        params.append(feed_url)
        query_parts.append(f"AND f.url = ${len(params)}")

    query_parts.append("ORDER BY a.id ASC LIMIT 50")
    return await conn.fetch("\n".join(query_parts), *params)


async def _fetch_stream_notifications(
    conn: Any,
    user_id: int,
    notification_cursor: int,
    *,
    category: str | None,
    feed_url: str | None,
    since: datetime | None,
) -> list[Any]:
    query_parts = [
        """
        SELECT n.id, n.channel, n.kind, n.title, n.body, n.link, n.article_id, n.sent_at
        FROM user_notifications n
        LEFT JOIN articles a ON a.id = n.article_id AND a.user_id = $1
        LEFT JOIN feeds f ON f.id = a.feed_id AND f.user_id = $1
        WHERE n.user_id = $1
        """
    ]
    params: list[Any] = [user_id]

    if notification_cursor > 0:
        params.append(notification_cursor)
        query_parts.append(f"AND n.id > ${len(params)}")
    elif since is not None:
        params.append(since)
        query_parts.append(f"AND n.sent_at >= ${len(params)}")

    if category:
        params.append(category)
        query_parts.append(f"AND a.category = ${len(params)}")

    if feed_url:
        params.append(feed_url)
        query_parts.append(f"AND f.url = ${len(params)}")

    query_parts.append("ORDER BY n.id ASC LIMIT 50")
    return await conn.fetch("\n".join(query_parts), *params)


@router.get("/config")
async def get_external_api_config(request: Request) -> JSONResponse:
    user = require_session_user(request)
    conn = await database.get_db_connection()
    try:
        settings = await _get_external_api_settings(conn, user["id"])
    finally:
        await database.release_db_connection(conn)

    response = JSONResponse(_build_external_api_config_response(request, settings))
    response.headers["Cache-Control"] = "no-store"
    return response


@router.put("/config")
async def update_external_api_config(
    payload: ExternalApiConfigPayload, request: Request
) -> JSONResponse:
    user = require_session_user(request)
    conn = await database.get_db_connection()
    try:
        existing = await _get_external_api_settings(conn, user["id"])
        next_enabled = payload.enabled if payload.enabled is not None else existing["enabled"]
        next_sse_enabled = (
            payload.sse_enabled
            if payload.sse_enabled is not None
            else existing["sse_enabled"]
        )
        next_write_enabled = (
            payload.write_enabled
            if payload.write_enabled is not None
            else existing["write_enabled"]
        )
        settings = await _save_external_api_settings(
            conn,
            user["id"],
            enabled=next_enabled,
            sse_enabled=next_enabled and next_sse_enabled,
            write_enabled=next_enabled and next_write_enabled,
        )
    finally:
        await database.release_db_connection(conn)

    response = JSONResponse(_build_external_api_config_response(request, settings))
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/categories")
async def list_external_categories(request: Request) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    conn = await database.get_db_connection()
    try:
        rows = await conn.fetch(
            """
            SELECT c.id,
                   c.name,
                   c.priority,
                   c.is_default,
                   COUNT(DISTINCT f.id) AS feed_count,
                   COUNT(DISTINCT a.id) AS article_count,
                   COUNT(DISTINCT CASE WHEN uas.is_read IS NULL OR uas.is_read = false THEN a.id END) AS unread_count
            FROM categories c
            LEFT JOIN feeds f ON f.category_id = c.id AND f.user_id = c.user_id
            LEFT JOIN articles a ON a.category_id = c.id AND a.user_id = c.user_id
            LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = c.user_id
            WHERE c.user_id = $1
            GROUP BY c.id, c.name, c.priority, c.is_default
            ORDER BY c.priority ASC, c.name ASC
            """,
            user["id"],
        )
        return JSONResponse(
            {
                "items": [
                    {
                        "id": row["id"],
                        "name": row["name"],
                        "priority": row["priority"],
                        "is_default": row["is_default"],
                        "feed_count": row["feed_count"],
                        "article_count": row["article_count"],
                        "unread_count": row["unread_count"],
                    }
                    for row in rows
                ]
            }
        )
    finally:
        await database.release_db_connection(conn)


@router.get("/feeds")
async def list_external_feeds(request: Request) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    conn = await database.get_db_connection()
    try:
        rows = await conn.fetch(
            """
            SELECT f.id,
                   f.name,
                   f.url,
                   f."isActive" AS is_active,
                   f.priority,
                   f.retention_days,
                   f.polling_interval,
                   f.fetch_full_content,
                   c.id AS category_id,
                   c.name AS category_name,
                   COUNT(DISTINCT a.id) AS article_count,
                   COUNT(DISTINCT CASE WHEN uas.is_read IS NULL OR uas.is_read = false THEN a.id END) AS unread_count
            FROM feeds f
            JOIN categories c ON c.id = f.category_id AND c.user_id = f.user_id
            LEFT JOIN articles a ON a.feed_id = f.id AND a.user_id = f.user_id
            LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = f.user_id
            WHERE f.user_id = $1
            GROUP BY f.id, c.id, c.name
            ORDER BY c.name ASC, f.priority ASC, f.name ASC
            """,
            user["id"],
        )
        return JSONResponse(
            {
                "items": [
                    {
                        "id": row["id"],
                        "name": row["name"],
                        "url": row["url"],
                        "is_active": row["is_active"],
                        "priority": row["priority"],
                        "retention_days": row["retention_days"],
                        "polling_interval": row["polling_interval"],
                        "fetch_full_content": row["fetch_full_content"],
                        "article_count": row["article_count"],
                        "unread_count": row["unread_count"],
                        "category": {
                            "id": row["category_id"],
                            "name": row["category_name"],
                        },
                    }
                    for row in rows
                ]
            }
        )
    finally:
        await database.release_db_connection(conn)


@router.get("/articles")
async def list_external_articles(
    request: Request,
    category: str | None = Query(default=None),
    feed_url: str | None = Query(default=None),
    q: str | None = Query(default=None),
    since: str | None = Query(default=None),
    starred: bool = Query(default=False),
    include_content: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    since_dt = _parse_since(since)
    conn = await database.get_db_connection()
    try:
        # On ParadeDB deployments the query runs through the same rule grammar
        # as internal search (AND/OR/NOT, phrases, fields); vanilla Postgres
        # falls back to substring matching, as does a regex-only rule.
        search_dsl = None
        if q:
            from backend.filter_rules import RuleSyntaxError, compile_rule

            if await database.pg_search_available():
                try:
                    search_dsl = compile_rule(q).dsl
                except RuleSyntaxError:
                    search_dsl = None

        query_parts = _article_query_header(include_content)
        params: list[Any] = [user["id"]]
        _append_article_filters(
            query_parts,
            params,
            category=category,
            feed_url=feed_url,
            starred=starred,
            search_query=None if search_dsl else q,
            since=since_dt,
        )
        if search_dsl:
            params.append(search_dsl)
            query_parts.append(f"AND a.id @@@ ${len(params)}::varchar")
        query_parts.append("ORDER BY a.published_datetime DESC NULLS LAST, a.id DESC")
        params.extend([limit, offset])
        query_parts.append(f"LIMIT ${len(params) - 1} OFFSET ${len(params)}")

        count_query_parts = [
            "SELECT COUNT(*)",
            "FROM articles a",
            'JOIN feeds f ON f.id = a.feed_id AND f.user_id = $1 AND f."isActive" = true',
            "LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1",
            "WHERE a.user_id = $1",
        ]
        count_params: list[Any] = [user["id"]]
        _append_article_filters(
            count_query_parts,
            count_params,
            category=category,
            feed_url=feed_url,
            starred=starred,
            search_query=None if search_dsl else q,
            since=since_dt,
        )
        if search_dsl:
            count_params.append(search_dsl)
            count_query_parts.append(f"AND a.id @@@ ${len(count_params)}::varchar")

        rows = await conn.fetch("\n".join(query_parts), *params)
        total = await conn.fetchval("\n".join(count_query_parts), *count_params)

        fuzzy_used = False
        if q and search_dsl:
            from backend.filter_rules import FUZZY_TRIGGER_RESULTS

            if total < FUZZY_TRIGGER_RESULTS:
                fuzzy_rows = await _fuzzy_article_rows(
                    conn,
                    user["id"],
                    include_content=include_content,
                    category=category,
                    feed_url=feed_url,
                    since_dt=since_dt,
                    starred=starred,
                    q=q,
                    limit=limit,
                )
                if fuzzy_rows:
                    exact_ids = {row["id"] for row in rows}
                    rows = list(rows) + [row for row in fuzzy_rows if row["id"] not in exact_ids]
                    fuzzy_used = True

        payload: dict[str, Any] = {
            "items": [
                _serialize_article_row(row, include_content=include_content)
                for row in rows
            ],
            "pagination": {
                "limit": limit,
                "offset": offset,
                "total": total,
                "has_more": offset + limit < total,
            },
        }
        if q:
            payload["fuzzy_used"] = fuzzy_used
            if fuzzy_used and total == 0:
                payload["fuzzy_only"] = True
        return JSONResponse(payload)
    finally:
        await database.release_db_connection(conn)


# --- Write endpoints (require the account-level write toggle; declared before
# --- the /articles/{article_id} routes so literal subpaths match first) ---


@router.post("/articles/mark-read")
async def mark_external_articles_read(
    request: Request, payload: ExternalArticlesMarkReadPayload
) -> JSONResponse:
    user = await _require_external_write_enabled(request)
    conn = await database.get_db_connection()
    try:
        # Only articles owned by this user are touched; unknown ids are ignored.
        article_rows = await conn.fetch(
            "SELECT id, link FROM articles WHERE user_id = $1 AND id = ANY($2)",
            user["id"],
            payload.article_ids,
        )
        for article in article_rows:
            await _upsert_user_article_state(
                conn,
                user_id=user["id"],
                article_id=article["id"],
                article_link=article["link"],
                is_read=True,
            )

        cache.invalidate_feeds_cache(user["id"])

        return JSONResponse({"success": True, "marked": len(article_rows)})
    finally:
        await database.release_db_connection(conn)


@router.post("/articles/{article_id}/star")
async def star_external_article(
    article_id: int,
    request: Request,
    payload: ExternalArticleStarPayload | None = None,
) -> JSONResponse:
    user = await _require_external_write_enabled(request)
    starred = (payload or ExternalArticleStarPayload()).starred
    conn = await database.get_db_connection()
    try:
        article = await conn.fetchrow(
            "SELECT id, link FROM articles WHERE user_id = $1 AND id = $2",
            user["id"],
            article_id,
        )
        if not article:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Article not found")

        await _upsert_user_article_state(
            conn,
            user_id=user["id"],
            article_id=article["id"],
            article_link=article["link"],
            is_saved=starred,
        )

        cache.invalidate_feeds_cache(user["id"])

        return JSONResponse(
            {"success": True, "article_id": article["id"], "starred": starred}
        )
    finally:
        await database.release_db_connection(conn)


@router.get("/articles/{article_id}")
async def get_external_article(article_id: int, request: Request) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    conn = await database.get_db_connection()
    try:
        row = await _get_article_row(conn, user["id"], article_id, include_content=True)
        if not row:
            raise HTTPException(status_code=404, detail="Article not found")
        return JSONResponse({"item": _serialize_article_row(row, include_content=True)})
    finally:
        await database.release_db_connection(conn)


@router.post("/articles/{article_id}/extract")
async def extract_external_article_content(
    article_id: int,
    request: Request,
    payload: ExternalArticleExtractPayload | None = None,
) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    request_payload = payload or ExternalArticleExtractPayload()
    conn = await database.get_db_connection()
    try:
        row = await _get_article_row(conn, user["id"], article_id, include_content=True)
        if not row:
            raise HTTPException(status_code=404, detail="Article not found")

        existing_content = row["content"]
        cached = _has_full_content(existing_content)
        extraction_performed = False

        if request_payload.force_refresh or not cached:
            extracted_content = await extract_article_content_with_readability(row["link"])
            extraction_performed = True
            if not _has_full_content(extracted_content):
                raise HTTPException(
                    status_code=422,
                    detail="Full article content could not be extracted for this article",
                )

            normalized_content = convert_links_to_embeds(extracted_content)
            await conn.execute(
                "UPDATE articles SET content = $1 WHERE id = $2 AND user_id = $3",
                normalized_content,
                article_id,
                user["id"],
            )
            row = await _get_article_row(conn, user["id"], article_id, include_content=True)
            cached = False

        return JSONResponse(
            {
                "item": _serialize_article_row(row, include_content=True),
                "extraction": {
                    "performed": extraction_performed,
                    "cached": cached and not request_payload.force_refresh,
                    "force_refresh": request_payload.force_refresh,
                },
            }
        )
    finally:
        await database.release_db_connection(conn)


# --- Personal intelligence (AI summaries, trending, for-you, updates,
# --- notifications) ---


@router.post("/articles/{article_id}/summarize")
async def summarize_external_article(article_id: int, request: Request) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    try:
        result = await summarize_article_for_user(user["id"], article_id=article_id)
    except SummaryGenerationError:
        return JSONResponse({"error": "Failed to generate summary"}, status_code=500)
    if result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Article not found")
    result["article_id"] = article_id
    return JSONResponse(result)


@router.get("/trending")
async def list_external_trending(
    request: Request,
    category: str | None = Query(default=None),
    limit: int = Query(default=12, ge=1, le=50),
) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    conn = await database.get_db_connection()
    try:
        items = await trending.get_trending(
            conn, user["id"], (category or "").strip() or None, limit
        )
        return JSONResponse({"items": items})
    finally:
        await database.release_db_connection(conn)


@router.get("/for-you")
async def list_external_for_you(
    request: Request,
    category: str | None = Query(default=None),
    feed_url: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    conn = await database.get_db_connection()
    try:
        ranked = (
            await ranking.compute_for_you(
                conn,
                user["id"],
                category=(category or "").strip() or None,
                feed_url=feed_url,
            )
        )[:limit]
        if not ranked:
            return JSONResponse({"items": []})

        ranked_ids = [article_id for article_id, _score, _reasons in ranked]
        query_parts = _article_query_header(include_content=False)
        params: list[Any] = [user["id"], ranked_ids]
        query_parts.append(f"AND a.id = ANY(${len(params)})")
        rows = await conn.fetch("\n".join(query_parts), *params)
        rows_by_id = {row["id"]: row for row in rows}

        # Preserve compute_for_you's ranking order, attaching score/reasons.
        items = []
        for article_id, score, reasons in ranked:
            row = rows_by_id.get(article_id)
            if row is None:
                continue
            item = _serialize_article_row(row)
            item["score"] = float(score)
            item["reasons"] = list(reasons or [])
            items.append(item)
        return JSONResponse({"items": items})
    finally:
        await database.release_db_connection(conn)


@router.get("/updates")
async def get_external_updates(
    request: Request,
    since: str = Query(..., description="ISO 8601 timestamp to check for new articles since"),
) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    since_dt = _parse_since(since)
    if since_dt is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid ISO 8601 timestamp",
        )
    conn = await database.get_db_connection()
    try:
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM articles WHERE user_id = $1 AND published_datetime > $2",
            user["id"],
            since_dt,
        )
        category_rows = await conn.fetch(
            """
            SELECT category, COUNT(*) as count
            FROM articles
            WHERE user_id = $1 AND published_datetime > $2
            GROUP BY category
            ORDER BY category
            """,
            user["id"],
            since_dt,
        )
        by_category = {row["category"]: row["count"] for row in category_rows}
        return JSONResponse(
            {
                "total": total,
                "by_category": by_category,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
    finally:
        await database.release_db_connection(conn)


@router.get("/notifications")
async def list_external_notifications(
    request: Request,
    limit: int = Query(default=40, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    unread_only: bool = Query(default=False),
) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    conn = await database.get_db_connection()
    try:
        where_parts = ["user_id = $1"]
        if unread_only:
            where_parts.append("is_read = false")
        where_clause = " AND ".join(where_parts)

        rows = await conn.fetch(
            f"""
            SELECT id, kind, channel, title, body, link, article_id, is_read, sent_at
            FROM user_notifications
            WHERE {where_clause}
            ORDER BY sent_at DESC, id DESC
            LIMIT $2 OFFSET $3
            """,
            user["id"],
            limit,
            offset,
        )
        total = await conn.fetchval(
            f"SELECT COUNT(*) FROM user_notifications WHERE {where_clause}",
            user["id"],
        )
        return JSONResponse(
            {
                "items": [
                    {
                        "id": row["id"],
                        "kind": row["kind"],
                        "channel": row["channel"],
                        "title": row["title"],
                        "body": row["body"],
                        "link": row["link"],
                        "article_id": row["article_id"],
                        "is_read": bool(row["is_read"]),
                        "sent_at": row["sent_at"].isoformat() if row["sent_at"] else None,
                    }
                    for row in rows
                ],
                "pagination": {
                    "limit": limit,
                    "offset": offset,
                    "total": total,
                    "has_more": offset + limit < total,
                },
            }
        )
    finally:
        await database.release_db_connection(conn)


@router.get("/stream")
async def stream_external_events(
    request: Request,
    category: str | None = Query(default=None),
    feed_url: str | None = Query(default=None),
    since: str | None = Query(default=None),
    include_notifications: bool = Query(default=True),
) -> StreamingResponse:
    user = await _require_external_api_enabled(request, require_sse=True)
    since_dt = _parse_since(since)
    last_event_id = request.headers.get("last-event-id") or request.query_params.get("last_event_id")
    article_cursor, notification_cursor = _parse_stream_cursor(last_event_id)

    async def event_generator():
        nonlocal article_cursor, notification_cursor
        loop = asyncio.get_running_loop()
        last_heartbeat_at = loop.time()
        next_revalidation_at = last_heartbeat_at
        ready_cursor = _format_stream_cursor(article_cursor, notification_cursor)
        yield _format_sse(
            "ready",
            {
                "connected_at": datetime.now(timezone.utc).isoformat(),
                "article_cursor": article_cursor,
                "notification_cursor": notification_cursor,
            },
            ready_cursor,
        )

        while True:
            if await request.is_disconnected():
                break

            now = loop.time()
            if now >= next_revalidation_at:
                current_user = await authenticate_request(
                    request, touch_api_token_last_used=False
                )
                if not current_user or current_user["id"] != user["id"]:
                    yield _format_sse(
                        "stream.closed",
                        {"reason": "authentication_expired"},
                        _format_stream_cursor(article_cursor, notification_cursor),
                    )
                    break
                next_revalidation_at = now + STREAM_HEARTBEAT_SECONDS

            conn = await database.get_db_connection()
            try:
                stream_settings = await _get_external_api_settings(conn, user["id"])
                if not stream_settings["enabled"] or not stream_settings["sse_enabled"]:
                    yield _format_sse(
                        "stream.closed",
                        {"reason": "stream_disabled"},
                        _format_stream_cursor(article_cursor, notification_cursor),
                    )
                    break

                article_rows = await _fetch_stream_articles(
                    conn,
                    user["id"],
                    article_cursor,
                    category=category,
                    feed_url=feed_url,
                    since=since_dt,
                )
                notification_rows = (
                    await _fetch_stream_notifications(
                        conn,
                        user["id"],
                        notification_cursor,
                        category=category,
                        feed_url=feed_url,
                        since=since_dt,
                    )
                    if include_notifications
                    else []
                )
            finally:
                await database.release_db_connection(conn)

            emitted = False

            for row in article_rows:
                article_cursor = max(article_cursor, int(row["id"]))
                emitted = True
                yield _format_sse(
                    "article.created",
                    _serialize_article_row(row, include_content=False),
                    _format_stream_cursor(article_cursor, notification_cursor),
                )

            for row in notification_rows:
                notification_cursor = max(notification_cursor, int(row["id"]))
                emitted = True
                yield _format_sse(
                    "notification.created",
                    _serialize_notification_row(row),
                    _format_stream_cursor(article_cursor, notification_cursor),
                )

            if not emitted and now - last_heartbeat_at >= STREAM_HEARTBEAT_SECONDS:
                last_heartbeat_at = now
                yield _format_sse(
                    "heartbeat",
                    {
                        "connected": True,
                        "server_time": datetime.now(timezone.utc).isoformat(),
                    },
                    _format_stream_cursor(article_cursor, notification_cursor),
                )

            await asyncio.sleep(STREAM_POLL_INTERVAL_SECONDS)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# --- Saved searches (named rule queries; same grammar as rule filters) ---


@router.get("/saved-searches")
async def list_external_saved_searches(request: Request) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    from backend.main import _saved_search_unread_count

    conn = await database.get_db_connection()
    try:
        rows = await conn.fetch(
            "SELECT id, name, query_text, query_dsl FROM saved_searches WHERE user_id = $1 ORDER BY created_at",
            user["id"],
        )
        pg_available = await database.pg_search_available()
        items = []
        for row in rows:
            unread = await _saved_search_unread_count(
                conn, user["id"], row["query_dsl"], row["query_text"], pg_available
            )
            items.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "query_text": row["query_text"],
                    "unread_count": unread,
                }
            )
        return JSONResponse({"items": items})
    finally:
        await database.release_db_connection(conn)


@router.post("/saved-searches")
async def create_external_saved_search(request: Request) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    from backend.filter_rules import RuleSyntaxError, compile_rule
    from backend.main import SAVED_SEARCH_LIMIT

    body = await request.json()
    name = str(body.get("name", "")).strip()
    query_text = str(body.get("query_text", "")).strip()
    if not name or not query_text:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Name and query are required")
    if len(name) > 100:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Name must be 100 characters or fewer")
    try:
        query_dsl = compile_rule(query_text).dsl
    except RuleSyntaxError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))

    conn = await database.get_db_connection()
    try:
        count = await conn.fetchval(
            "SELECT count(*) FROM saved_searches WHERE user_id = $1", user["id"]
        )
        if count >= SAVED_SEARCH_LIMIT:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Saved search limit of {SAVED_SEARCH_LIMIT} reached",
            )
        try:
            row = await conn.fetchrow(
                """
                INSERT INTO saved_searches (user_id, name, query_text, query_dsl)
                VALUES ($1, $2, $3, $4)
                RETURNING id
                """,
                user["id"],
                name,
                query_text,
                query_dsl,
            )
        except asyncpg.UniqueViolationError:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "A saved search with this name already exists"
            )
        return JSONResponse(
            {"id": row["id"], "name": name, "query_text": query_text, "unread_count": 0}
        )
    finally:
        await database.release_db_connection(conn)


@router.put("/saved-searches/{search_id}")
async def update_external_saved_search(search_id: int, request: Request) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    from backend.filter_rules import RuleSyntaxError, compile_rule

    body = await request.json()
    name = str(body.get("name", "")).strip()
    query_text = str(body.get("query_text", "")).strip()
    if not name or not query_text:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Name and query are required")
    if len(name) > 100:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Name must be 100 characters or fewer")
    try:
        query_dsl = compile_rule(query_text).dsl
    except RuleSyntaxError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))

    conn = await database.get_db_connection()
    try:
        try:
            row = await conn.fetchrow(
                """
                UPDATE saved_searches
                SET name = $1, query_text = $2, query_dsl = $3
                WHERE id = $4 AND user_id = $5
                RETURNING id
                """,
                name,
                query_text,
                query_dsl,
                search_id,
                user["id"],
            )
        except asyncpg.UniqueViolationError:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "A saved search with this name already exists"
            )
        if not row:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Saved search not found")
        return JSONResponse({"id": row["id"], "name": name, "query_text": query_text})
    finally:
        await database.release_db_connection(conn)


@router.delete("/saved-searches/{search_id}")
async def delete_external_saved_search(search_id: int, request: Request) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    conn = await database.get_db_connection()
    try:
        row = await conn.fetchrow(
            "DELETE FROM saved_searches WHERE id = $1 AND user_id = $2 RETURNING id",
            search_id,
            user["id"],
        )
        if not row:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Saved search not found")
        return JSONResponse({"deleted": row["id"]})
    finally:
        await database.release_db_connection(conn)


# --- Feed discovery (same normalized response as /api/discovery/search) ---


@router.get("/discovery")
async def discover_external_feeds(
    request: Request,
    query: str = Query(..., min_length=1, max_length=500),
    mode: str = Query("smart"),
    preview_limit: int = Query(4, ge=1, le=20),
) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    try:
        normalized_response = await discovery.run_discovery_search(
            query, mode, preview_limit=preview_limit
        )
    except discovery.DiscoveryQueryError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    except discovery.DiscoveryServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    logger.info(
        "[FeedDiscovery] external user_id=%s mode=%s query=%s feeds=%s",
        user["id"],
        normalized_response.get("mode"),
        query.strip()[:120],
        len(normalized_response.get("feeds") or []),
    )
    return JSONResponse(normalized_response)


# --- Feed management (writes; gated by the account-level write toggle) ---


@router.post("/feeds")
async def create_external_feed(
    request: Request, payload: ExternalFeedCreatePayload
) -> JSONResponse:
    user = await _require_external_write_enabled(request)
    polling_interval = 60
    if payload.polling_interval_hours is not None:
        polling_interval = max(1, int(round(payload.polling_interval_hours * 60)))

    conn = await database.get_db_connection()
    try:
        feed_info = await feed_service.add_feed_for_user(
            conn,
            user["id"],
            url=payload.url,
            category_name=payload.category,
            name=payload.name or "",
            polling_interval=polling_interval,
            fetch_full_content=payload.fetch_full_content,
        )
    except FeedValidationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    finally:
        await database.release_db_connection(conn)

    feed = {
        "id": feed_info["feed_id"],
        "name": feed_info["feed_name"],
        "url": feed_info["url"],
        "category": feed_info["category"],
        "category_id": feed_info["category_id"],
        "polling_interval": polling_interval,
        "fetch_full_content": payload.fetch_full_content,
    }

    # Synchronous initial import via the same shared flow as /api/add-feed.
    try:
        fetch_result = await feed_service.run_initial_feed_fetch(
            feed_info, user["id"]
        )
    except Exception as exc:
        logger.exception(
            "External feed initial fetch failed for user %s: %s", user["id"], exc
        )
        cache.invalidate_feeds_cache(user["id"])
        return JSONResponse(
            {
                "error": f"Feed added but initial fetch failed: {exc}",
                "feed": feed,
                "feed_id": feed["id"],
            },
            status_code=422,
        )

    cache.invalidate_feeds_cache(user["id"])

    if fetch_result["fetch_blocked"]:
        message = "Feed added but initial fetch was blocked"
    else:
        message = f"Feed added successfully with {fetch_result['articles_added']} articles"
    return JSONResponse(
        {
            "message": message,
            "feed": feed,
            "feed_id": feed["id"],
            "articles_added": fetch_result["articles_added"],
            "fetch_blocked": fetch_result["fetch_blocked"],
        }
    )


@router.put("/feeds/{feed_id}")
async def update_external_feed(
    feed_id: int, request: Request, payload: ExternalFeedUpdatePayload
) -> JSONResponse:
    user = await _require_external_write_enabled(request)
    fields: dict[str, Any] = {}
    if payload.name is not None:
        fields["name"] = payload.name
    if payload.category_id is not None:
        fields["category_id"] = payload.category_id
    if payload.polling_interval is not None:
        fields["polling_interval"] = payload.polling_interval
    if payload.fetch_full_content is not None:
        fields["fetch_full_content"] = payload.fetch_full_content
    is_active = payload.isActive if payload.isActive is not None else payload.is_active
    if is_active is not None:
        fields["is_active"] = is_active

    if payload.category is not None:
        if payload.category_id is not None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Provide category or category_id, not both"
            )
        if not payload.category.strip():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Category name is required")

    conn = await database.get_db_connection()
    try:
        if payload.category is not None:
            if not await feed_service.get_user_feed_by_id(conn, user["id"], feed_id):
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Feed not found")
            category_row = await feed_service.get_or_create_user_category(
                conn, user["id"], feed_service.clean_category_name(payload.category)
            )
            fields["category_id"] = category_row["id"]
        updated = await feed_service.update_feed_fields_for_user(
            conn, user["id"], feed_id, fields
        )
    except FeedValidationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    finally:
        await database.release_db_connection(conn)

    if not updated:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Feed not found")

    cache.invalidate_feeds_cache(user["id"])
    return JSONResponse({"success": True, "feed_id": feed_id})


@router.delete("/feeds/{feed_id}")
async def delete_external_feed(feed_id: int, request: Request) -> JSONResponse:
    user = await _require_external_write_enabled(request)
    conn = await database.get_db_connection()
    try:
        deleted = await feed_service.delete_feed_for_user(conn, user["id"], feed_id)
    finally:
        await database.release_db_connection(conn)

    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Feed not found")

    cache.invalidate_feeds_cache(user["id"])
    return JSONResponse({"success": True, "deleted": feed_id})


@router.post("/feeds/{feed_id}/mark-all-read")
async def mark_external_feed_read(feed_id: int, request: Request) -> JSONResponse:
    user = await _require_external_write_enabled(request)
    conn = await database.get_db_connection()
    try:
        feed = await conn.fetchrow(
            "SELECT id FROM feeds WHERE id = $1 AND user_id = $2",
            feed_id,
            user["id"],
        )
        if not feed:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Feed not found")

        marked = await feed_service.mark_feed_articles_read_for_user(
            conn, user["id"], feed_id
        )
    finally:
        await database.release_db_connection(conn)

    cache.invalidate_feeds_cache(user["id"])
    return JSONResponse({"success": True, "feed_id": feed_id, "marked": marked})


# --- Agent-friendly category + bulk feed management ---
# Dry-run previews need only the enabled API; real changes need write access.


@router.post("/categories")
async def create_external_category(
    request: Request, payload: ExternalCategoryPayload
) -> JSONResponse:
    user = await _require_gate(request, dry_run=payload.dry_run)
    conn = await database.get_db_connection()
    try:
        name = feed_service.clean_category_name(payload.name)
        existing = await conn.fetchrow(
            "SELECT id, name, priority FROM categories WHERE user_id = $1 AND LOWER(name) = LOWER($2)",
            user["id"],
            name,
        )
        if existing:
            row, created = existing, False
        elif payload.dry_run:
            row, created = {"id": None, "name": name, "priority": None}, True
        else:
            row = await feed_service.get_or_create_user_category(conn, user["id"], name)
            created = True
    except FeedValidationError as exc:
        raise _validation_http_error(exc)
    finally:
        await database.release_db_connection(conn)

    if created and not payload.dry_run:
        cache.invalidate_feeds_cache(user["id"])
    return JSONResponse(
        {
            "dry_run": payload.dry_run,
            "created": created,
            "category": {"id": row["id"], "name": row["name"], "priority": row["priority"]},
        }
    )


@router.put("/categories/{category_id}")
async def rename_external_category(
    category_id: int, request: Request, payload: ExternalCategoryPayload
) -> JSONResponse:
    user = await _require_gate(request, dry_run=payload.dry_run)
    conn = await database.get_db_connection()
    try:
        if payload.dry_run:
            name = feed_service.clean_category_name(payload.name)
            row = await feed_service.get_user_category_by_id(conn, user["id"], category_id)
            if not row:
                raise ResourceNotFoundError("Category not found")
            clash = await conn.fetchval(
                "SELECT id FROM categories WHERE user_id = $1 AND LOWER(name) = LOWER($2) AND id != $3",
                user["id"], name, category_id,
            )
            if clash:
                raise FeedValidationError("A category with this name already exists")
            result = {"id": category_id, "old_name": row["name"], "name": name,
                      "changed": row["name"] != name}
        else:
            result = await feed_service.rename_category_for_user(
                conn, user["id"], category_id, payload.name
            )
    except FeedValidationError as exc:
        raise _validation_http_error(exc)
    finally:
        await database.release_db_connection(conn)

    if result["changed"] and not payload.dry_run:
        cache.invalidate_feeds_cache(user["id"])
    return JSONResponse({"dry_run": payload.dry_run, "category": result})


@router.delete("/categories/{category_id}")
async def remove_external_empty_category(category_id: int, request: Request) -> JSONResponse:
    """Removes a category only when it has no feeds/articles/schedules (409 otherwise)."""
    user = await _require_external_write_enabled(request)
    conn = await database.get_db_connection()
    try:
        removed = await feed_service.remove_empty_category_for_user(conn, user["id"], category_id)
    except FeedValidationError as exc:
        raise _validation_http_error(exc)
    finally:
        await database.release_db_connection(conn)

    cache.invalidate_feeds_cache(user["id"])
    return JSONResponse({"success": True, "removed": removed})


@router.post("/feeds/bulk-add")
async def bulk_add_external_feeds(
    request: Request, payload: ExternalBulkAddPayload
) -> JSONResponse:
    user = await _require_gate(request, dry_run=payload.dry_run)
    items = []
    for feed in payload.feeds:
        item = feed.model_dump()
        hours = item.pop("polling_interval_hours")
        item["polling_interval"] = max(1, int(round(hours * 60))) if hours else 60
        items.append(item)

    conn = await database.get_db_connection()
    try:
        results = await feed_management.bulk_add_feeds(
            conn, user["id"], items,
            default_category=payload.default_category, dry_run=payload.dry_run,
        )
    except FeedValidationError as exc:
        raise _validation_http_error(exc)
    finally:
        await database.release_db_connection(conn)

    if not payload.dry_run:
        # Connection released first: initial imports use their own connections.
        await feed_management.fetch_added_feeds(results, user["id"])
        cache.invalidate_feeds_cache(user["id"])
    return JSONResponse(
        {"dry_run": payload.dry_run, "summary": feed_management.summarize(results), "results": results}
    )


@router.post("/feeds/bulk-categorize")
async def bulk_categorize_external_feeds(
    request: Request, payload: ExternalBulkCategorizePayload
) -> JSONResponse:
    user = await _require_gate(request, dry_run=payload.dry_run)
    conn = await database.get_db_connection()
    try:
        results = await feed_management.bulk_categorize_feeds(
            conn, user["id"], [a.model_dump() for a in payload.assignments],
            dry_run=payload.dry_run,
        )
    except FeedValidationError as exc:
        raise _validation_http_error(exc)
    finally:
        await database.release_db_connection(conn)

    if not payload.dry_run:
        cache.invalidate_feeds_cache(user["id"])
    return JSONResponse(
        {"dry_run": payload.dry_run, "summary": feed_management.summarize(results), "results": results}
    )


@router.post("/feeds/bulk-status")
async def bulk_set_external_feeds_status(
    request: Request, payload: ExternalBulkStatusPayload
) -> JSONResponse:
    user = await _require_gate(request, dry_run=payload.dry_run)
    conn = await database.get_db_connection()
    try:
        results = await feed_management.bulk_set_feeds_active(
            conn, user["id"], payload.feed_ids, payload.is_active, dry_run=payload.dry_run
        )
    except FeedValidationError as exc:
        raise _validation_http_error(exc)
    finally:
        await database.release_db_connection(conn)

    if not payload.dry_run:
        cache.invalidate_feeds_cache(user["id"])
    return JSONResponse(
        {"dry_run": payload.dry_run, "summary": feed_management.summarize(results), "results": results}
    )


# --- Filters (statistics are reads; CRUD writes are gated) ---
# Literal subpaths (statistics/all) are declared before the /{filter_id}
# routes so they are not captured by the int path parameter.


@router.get("/filters")
async def list_external_filters(
    request: Request,
    category_id: int | None = Query(default=None),
    feed_id: int | None = Query(default=None),
) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    conn = await database.get_db_connection()
    try:
        sql = """
            SELECT f.id, f.name, f.category_id, c.name as category_name,
                   f.feed_id, fd.name as feed_name, f.mode,
                   f.filter_type, f.filter_value, f.auto_star, f.auto_notify,
                   f.enabled, f.created_at,
                   COUNT(DISTINCT afm.article_id) AS match_count
            FROM article_filters f
            LEFT JOIN categories c ON f.category_id = c.id
            LEFT JOIN feeds fd ON f.feed_id = fd.id
            LEFT JOIN article_filter_matches afm ON afm.filter_id = f.id
            WHERE f.user_id = $1
        """
        params: list[Any] = [user["id"]]
        if category_id is not None:
            params.append(category_id)
            sql += f" AND (f.category_id = ${len(params)} OR f.category_id IS NULL)"
        if feed_id is not None:
            params.append(feed_id)
            sql += f" AND f.feed_id = ${len(params)}"
        sql += " GROUP BY f.id, c.name, fd.name ORDER BY f.created_at DESC"

        rows = await conn.fetch(sql, *params)
        return JSONResponse(
            {
                "items": [
                    {
                        "id": row["id"],
                        "name": row["name"],
                        "category_id": row["category_id"],
                        "category_name": row["category_name"],
                        "feed_id": row["feed_id"],
                        "feed_name": row["feed_name"],
                        "mode": row["mode"],
                        "filter_type": row["filter_type"],
                        "filter_value": row["filter_value"],
                        "auto_star": row["auto_star"],
                        "auto_notify": row["auto_notify"],
                        "enabled": row["enabled"],
                        "created_at": row["created_at"].isoformat()
                        if row["created_at"]
                        else None,
                        "match_count": row["match_count"],
                    }
                    for row in rows
                ]
            }
        )
    finally:
        await database.release_db_connection(conn)


@router.post("/filters")
async def create_external_filter(
    request: Request, payload: ExternalFilterPayload
) -> JSONResponse:
    user = await _require_external_write_enabled(request)
    conn = await database.get_db_connection()
    try:
        filter_id = await filter_service.create_filter_for_user(
            conn,
            user["id"],
            name=payload.name,
            filter_type=payload.filter_type or "keyword",
            filter_value=payload.filter_value,
            mode=payload.mode or "mute",
            category_id=payload.category_id,
            feed_id=payload.feed_id,
            auto_star=payload.auto_star,
            auto_notify=payload.auto_notify,
            enabled=payload.enabled,
        )
    except FilterScopeError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except FilterValidationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    finally:
        await database.release_db_connection(conn)

    return JSONResponse(
        {"message": "Filter created successfully", "filter_id": filter_id}
    )


@router.get("/filters/statistics/all")
async def get_external_filters_statistics(
    request: Request,
    category_id: int | None = Query(default=None),
    days: int = Query(default=30, ge=1, le=365),
) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    from backend import keyword_filter

    conn = await database.get_db_connection()
    try:
        stats = await keyword_filter.get_filter_statistics(
            conn, user["id"], category_id, days
        )
    finally:
        await database.release_db_connection(conn)

    return JSONResponse(
        {
            "items": stats["filters"],
            "total_filters": stats["total_filters"],
            "days": stats["days"],
        }
    )


@router.get("/filters/{filter_id}/statistics")
async def get_external_filter_statistics(
    filter_id: int, request: Request, days: int = Query(default=30, ge=1, le=365)
) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    from backend import keyword_filter

    conn = await database.get_db_connection()
    try:
        stats = await keyword_filter.get_filter_statistics(conn, user["id"], None, days)
    finally:
        await database.release_db_connection(conn)

    entry = next(
        (item for item in stats["filters"] if item.get("id") == filter_id), None
    )
    if entry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Filter not found")
    return JSONResponse(entry)


@router.put("/filters/{filter_id}")
async def update_external_filter(
    filter_id: int, request: Request, payload: ExternalFilterPayload
) -> JSONResponse:
    user = await _require_external_write_enabled(request)
    conn = await database.get_db_connection()
    try:
        updated = await filter_service.update_filter_for_user(
            conn,
            user["id"],
            filter_id,
            name=payload.name,
            filter_value=payload.filter_value,
            auto_star=payload.auto_star,
            auto_notify=payload.auto_notify,
            enabled=payload.enabled,
            filter_type=payload.filter_type,
            mode=payload.mode,
            feed_id=payload.feed_id,
            feed_id_present="feed_id" in payload.model_fields_set,
        )
    except FilterScopeError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except FilterValidationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    finally:
        await database.release_db_connection(conn)

    if not updated:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Filter not found")
    return JSONResponse({"message": "Filter updated successfully"})


@router.delete("/filters/{filter_id}")
async def delete_external_filter(filter_id: int, request: Request) -> JSONResponse:
    user = await _require_external_write_enabled(request)
    conn = await database.get_db_connection()
    try:
        deleted = await filter_service.delete_filter_for_user(
            conn, user["id"], filter_id
        )
    finally:
        await database.release_db_connection(conn)

    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Filter not found")
    return JSONResponse({"success": True, "deleted": filter_id})


# --- Reports (files/schedules listing are reads; schedule writes gated) ---


@router.get("/reports/files")
async def list_external_report_files(request: Request) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    from backend import reports

    return JSONResponse({"items": reports.list_user_report_files(user["id"])})


@router.get("/reports/files/{filename}/content")
async def get_external_report_file_content(
    filename: str, request: Request
) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    from backend import reports

    try:
        content = reports.read_report_content(user["id"], filename)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    if content is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Report file not found")
    return JSONResponse({"filename": filename, "content": content})


@router.get("/reports/schedules")
async def list_external_report_schedules(request: Request) -> JSONResponse:
    user = await _require_external_api_enabled(request)
    conn = await database.get_db_connection()
    try:
        rows = await conn.fetch(
            """
            SELECT id, category, schedule_type, schedule_hour, schedule_minute, enabled, created_at, updated_at
            FROM report_schedules
            WHERE user_id = $1
            ORDER BY category, schedule_type
            """,
            user["id"],
        )
        return JSONResponse(
            {
                "items": [
                    {
                        "id": row["id"],
                        "category": row["category"],
                        "schedule_type": row["schedule_type"],
                        "schedule_hour": row["schedule_hour"],
                        "schedule_minute": row["schedule_minute"],
                        "enabled": row["enabled"],
                        "created_at": row["created_at"].isoformat()
                        if row["created_at"]
                        else None,
                        "updated_at": row["updated_at"].isoformat()
                        if row["updated_at"]
                        else None,
                    }
                    for row in rows
                ]
            }
        )
    finally:
        await database.release_db_connection(conn)


async def _reload_report_schedules() -> None:
    from backend import reports

    if reports._scheduler:
        await reports.load_and_schedule_reports(reports._scheduler)


@router.post("/reports/schedules")
async def create_external_report_schedule(
    request: Request, payload: ExternalReportSchedulePayload
) -> JSONResponse:
    user = await _require_external_write_enabled(request)
    conn = await database.get_db_connection()
    try:
        category_row = await conn.fetchrow(
            "SELECT id, name FROM categories WHERE user_id = $1 AND name = $2",
            user["id"],
            payload.category,
        )
        if not category_row:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Category '{payload.category}' does not exist",
            )

        existing = await conn.fetchval(
            "SELECT id FROM report_schedules WHERE user_id = $1 AND category_id = $2 AND schedule_type = $3",
            user["id"],
            category_row["id"],
            payload.schedule_type,
        )
        if existing:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Schedule already exists for {payload.category} ({payload.schedule_type})",
            )

        schedule_id = await conn.fetchval(
            """
            INSERT INTO report_schedules (user_id, category_id, category, schedule_type, schedule_hour, schedule_minute, enabled)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            RETURNING id
            """,
            user["id"],
            category_row["id"],
            category_row["name"],
            payload.schedule_type,
            payload.schedule_hour,
            payload.schedule_minute,
            payload.enabled,
        )
    finally:
        await database.release_db_connection(conn)

    await _reload_report_schedules()

    return JSONResponse(
        {
            "message": "Schedule created successfully",
            "id": schedule_id,
            "category": payload.category,
            "schedule_type": payload.schedule_type,
            "schedule_hour": payload.schedule_hour,
            "schedule_minute": payload.schedule_minute,
            "enabled": payload.enabled,
        }
    )


@router.put("/reports/schedules/{schedule_id}")
async def update_external_report_schedule(
    schedule_id: int, request: Request, payload: ExternalReportSchedulePayload
) -> JSONResponse:
    user = await _require_external_write_enabled(request)
    conn = await database.get_db_connection()
    try:
        category_row = await conn.fetchrow(
            "SELECT id, name FROM categories WHERE user_id = $1 AND name = $2",
            user["id"],
            payload.category,
        )
        if not category_row:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Category '{payload.category}' does not exist",
            )

        exists = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM report_schedules WHERE id = $1 AND user_id = $2)",
            schedule_id,
            user["id"],
        )
        if not exists:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Schedule not found")

        await conn.execute(
            """
            UPDATE report_schedules
            SET category_id = $1, category = $2, schedule_type = $3, schedule_hour = $4, schedule_minute = $5, enabled = $6, updated_at = NOW()
            WHERE id = $7 AND user_id = $8
            """,
            category_row["id"],
            category_row["name"],
            payload.schedule_type,
            payload.schedule_hour,
            payload.schedule_minute,
            payload.enabled,
            schedule_id,
            user["id"],
        )
    finally:
        await database.release_db_connection(conn)

    await _reload_report_schedules()

    return JSONResponse(
        {"message": "Schedule updated successfully", "id": schedule_id}
    )


@router.delete("/reports/schedules/{schedule_id}")
async def delete_external_report_schedule(
    schedule_id: int, request: Request
) -> JSONResponse:
    user = await _require_external_write_enabled(request)
    conn = await database.get_db_connection()
    try:
        result = await conn.execute(
            "DELETE FROM report_schedules WHERE id = $1 AND user_id = $2",
            schedule_id,
            user["id"],
        )
    finally:
        await database.release_db_connection(conn)

    if result == "DELETE 0":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Schedule not found")

    await _reload_report_schedules()

    return JSONResponse({"success": True, "deleted": schedule_id})
