"""Tags and notes on articles."""

import logging

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from backend import database
from backend.auth import require_request_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/library", tags=["library"])

MAX_TAGS_PER_ARTICLE = 20
MAX_TAG_LENGTH = 50
MAX_NOTE_LENGTH = 10000
# Namespace for the per-user advisory lock that serialises tag writes.
TAG_LOCK = 7_001


class ArticleLibraryUpdate(BaseModel):
    tags: list[str]
    note: str = ""


def _clean_tags(names: list[str]) -> list[str]:
    """Trim, drop blanks and case-insensitive duplicates, enforce limits."""
    seen: dict[str, str] = {}
    for raw in names:
        name = raw.strip()
        if not name:
            continue
        if len(name) > MAX_TAG_LENGTH or "\x00" in name:
            raise HTTPException(422, f"Tags can be at most {MAX_TAG_LENGTH} characters")
        seen.setdefault(name.lower(), name)
    if len(seen) > MAX_TAGS_PER_ARTICLE:
        raise HTTPException(422, f"At most {MAX_TAGS_PER_ARTICLE} tags per article")
    return list(seen.values())


async def _require_article(conn, user_id: int, article_id: int) -> None:
    # Bounded so that an out-of-range id is a 404, not a database error.
    if not 0 < article_id < 2**31 or not await conn.fetchval(
        "SELECT 1 FROM articles WHERE id = $1 AND user_id = $2", article_id, user_id
    ):
        raise HTTPException(404, "Article not found")


async def _article_entry(conn, user_id: int, article_id: int) -> dict:
    tags = await conn.fetch(
        "SELECT t.id, t.name FROM article_tags at JOIN tags t ON t.id = at.tag_id "
        "WHERE at.article_id = $1 AND t.user_id = $2 ORDER BY LOWER(t.name)",
        article_id,
        user_id,
    )
    note = await conn.fetchval(
        "SELECT body FROM article_notes WHERE user_id = $1 AND article_id = $2",
        user_id,
        article_id,
    )
    return {"tags": [dict(r) for r in tags], "note": note or ""}


@router.get("/tags")
async def list_tags(request: Request):
    user_id = require_request_user(request)["id"]
    conn = await database.get_db_connection()
    try:
        rows = await conn.fetch(
            "SELECT t.id, t.name, COUNT(at.article_id) AS count FROM tags t "
            "LEFT JOIN article_tags at ON at.tag_id = t.id WHERE t.user_id = $1 "
            "GROUP BY t.id ORDER BY LOWER(t.name)",
            user_id,
        )
        return {"tags": [dict(r) for r in rows]}
    finally:
        await database.release_db_connection(conn)


@router.delete("/tags/{tag_id}")
async def delete_tag(request: Request, tag_id: int):
    user_id = require_request_user(request)["id"]
    if not 0 < tag_id < 2**31:
        raise HTTPException(404, "Tag not found")
    conn = await database.get_db_connection()
    try:
        deleted = await conn.fetchval(
            "DELETE FROM tags WHERE id = $1 AND user_id = $2 RETURNING id", tag_id, user_id
        )
        if deleted is None:
            raise HTTPException(404, "Tag not found")
        return {"deleted": True}
    finally:
        await database.release_db_connection(conn)


@router.get("/articles/{article_id}")
async def get_article_entry(request: Request, article_id: int):
    user_id = require_request_user(request)["id"]
    conn = await database.get_db_connection()
    try:
        await _require_article(conn, user_id, article_id)
        return await _article_entry(conn, user_id, article_id)
    finally:
        await database.release_db_connection(conn)


