"""
Google Reader compatible API for mobile reader apps (the dialect FreshRSS speaks).

auth.py treats /api/greader/ as public, so every endpoint here authenticates
itself with a personal `nsy_` API token. Access follows the external API
settings: everything needs the external API enabled, writes also need
write_enabled.
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from starlette.datastructures import MultiDict

from backend import auth, cache, database, feed_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/greader", tags=["reader_api"])

API = "/reader/api/0"
STATE = "user/-/state/com.google/"
LABEL = "user/-/label/"
ITEM_PREFIX = "tag:google.com,2005:reader/item/"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SORT_TIME = "COALESCE(a.published_datetime, 'epoch'::timestamptz)"
# Apps sync with "newer than my last sync", which must not miss articles that
# were published earlier but only fetched since.
SEEN_TIME = f"COALESCE(a.ingested_at, {SORT_TIME})"
BASE_FROM = (
    "FROM articles a "
    'JOIN feeds f ON f.id = a.feed_id AND f.user_id = $1 AND f."isActive" = true '
    "LEFT JOIN categories c ON c.id = f.category_id AND c.user_id = $1 "
    "LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1 "
)


async def _params(request: Request) -> MultiDict:
    pairs = list(request.query_params.multi_items())
    if request.method == "POST":
        body = (await request.body()).decode("utf-8", "replace")
        pairs += parse_qsl(body, keep_blank_values=True)
    return MultiDict(pairs)


async def _check_access(user_id: int, write: bool) -> None:
    conn = await database.get_db_connection()
    try:
        row = await conn.fetchrow(
            "SELECT is_enabled, write_enabled FROM user_external_api_settings WHERE user_id = $1",
            user_id,
        )
    finally:
        await database.release_db_connection(conn)
    if not row or not row["is_enabled"]:
        raise HTTPException(403, "External API is disabled for this account")
    if write and not row["write_enabled"]:
        raise HTTPException(403, "External API write operations are disabled for this account")


async def _token_user(token: str) -> dict:
    user = None
    if token.startswith("nsy_"):
        user = await auth._authenticate_api_token(token)
    if not user:
        raise HTTPException(401, "Unauthorized", headers={"Google-Bad-Token": "true"})
    return user


async def reader(request: Request) -> dict:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    token = value.strip().removeprefix("auth=") if scheme.lower() == "googlelogin" else ""
    user = await _token_user(token)
    await _check_access(user["id"], write=False)
    return user


async def writer(user: dict = Depends(reader)) -> dict:
    await _check_access(user["id"], write=True)
    return user


@router.api_route("/accounts/ClientLogin", methods=["GET", "POST"])
async def client_login(request: Request):
    params = await _params(request)
    token = params.get("Passwd", "").strip()
    user = await _token_user(token)
    email = params.get("Email", "").strip().lower()
    if email not in (user["username"].lower(), user["email"].lower()):
        raise HTTPException(401, "Unauthorized")
    await _check_access(user["id"], write=False)
    return PlainTextResponse(f"SID={token}\nLSID={token}\nAuth={token}\n")


@router.get(API + "/token")
async def get_token(user: dict = Depends(reader)):
    # Writes are authorised by the header, which a cross-site form cannot set,
    # so the T token only has to exist for clients that ask for it.
    return PlainTextResponse(f"newsy-{user['id']}".ljust(57, "Z"))


@router.get(API + "/user-info")
async def user_info(user: dict = Depends(reader)):
    uid = str(user["id"])
    return {"userId": uid, "userProfileId": uid, "userName": user["username"], "userEmail": user["email"]}


async def _fetch(sql: str, *args):
    conn = await database.get_db_connection()
    try:
        return await conn.fetch(sql, *args)
    finally:
        await database.release_db_connection(conn)


@router.get(API + "/subscription/list")
async def subscription_list(user: dict = Depends(reader)):
    rows = await _fetch(
        "SELECT f.id, f.name, f.url, c.name AS category FROM feeds f "
        "LEFT JOIN categories c ON c.id = f.category_id AND c.user_id = $1 "
        'WHERE f.user_id = $1 AND f."isActive" = true ORDER BY c.priority, f.display_order, f.id',
        user["id"],
    )
    return {"subscriptions": [
        {
            "id": f"feed/{r['id']}",
            "title": r["name"],
            "categories": [{"id": LABEL + r["category"], "label": r["category"]}] if r["category"] else [],
            "url": r["url"],
            "htmlUrl": r["url"],
            "iconUrl": "",
        }
        for r in rows
    ]}


@router.get(API + "/tag/list")
async def tag_list(user: dict = Depends(reader)):
    rows = await _fetch("SELECT name FROM categories WHERE user_id = $1 ORDER BY priority", user["id"])
    return {"tags": [{"id": STATE + "starred"}]
            + [{"id": LABEL + r["name"], "type": "folder"} for r in rows]}


@router.get(API + "/unread-count")
async def unread_count(user: dict = Depends(reader)):
    rows = await _fetch(
        f"SELECT f.id, c.name AS category, COUNT(*) AS n, MAX({SORT_TIME}) AS newest "
        + BASE_FROM
        + "WHERE a.user_id = $1 AND NOT COALESCE(uas.is_read, false) GROUP BY f.id, c.name",
        user["id"],
    )
    totals: dict[str, list] = {}
    for r in rows:
        streams = [f"feed/{r['id']}", STATE + "reading-list"]
        if r["category"]:
            streams.append(LABEL + r["category"])
        for stream in streams:
            total = totals.setdefault(stream, [0, EPOCH])
            total[0] += r["n"]
            total[1] = max(total[1], r["newest"])
    return {"max": 1000, "unreadcounts": [
        {"id": stream, "count": n, "newestItemTimestampUsec": str(_usec(newest))}
        for stream, (n, newest) in totals.items()
    ]}


def _usec(value: datetime) -> int:
    return (value - EPOCH) // timedelta(microseconds=1)


def _number(value: str | None, default: int = 0) -> int:
    try:
        return int(value) if value else default
    except ValueError:
        raise HTTPException(400, "Invalid number") from None


def _from_usec(value: int) -> datetime:
    try:
        return EPOCH + timedelta(microseconds=value)
    except OverflowError:
        raise HTTPException(400, "Invalid timestamp") from None


def _normalize_stream(stream: str) -> str:
    return re.sub(r"^user/[^/]+/", "user/-/", stream)


def parse_item_id(value: str) -> int | None:
    value = value.strip()
    try:
        if value.startswith(ITEM_PREFIX):
            number = int(value[len(ITEM_PREFIX):], 16)
        elif len(value) == 16 and value.startswith("0"):
            number = int(value, 16)
        else:
            number = int(value)
    except ValueError:
        return None
    return number if 0 < number < 2**31 else None


def _stream_condition(stream: str, args: list) -> str:
    stream = _normalize_stream(stream)
    if stream == STATE + "reading-list":
        return "TRUE"
    if stream == STATE + "read":
        return "COALESCE(uas.is_read, false)"
    if stream == STATE + "starred":
        return "COALESCE(uas.is_saved, false)"
    if stream.startswith(LABEL):
        args.append(stream[len(LABEL):])
        return f"c.name = ${len(args)}"
    if stream.startswith("feed/"):
        value = stream[5:]
        args.append(int(value) if value.isdigit() and len(value) < 10 else value)
        return f"f.{'id' if isinstance(args[-1], int) else 'url'} = ${len(args)}"
    # Unknown streams (kept-unread, broadcast, ...) match nothing.
    return "FALSE"


async def _query_stream(user_id: int, stream: str, params: MultiDict, limit: int, columns: str):
    """One keyset page, plus the continuation for the next one (or None)."""
    args: list = [user_id]
    where = ["a.user_id = $1", _stream_condition(stream, args)]
    for target in params.getlist("it"):
        where.append(_stream_condition(target, args))
    for target in params.getlist("xt"):
        where.append(f"NOT ({_stream_condition(target, args)})")
    ascending = params.get("r") == "o"
    for key, column, op in (("ot", SEEN_TIME, ">="), ("nt", SORT_TIME, "<=")):
        if params.get(key):
            args.append(_from_usec(_number(params[key]) * 1_000_000))
            where.append(f"{column} {op} ${len(args)}")
    if params.get("c"):
        usec, _, last_id = params["c"].partition("_")
        args += [_from_usec(_number(usec)), _number(last_id)]
        where.append(f"({SORT_TIME}, a.id) {'>' if ascending else '<'} (${len(args) - 1}, ${len(args)})")
    n = max(1, min(_number(params.get("n"), 20), limit))
    direction = "ASC" if ascending else "DESC"
    rows = await _fetch(
        f"SELECT a.id, {SORT_TIME} AS sort_time, {columns} {BASE_FROM}"
        f"WHERE {' AND '.join(where)} ORDER BY sort_time {direction}, a.id {direction} LIMIT {n + 1}",
        *args,
    )
    more = len(rows) > n
    rows = rows[:n]
    return rows, f"{_usec(rows[-1]['sort_time'])}_{rows[-1]['id']}" if more else None


ITEM_COLUMNS = (
    "a.title, a.link, a.content, a.description, a.source, f.id AS feed_id, f.name AS feed_name, "
    "f.url AS feed_url, c.name AS category, COALESCE(uas.is_read, false) AS is_read, "
    "COALESCE(uas.is_saved, false) AS is_saved"
)


def _item(row) -> dict:
    categories = [STATE + "reading-list"]
    if row["category"]:
        categories.append(LABEL + row["category"])
    if row["is_read"]:
        categories.append(STATE + "read")
    if row["is_saved"]:
        categories.append(STATE + "starred")
    usec = _usec(row["sort_time"])
    return {
        "id": f"{ITEM_PREFIX}{row['id']:016x}",
        "crawlTimeMsec": str(usec // 1000),
        "timestampUsec": str(usec),
        "published": usec // 1_000_000,
        "title": row["title"],
        "canonical": [{"href": row["link"]}],
        "alternate": [{"href": row["link"], "type": "text/html"}],
        "summary": {"content": row["content"] or row["description"] or ""},
        "author": row["source"] or "",
        "origin": {"streamId": f"feed/{row['feed_id']}", "title": row["feed_name"], "htmlUrl": row["feed_url"]},
        "categories": categories,
    }


@router.get(API + "/stream/items/ids")
async def stream_item_ids(request: Request, user: dict = Depends(reader)):
    params = await _params(request)
    rows, continuation = await _query_stream(
        user["id"], params.get("s", STATE + "reading-list"), params, 1000, "f.id AS feed_id"
    )
    result: dict = {"itemRefs": [
        {"id": str(r["id"]), "directStreamIds": [f"feed/{r['feed_id']}"],
         "timestampUsec": str(_usec(r["sort_time"]))}
        for r in rows
    ]}
    if continuation:
        result["continuation"] = continuation
    return result


async def _contents(request: Request, user: dict, stream: str | None):
    params = await _params(request)
    stream = stream or params.get("s") or STATE + "reading-list"
    rows, continuation = await _query_stream(user["id"], stream, params, 250, ITEM_COLUMNS)
    result: dict = {
        "id": stream,
        "updated": int(datetime.now(timezone.utc).timestamp()),
        "items": [_item(r) for r in rows],
    }
    if continuation:
        result["continuation"] = continuation
    return result


@router.get(API + "/stream/contents")
async def stream_contents(request: Request, user: dict = Depends(reader)):
    return await _contents(request, user, None)


@router.get(API + "/stream/contents/{stream:path}")
async def stream_contents_path(stream: str, request: Request, user: dict = Depends(reader)):
    return await _contents(request, user, stream)


@router.api_route(API + "/stream/items/contents", methods=["GET", "POST"])
async def stream_items_contents(request: Request, user: dict = Depends(reader)):
    params = await _params(request)
    ids = [i for i in map(parse_item_id, params.getlist("i")[:250]) if i]
    rows = await _fetch(
        f"SELECT a.id, {SORT_TIME} AS sort_time, {ITEM_COLUMNS} {BASE_FROM}"
        "WHERE a.user_id = $1 AND a.id = ANY($2::int[]) ORDER BY sort_time DESC, a.id DESC",
        user["id"], ids,
    )
    return {"id": STATE + "reading-list", "updated": int(datetime.now(timezone.utc).timestamp()),
            "items": [_item(r) for r in rows]}


async def _set_state(user_id: int, ids: list[int], is_read: bool | None, is_saved: bool | None) -> None:
    """Batch form of feed_service.upsert_user_article_state; None leaves a flag alone."""
    conn = await database.get_db_connection()
    try:
        await conn.execute(
            """
            INSERT INTO user_article_state (user_id, article_id, article_link, is_read, read_at, is_saved, saved_at)
            SELECT $1, a.id, a.link,
                   COALESCE($3::boolean, false), CASE WHEN $3 THEN NOW() END,
                   COALESCE($4::boolean, false), CASE WHEN $4 THEN NOW() END
            FROM articles a WHERE a.user_id = $1 AND a.id = ANY($2::int[])
            ON CONFLICT (user_id, article_link) DO UPDATE SET
                article_id = EXCLUDED.article_id,
                is_read = COALESCE($3, user_article_state.is_read),
                read_at = CASE WHEN $3 THEN NOW() ELSE user_article_state.read_at END,
                is_saved = COALESCE($4, user_article_state.is_saved),
                saved_at = CASE WHEN $4 THEN NOW() WHEN NOT $4 THEN NULL ELSE user_article_state.saved_at END
            """,
            user_id, ids, is_read, is_saved,
        )
    finally:
        await database.release_db_connection(conn)
    cache.invalidate_feeds_cache(user_id)


@router.post(API + "/edit-tag")
async def edit_tag(request: Request, user: dict = Depends(writer)):
    params = await _params(request)
    ids = [i for i in map(parse_item_id, params.getlist("i")) if i]
    add = {_normalize_stream(t) for t in params.getlist("a")}
    remove = {_normalize_stream(t) for t in params.getlist("r")}
    is_read = is_saved = None
    if STATE + "read" in add:
        is_read = True
    if STATE + "read" in remove or STATE + "kept-unread" in add:
        is_read = False
    if STATE + "starred" in add:
        is_saved = True
    if STATE + "starred" in remove:
        is_saved = False
    if ids and (is_read is not None or is_saved is not None):
        await _set_state(user["id"], ids, is_read, is_saved)
    return PlainTextResponse("OK")


@router.post(API + "/mark-all-as-read")
async def mark_all_as_read(request: Request, user: dict = Depends(writer)):
    params = await _params(request)
    stream = params.get("s")
    if not stream:
        raise HTTPException(400, "Missing stream")
    args: list = [user["id"]]
    where = ["a.user_id = $1", "NOT COALESCE(uas.is_read, false)", _stream_condition(stream, args)]
    ts = _number(params.get("ts"))
    if ts:
        # Microseconds per the protocol; some clients send seconds.
        args.append(_from_usec(ts if ts > 10**12 else ts * 1_000_000))
        where.append(f"{SORT_TIME} <= ${len(args)}")
    rows = await _fetch(f"SELECT a.id {BASE_FROM}WHERE {' AND '.join(where)}", *args)
    if rows:
        await _set_state(user["id"], [r["id"] for r in rows], True, None)
    return PlainTextResponse("OK")


async def _subscribe(user_id: int, url: str, title: str, category: str) -> dict:
    conn = await database.get_db_connection()
    try:
        info = await feed_service.add_feed_for_user(
            conn, user_id, url=url, name=title, category_name=category or "Uncategorized"
        )
    except feed_service.FeedValidationError as e:
        raise HTTPException(400, str(e)) from None
    finally:
        await database.release_db_connection(conn)
    try:
        await feed_service.run_initial_feed_fetch(info, user_id)
    except Exception:
        # The feed is saved; the scheduler retries the fetch.
        logger.warning("Initial fetch failed for feed %s", info["feed_id"], exc_info=True)
    cache.invalidate_feeds_cache(user_id)
    return info


@router.post(API + "/subscription/quickadd")
async def quickadd(request: Request, user: dict = Depends(writer)):
    params = await _params(request)
    url = params.get("quickadd", "").strip().removeprefix("feed/")
    info = await _subscribe(user["id"], url, "", "")
    return {"numResults": 1, "query": url, "streamId": f"feed/{info['feed_id']}",
            "streamName": info["feed_name"]}


@router.post(API + "/subscription/edit")
async def subscription_edit(request: Request, user: dict = Depends(writer)):
    params = await _params(request)
    action = params.get("ac")
    title = params.get("t", "").strip()
    label = _normalize_stream(params.get("a", ""))
    category = label[len(LABEL):] if label.startswith(LABEL) else ""
    stream = params.get("s", "").removeprefix("feed/")
    if action == "subscribe":
        await _subscribe(user["id"], stream, title, category)
        return PlainTextResponse("OK")
    if action not in ("edit", "unsubscribe"):
        raise HTTPException(400, "Unknown action")

    conn = await database.get_db_connection()
    try:
        column = "id" if stream.isdigit() and len(stream) < 10 else "url"
        feed_id = await conn.fetchval(
            f"SELECT id FROM feeds WHERE user_id = $1 AND {column} = $2",
            user["id"], int(stream) if column == "id" else stream,
        )
        if not feed_id:
            raise HTTPException(404, "Feed not found")
        if action == "unsubscribe":
            await feed_service.delete_feed_for_user(conn, user["id"], feed_id)
        else:
            if title:
                await feed_service.update_feed_fields_for_user(conn, user["id"], feed_id, {"name": title})
            if category:
                row = await feed_service.get_or_create_user_category(
                    conn, user["id"], feed_service.clean_category_name(category)
                )
                await feed_service.move_feeds_to_category(conn, user["id"], [feed_id], row)
    except feed_service.FeedValidationError as e:
        raise HTTPException(400, str(e)) from None
    finally:
        await database.release_db_connection(conn)
    cache.invalidate_feeds_cache(user["id"])
    return PlainTextResponse("OK")
