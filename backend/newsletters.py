"""
Newsletters as feeds, read from an IMAP inbox.

The mailbox is opened read-only. Each sender becomes a feed with url
newsletter://<inbox_id>/<sender>, which the feed pollers skip.
"""

import asyncio
import hashlib
import html
import imaplib
import ipaddress
import logging
import os
import re
import socket
import ssl
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.utils import parseaddr, parsedate_to_datetime

import lxml.html
from fastapi import APIRouter, HTTPException, Request
from lxml_html_clean import Cleaner
from pydantic import BaseModel, Field

from backend import auth, cache, database, feed_service, secret_box, story_dedup

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/newsletters", tags=["newsletters"])

CHECK_INTERVAL = timedelta(minutes=15)
TIMEOUT_SECONDS = 20
MAX_MESSAGES = 50
MAX_MESSAGE_BYTES = 2 * 1024 * 1024
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
COLUMNS = (
    "id, name, imap_host, imap_port, username, folder, category_id, enabled, "
    "last_checked_at, last_error"
)
_lock = asyncio.Lock()


class NewsletterError(Exception):
    """A failure whose message is safe to show the user."""


# --- IMAP ---

def _resolve(host: str, port: int) -> str:
    try:
        addresses = [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    except (OSError, UnicodeError):
        raise NewsletterError("The IMAP server name could not be resolved") from None
    if os.getenv("NEWSLETTER_ALLOW_PRIVATE_HOSTS", "").lower() != "true":
        for address in addresses:
            ip = ipaddress.ip_address(address.split("%")[0])
            ip = getattr(ip, "ipv4_mapped", None) or ip
            if not ip.is_global or ip.is_multicast:
                raise NewsletterError("The IMAP server resolves to a private or local address")
    return addresses[0]


class _PinnedIMAP(imaplib.IMAP4_SSL):
    """Connects to an already-checked address but verifies TLS for the hostname."""

    def __init__(self, host: str, port: int, address: str):
        self._address = address
        super().__init__(host, port, ssl_context=ssl.create_default_context(), timeout=TIMEOUT_SECONDS)

    def _create_socket(self, timeout):
        sock = socket.create_connection((self._address, self.port), timeout)
        return self.ssl_context.wrap_socket(sock, server_hostname=self.host)


def _connect(host: str, port: int):
    return _PinnedIMAP(host, port, _resolve(host, port))


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ok(result, message: str):
    status, data = result
    if status != "OK":
        raise NewsletterError(message)
    return data


def _fetch_new(inbox: dict, password: str, fetch: bool = True):
    """Blocking. Returns (uid_validity, [(uid, raw bytes or None if too big)])."""
    try:
        client = _connect(inbox["imap_host"], inbox["imap_port"])
        try:
            try:
                client.login(inbox["username"], password)
            except (imaplib.IMAP4.error, UnicodeError):
                raise NewsletterError("The IMAP server rejected the username or password") from None
            _ok(client.select(_quote(inbox["folder"]), readonly=True), "The mail folder could not be opened")
            validity = int(client.response("UIDVALIDITY")[1][0])
            if not fetch:
                return validity, []
            last_uid = inbox["last_uid"] if validity == inbox["uid_validity"] else 0
            if last_uid:
                criteria = ("UID", f"{last_uid + 1}:*")
            else:
                since = datetime.now(timezone.utc) - timedelta(days=7)
                criteria = ("SINCE", f"{since.day:02d}-{MONTHS[since.month - 1]}-{since.year}")
            data = _ok(client.uid("SEARCH", *criteria), "Searching the mail folder failed")
            # "n:*" always includes the newest message, even when it is older than n.
            uids = sorted(u for u in map(int, (data[0] or b"").split()) if u > last_uid)[:MAX_MESSAGES]
            messages = []
            for uid in uids:
                data = _ok(client.uid("FETCH", str(uid), "(RFC822.SIZE)"), "Reading a message failed")
                size = re.search(rb"RFC822\.SIZE (\d+)", data[0] or b"")
                if not size or int(size[1]) > MAX_MESSAGE_BYTES:
                    messages.append((uid, None))
                    continue
                data = _ok(client.uid("FETCH", str(uid), "(BODY.PEEK[])"), "Reading a message failed")
                raw = next((part[1] for part in data if isinstance(part, tuple)), None)
                messages.append((uid, raw))
            return validity, messages
        finally:
            try:
                client.logout()
            except Exception:
                pass
    except NewsletterError:
        raise
    except ssl.SSLError:
        raise NewsletterError("The secure connection to the IMAP server failed") from None
    except TimeoutError:
        raise NewsletterError("The IMAP server did not answer in time") from None
    except (OSError, imaplib.IMAP4.error, ValueError, TypeError, IndexError):
        logger.warning("IMAP check failed for inbox %s", inbox.get("id"), exc_info=True)
        raise NewsletterError("Could not talk to the IMAP server") from None


# --- Parsing ---

def _is_pixel(img) -> bool:
    style = (img.get("style") or "").replace(" ", "").lower()
    tiny = {"0", "1", "0px", "1px"}
    width = img.get("width") or next(iter(re.findall(r"(?<![-\w])width:([^;!]+)", style)), None)
    height = img.get("height") or next(iter(re.findall(r"(?<![-\w])height:([^;!]+)", style)), None)
    return (width in tiny and height in tiny) or "display:none" in style


def sanitize_html(source: str) -> tuple[str, str, str | None]:
    """Returns (safe html, plain text, "view in browser" link or None)."""
    parser = lxml.html.HTMLParser(encoding="utf-8")
    doc = lxml.html.document_fromstring(source.encode("utf-8", "replace"), parser=parser)
    for img in doc.xpath("//img"):
        if _is_pixel(img):
            img.drop_tree()
    Cleaner(
        scripts=True, javascript=True, comments=True, style=True, inline_style=True, links=True,
        meta=True, page_structure=False, processing_instructions=True, embedded=True, frames=True,
        forms=True, annoying_tags=True, safe_attrs_only=True, kill_tags=["base", "svg", "math"],
    )(doc)
    view_link = next(
        (
            a.get("href") for a in doc.xpath("//a[@href]")
            if a.get("href").startswith(("https://", "http://"))
            and re.search(r"(view|read).{0,30}(browser|online|on the web)", a.text_content(), re.I)
        ),
        None,
    )
    bodies = doc.xpath("//body")
    body = bodies[0] if bodies else doc
    content = html.escape(body.text or "") + "".join(
        lxml.html.tostring(child, encoding="unicode") for child in body
    )
    return content, " ".join(body.text_content().split()), view_link


def parse_message(raw: bytes) -> dict:
    message = message_from_bytes(raw, policy=policy.default)
    name, address = parseaddr(str(message["from"] or ""))
    address = address.strip().lower()
    if "@" not in address:
        raise ValueError("message has no sender")
    part = message.get_body(preferencelist=("html", "plain"))
    if part is None:
        raise ValueError("message has no readable body")
    try:
        body = part.get_content()
    except (LookupError, UnicodeError):
        body = part.get_payload(decode=True).decode("utf-8", "replace")
    body = body.replace("\x00", "")
    if part.get_content_type() == "text/plain":
        body = "".join(
            f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>"
            for p in re.split(r"\r?\n\s*\r?\n", body) if p.strip()
        )
    content, text, view_link = sanitize_html(body)

    def clean(value: str) -> str:
        return " ".join(value.encode("utf-8", "replace").decode().replace("\x00", "").split())

    now = datetime.now(timezone.utc)
    try:
        published = parsedate_to_datetime(str(message["date"]))
        published = published.replace(tzinfo=published.tzinfo or timezone.utc)
        published = min(published, now)
    except (TypeError, ValueError, OverflowError):
        published = now
    message_id = str(message["message-id"] or "").strip()
    return {
        "sender": clean(address),
        "sender_name": clean(name) or clean(address),
        "title": clean(str(message["subject"] or "")) or "(no subject)",
        "content": content,
        "description": text[:300],
        "published": published,
        "view_link": view_link,
        "key": hashlib.sha256(message_id.encode("utf-8", "replace") if message_id else raw).hexdigest()[:32],
    }


# --- Storing ---

async def _inbox_category(conn, inbox: dict):
    row = None
    if inbox["category_id"]:
        row = await feed_service.get_user_category_by_id(conn, inbox["user_id"], inbox["category_id"])
    return row or await feed_service.get_or_create_user_category(conn, inbox["user_id"], "Newsletters")


async def _store(conn, inbox: dict, mail: dict) -> bool:
    user_id = inbox["user_id"]
    stable_link = f"newsletter://{inbox['id']}/{mail['key']}"
    link = mail["view_link"] or stable_link
    existing = await conn.fetch(
        "SELECT link, title FROM articles WHERE user_id = $1 AND link = ANY($2::text[])",
        user_id, [stable_link, link],
    )
    if any(r["link"] == stable_link or r["title"] == mail["title"] for r in existing):
        return False
    if existing:  # a "view online" link shared between issues
        link = stable_link

    url = f"newsletter://{inbox['id']}/{mail['sender']}"
    feed_query = 'SELECT id, name, category_id, category FROM feeds WHERE user_id = $1 AND url = $2'
    feed = await conn.fetchrow(feed_query, user_id, url)
    if not feed:
        category = await _inbox_category(conn, inbox)
        await conn.execute(
            'INSERT INTO feeds (user_id, category_id, name, url, category, "isActive") '
            "VALUES ($1, $2, $3, $4, $5, true) ON CONFLICT (user_id, url) WHERE user_id IS NOT NULL DO NOTHING",
            user_id, category["id"], mail["sender_name"], url, category["name"],
        )
        feed = await conn.fetchrow(feed_query, user_id, url)

    article_id = await conn.fetchval(
        "INSERT INTO articles (user_id, category_id, title, link, description, published, "
        "published_datetime, category, content, source, feed_id, feed_url) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12) "
        "ON CONFLICT (user_id, link) WHERE user_id IS NOT NULL DO NOTHING RETURNING id",
        user_id, feed["category_id"], mail["title"], link, mail["description"],
        mail["published"].isoformat(), mail["published"], feed["category"], mail["content"],
        feed["name"], feed["id"], url,
    )
    if not article_id:
        return False

    # Same post-insert steps as worker.py; none of them may lose the article.
    try:
        # Imported here so that loading the router does not pull in the AI stack.
        from backend import ai_filter, keyword_filter

        await story_dedup.assign_story_group(conn, user_id, article_id, mail["title"], mail["description"])
        await ai_filter.process_new_article(article_id, user_id, feed["category_id"], conn)
        await keyword_filter.process_article_filters(
            article_id, user_id, mail["title"], link, mail["description"], mail["content"],
            feed["category"], feed["category_id"], feed["name"], conn, feed_id=feed["id"],
        )
    except Exception:
        logger.exception("Filtering failed for newsletter article %s", article_id)
    return True


async def check_inbox(inbox_id: int) -> int:
    """Import new messages. Failures end up in last_error, not in an exception."""
    async with _lock:
        conn = await database.get_db_connection()
        try:
            row = await conn.fetchrow("SELECT * FROM newsletter_inboxes WHERE id = $1", inbox_id)
        finally:
            await database.release_db_connection(conn)
        if not row:
            return 0
        inbox = dict(row)
        imported, error = 0, None
        validity, last_uid = inbox["uid_validity"], inbox["last_uid"]
        try:
            password = secret_box.decrypt(inbox["password_encrypted"])
            new_validity, messages = await asyncio.to_thread(_fetch_new, inbox, password)
            if new_validity != validity:
                validity, last_uid = new_validity, 0
            conn = await database.get_db_connection()
            try:
                for uid, raw in messages:
                    mail = None
                    if raw is not None:
                        try:
                            mail = await asyncio.to_thread(parse_message, raw)
                        except Exception as e:
                            logger.warning("Skipping message %s in inbox %s: %s", uid, inbox_id, type(e).__name__)
                    if mail:
                        imported += await _store(conn, inbox, mail)
                    last_uid = uid
            finally:
                await database.release_db_connection(conn)
        except secret_box.SecretDecryptError:
            error = "The saved password can no longer be decrypted; please enter it again"
        except NewsletterError as e:
            error = str(e)
        except Exception:
            logger.exception("Newsletter check failed for inbox %s", inbox_id)
            error = "Checking the inbox failed"

        conn = await database.get_db_connection()
        try:
            await conn.execute(
                "UPDATE newsletter_inboxes SET uid_validity = $2, last_uid = $3, "
                "last_checked_at = NOW(), last_error = $4 WHERE id = $1",
                inbox_id, validity, last_uid, error,
            )
        finally:
            await database.release_db_connection(conn)
        if imported:
            cache.invalidate_feeds_cache(inbox["user_id"])
        return imported


async def run_due() -> None:
    """Called every minute by the scheduler in main.py."""
    conn = await database.get_db_connection()
    try:
        rows = await conn.fetch(
            "SELECT i.id FROM newsletter_inboxes i JOIN users u ON u.id = i.user_id AND u.is_active "
            "WHERE i.enabled AND (i.last_checked_at IS NULL OR i.last_checked_at <= $1) "
            "ORDER BY i.last_checked_at NULLS FIRST",
            datetime.now(timezone.utc) - CHECK_INTERVAL,
        )
    finally:
        await database.release_db_connection(conn)
    for row in rows:
        await check_inbox(row["id"])


# --- HTTP ---

class InboxInput(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    imap_host: str | None = Field(default=None, max_length=255)
    imap_port: int | None = Field(default=None, ge=1, le=65535)
    username: str | None = Field(default=None, max_length=255)
    password: str | None = Field(default=None, max_length=1024)
    folder: str | None = Field(default=None, max_length=255)
    category_id: int | None = None
    enabled: bool | None = None


def _clean_input(payload: InboxInput) -> dict:
    values = payload.model_dump(exclude_unset=True)
    # Only category_id may be cleared with null.
    values = {k: v for k, v in values.items() if v is not None or k == "category_id"}
    for key, value in values.items():
        if isinstance(value, str):
            if any(c in value for c in "\r\n\x00"):
                raise HTTPException(400, "Fields must not contain line breaks")
            if key != "password":
                values[key] = value.strip()
                if not values[key]:
                    raise HTTPException(400, f"{key} must not be empty")
    if values.get("password") == "":
        del values["password"]
    return values


async def _test_login(inbox: dict, password: str) -> None:
    try:
        await asyncio.to_thread(_fetch_new, inbox, password, False)
    except NewsletterError as e:
        raise HTTPException(400, str(e)) from None


async def _require_category(conn, user_id: int, category_id: int | None) -> None:
    if category_id is not None and not await feed_service.get_user_category_by_id(conn, user_id, category_id):
        raise HTTPException(400, "Category not found")


async def _owned(user_id: int, inbox_id: int) -> dict:
    conn = await database.get_db_connection()
    try:
        row = await conn.fetchrow(
            "SELECT * FROM newsletter_inboxes WHERE id = $1 AND user_id = $2", inbox_id, user_id
        )
    finally:
        await database.release_db_connection(conn)
    if not row:
        raise HTTPException(404, "Inbox not found")
    return dict(row)


async def _public(user_id: int, inbox_id: int) -> dict:
    row = await _owned(user_id, inbox_id)
    return {key: row[key] for key in COLUMNS.split(", ")}


@router.get("")
async def list_inboxes(request: Request):
    user = auth.require_request_user(request)
    conn = await database.get_db_connection()
    try:
        rows = await conn.fetch(
            f"SELECT {COLUMNS} FROM newsletter_inboxes WHERE user_id = $1 ORDER BY id", user["id"]
        )
    finally:
        await database.release_db_connection(conn)
    return [dict(r) for r in rows]


@router.post("")
async def create_inbox(payload: InboxInput, request: Request):
    user = auth.require_request_user(request)
    values = _clean_input(payload)
    if not {"imap_host", "username", "password"} <= values.keys():
        raise HTTPException(400, "Server, username and password are required")
    inbox = {
        "name": values["username"][:100], "imap_port": 993, "folder": "INBOX", "category_id": None,
        "enabled": True, "uid_validity": None, "last_uid": 0, **values,
    }
    conn = await database.get_db_connection()
    try:
        await _require_category(conn, user["id"], inbox["category_id"])
    finally:
        await database.release_db_connection(conn)
    await _test_login(inbox, inbox["password"])
    conn = await database.get_db_connection()
    try:
        inbox_id = await conn.fetchval(
            "INSERT INTO newsletter_inboxes (user_id, name, imap_host, imap_port, username, "
            "password_encrypted, folder, category_id, enabled) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING id",
            user["id"], inbox["name"], inbox["imap_host"], inbox["imap_port"], inbox["username"],
            secret_box.encrypt(inbox["password"]), inbox["folder"], inbox["category_id"], inbox["enabled"],
        )
    finally:
        await database.release_db_connection(conn)
    return await _public(user["id"], inbox_id)


@router.put("/{inbox_id}")
async def update_inbox(inbox_id: int, payload: InboxInput, request: Request):
    user = auth.require_request_user(request)
    current = await _owned(user["id"], inbox_id)
    values = _clean_input(payload)
    password = values.pop("password", None)
    merged = {**current, **values}
    connection_changed = any(merged[k] != current[k] for k in ("imap_host", "imap_port", "username", "folder"))
    # Never send the stored password to a different server.
    if not password and any(merged[k] != current[k] for k in ("imap_host", "imap_port", "username")):
        raise HTTPException(400, "Enter the password again to change the server or username")
    conn = await database.get_db_connection()
    try:
        await _require_category(conn, user["id"], values.get("category_id"))
    finally:
        await database.release_db_connection(conn)
    if password or connection_changed:
        try:
            test_password = password or secret_box.decrypt(current["password_encrypted"])
        except secret_box.SecretDecryptError:
            raise HTTPException(400, "Please enter the password again") from None
        await _test_login(merged, test_password)
        values["last_error"] = None
    if password:
        values["password_encrypted"] = secret_box.encrypt(password)
    if connection_changed:
        values.update(uid_validity=None, last_uid=0)
    if values:
        # Keys come from InboxInput's fields or the literals above, never from raw input.
        assignments = ", ".join(f"{key} = ${i}" for i, key in enumerate(values, start=3))
        conn = await database.get_db_connection()
        try:
            await conn.execute(
                f"UPDATE newsletter_inboxes SET {assignments} WHERE id = $1 AND user_id = $2",
                inbox_id, user["id"], *values.values(),
            )
        finally:
            await database.release_db_connection(conn)
    return await _public(user["id"], inbox_id)


@router.delete("/{inbox_id}")
async def delete_inbox(inbox_id: int, request: Request):
    """Its feeds and articles stay."""
    user = auth.require_request_user(request)
    await _owned(user["id"], inbox_id)
    conn = await database.get_db_connection()
    try:
        await conn.execute(
            "DELETE FROM newsletter_inboxes WHERE id = $1 AND user_id = $2", inbox_id, user["id"]
        )
    finally:
        await database.release_db_connection(conn)
    return {"deleted": True}


@router.post("/{inbox_id}/check")
async def check_now(inbox_id: int, request: Request):
    user = auth.require_request_user(request)
    await _owned(user["id"], inbox_id)
    imported = await check_inbox(inbox_id)
    inbox = await _public(user["id"], inbox_id)
    return {**inbox, "imported": imported, "error": inbox["last_error"]}