@router.put("/articles/{article_id}")
async def put_article_entry(request: Request, article_id: int, body: ArticleLibraryUpdate):
    user_id = require_request_user(request)["id"]
    names = _clean_tags(body.tags)
    note = body.note
    if len(note) > MAX_NOTE_LENGTH or "\x00" in note:
        raise HTTPException(422, f"Notes can be at most {MAX_NOTE_LENGTH} characters")

    conn = await database.get_db_connection()
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1, $2)", TAG_LOCK, user_id)
            await _require_article(conn, user_id, article_id)
            old_ids = [
                r["tag_id"]
                for r in await conn.fetch(
                    "DELETE FROM article_tags at USING tags t WHERE at.tag_id = t.id "
                    "AND at.article_id = $1 AND t.user_id = $2 RETURNING at.tag_id",
                    article_id,
                    user_id,
                )
            ]
            for name in names:
                tag_id = await conn.fetchval(
                    "INSERT INTO tags (user_id, name) VALUES ($1, $2) "
                    "ON CONFLICT (user_id, LOWER(name)) DO UPDATE SET name = tags.name "
                    "RETURNING id",
                    user_id,
                    name,
                )
                await conn.execute(
                    "INSERT INTO article_tags (article_id, tag_id) VALUES ($1, $2) "
                    "ON CONFLICT DO NOTHING",
                    article_id,
                    tag_id,
                )
            await conn.execute(
                "DELETE FROM tags t WHERE t.id = ANY($1::int[]) AND t.user_id = $2 "
                "AND NOT EXISTS (SELECT 1 FROM article_tags at WHERE at.tag_id = t.id)",
                old_ids,
                user_id,
            )
            if note.strip():
                await conn.execute(
                    "INSERT INTO article_notes (user_id, article_id, body) VALUES ($1, $2, $3) "
                    "ON CONFLICT (user_id, article_id) DO UPDATE "
                    "SET body = EXCLUDED.body, updated_at = NOW()",
                    user_id,
                    article_id,
                    note,
                )
            else:
                await conn.execute(
                    "DELETE FROM article_notes WHERE user_id = $1 AND article_id = $2",
                    user_id,
                    article_id,
                )
            return await _article_entry(conn, user_id, article_id)
    finally:
        await database.release_db_connection(conn)


@router.get("/articles")
async def list_articles(
    request: Request,
    tag: str | None = Query(None, max_length=200),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, le=1_000_000),
):
    """Articles with the given tag, or (without one) every tagged or noted article."""
    user_id = require_request_user(request)["id"]
    args: list = [user_id, limit, offset]
    if tag and tag.strip():
        args.append(tag.strip().replace("\x00", ""))
        condition = (
            "EXISTS (SELECT 1 FROM article_tags at JOIN tags t ON t.id = at.tag_id "
            "WHERE at.article_id = a.id AND t.user_id = $1 AND LOWER(t.name) = LOWER($4))"
        )
    else:
        condition = (
            "(EXISTS (SELECT 1 FROM article_tags at JOIN tags t ON t.id = at.tag_id "
            "WHERE at.article_id = a.id AND t.user_id = $1) "
            "OR n.article_id IS NOT NULL)"
        )

    conn = await database.get_db_connection()
    try:
        rows = await conn.fetch(
            "SELECT a.id, a.title, a.link, a.source, a.description, a.thumbnail, "
            "a.published_datetime, a.category, COALESCE(uas.is_saved, false) AS starred, "
            "COALESCE((SELECT array_agg(t.name ORDER BY LOWER(t.name)) FROM article_tags at "
            "JOIN tags t ON t.id = at.tag_id WHERE at.article_id = a.id AND t.user_id = $1), "
            "'{}') AS tags, COALESCE(n.body, '') AS note "
            "FROM articles a "
            "LEFT JOIN article_notes n ON n.article_id = a.id AND n.user_id = $1 "
            "LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1 "
            f"WHERE a.user_id = $1 AND {condition} "
            "ORDER BY a.published_datetime DESC NULLS LAST, a.id DESC LIMIT $2 OFFSET $3",
            *args,
        )
        return {"items": [dict(r) for r in rows]}
    finally:
        await database.release_db_connection(conn)
