"""IMAP newsletter import against real Postgres and a fake mailbox."""

import re
from email.message import EmailMessage

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request

from backend import newsletters, secret_box


def message(msg_id, subject="Hello", sender="Weekly <news@letters.example>", body=None):
    mail = EmailMessage()
    mail["From"], mail["Subject"], mail["Message-ID"] = sender, subject, msg_id
    mail.set_content("plain version")
    mail.add_alternative(body or f"<p>Body of {subject} ü</p>", subtype="html")
    return mail.as_bytes()


class FakeIMAP:
    def __init__(self):
        self.validity, self.messages, self.searches, self.readonly = 7, {}, [], None

    def login(self, user, password):
        if password != "pw":
            raise newsletters.imaplib.IMAP4.error("bad credentials pw")

    def select(self, folder, readonly=False):
        self.readonly = readonly
        return "OK", [b"1"]

    def response(self, key):
        return key, [str(self.validity).encode()]

    def uid(self, command, *args):
        if command == "SEARCH":
            self.searches.append(args)
            return "OK", [" ".join(map(str, self.messages)).encode()]
        uid, what = int(args[0]), args[1]
        raw = self.messages[uid]
        if what == "(RFC822.SIZE)":
            return "OK", [f"1 (UID {uid} RFC822.SIZE {len(raw)})".encode()]
        assert what == "(BODY.PEEK[])"
        return "OK", [(b"1 (BODY[] {n}", raw), b")"]

    def logout(self):
        pass


@pytest.fixture
def imap(monkeypatch):
    fake = FakeIMAP()
    monkeypatch.setattr(newsletters, "_connect", lambda host, port: fake)
    return fake


@pytest_asyncio.fixture
async def client(db, seeded):
    app = FastAPI()
    app.include_router(newsletters.router)

    @app.middleware("http")
    async def as_user(request: Request, call_next):
        request.state.user = {"id": int(request.headers.get("x-user", seeded["user_id"]))}
        return await call_next(request)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def create(client, **extra):
    return await client.post("/api/newsletters", json={
        "imap_host": "mail.example.com", "username": "ann", "password": "pw", **extra})


@pytest.mark.asyncio
async def test_import_recheck_and_uidvalidity_change(db, seeded, client, imap):
    inbox = (await create(client)).json()
    assert "password" not in str(sorted(inbox))
    stored = await db.fetchval("SELECT password_encrypted FROM newsletter_inboxes")
    assert stored != "pw" and secret_box.decrypt(stored) == "pw"

    imap.messages = {
        1: message("<a@x>", "Grüße", body="<p onclick='x()'>Hi<script>bad()</script>"
                   "<img src='https://t.example/p' width='1' height='1'><a href='javascript:x()'>l</a></p>"),
        2: b"\xff\xfe not a mail",
        3: message("<b@x>", "Online", body="<a href='https://letters.example/1'>View in browser</a>"),
        4: message("<big@x>", body="x" * (newsletters.MAX_MESSAGE_BYTES + 1)),
    }
    checked = (await client.post(f"/api/newsletters/{inbox['id']}/check")).json()
    assert checked["imported"] == 2 and checked["last_error"] is None and imap.readonly
    assert imap.searches[-1][0] == "SINCE"
    rows = await db.fetch("SELECT * FROM articles ORDER BY id")
    assert [r["title"] for r in rows] == ["Grüße", "Online"]
    assert not re.search("script|onclick|javascript|t.example", rows[0]["content"])
    assert rows[0]["link"].startswith(f"newsletter://{inbox['id']}/")
    assert rows[1]["link"] == "https://letters.example/1"
    feed = await db.fetchrow("SELECT * FROM feeds WHERE url LIKE 'newsletter:%'")
    assert feed["url"] == f"newsletter://{inbox['id']}/news@letters.example"
    assert feed["name"] == "Weekly" and feed["category"] == "Newsletters" and feed["isActive"]
    assert await db.fetchval("SELECT last_uid FROM newsletter_inboxes") == 4

    assert (await client.post(f"/api/newsletters/{inbox['id']}/check")).json()["imported"] == 0
    assert imap.searches[-1] == ("UID", "5:*")

    imap.validity = 8
    imap.messages = {1: imap.messages[1], 2: imap.messages[3], 3: message("<c@x>", "New one")}
    assert (await client.post(f"/api/newsletters/{inbox['id']}/check")).json()["imported"] == 1
    assert imap.searches[-1][0] == "SINCE"
    assert await db.fetchval("SELECT COUNT(*) FROM articles") == 3

    assert (await client.delete(f"/api/newsletters/{inbox['id']}")).status_code == 200
    assert await db.fetchval("SELECT COUNT(*) FROM feeds WHERE url LIKE 'newsletter:%'") == 1


@pytest.mark.asyncio
async def test_login_failure_ownership_and_due(db, seeded, client, imap):
    bad = await create(client, password="wrong")
    assert bad.status_code == 400 and "rejected" in bad.json()["detail"] and "wrong" not in bad.text
    other = await db.fetchval(
        "INSERT INTO users (username, email, password_hash) VALUES ('bob','b@example.com','x') RETURNING id")
    foreign = await db.fetchval("INSERT INTO categories (name, user_id) VALUES ('B', $1) RETURNING id", other)
    assert (await create(client, category_id=foreign)).status_code == 400

    inbox_id = (await create(client)).json()["id"]
    as_bob = {"x-user": str(other)}
    assert (await client.get("/api/newsletters", headers=as_bob)).json() == []
    for method, path in (("delete", ""), ("post", "/check")):
        r = await getattr(client, method)(f"/api/newsletters/{inbox_id}{path}", headers=as_bob)
        assert r.status_code == 404
    moved = await client.put(f"/api/newsletters/{inbox_id}", json={"imap_host": "evil.example"})
    assert moved.status_code == 400

    await db.execute("UPDATE newsletter_inboxes SET password_encrypted=$1", secret_box.encrypt("stale"))
    await newsletters.run_due()
    error = await db.fetchval("SELECT last_error FROM newsletter_inboxes")
    assert "rejected" in error and "stale" not in error
    searches = len(imap.searches)
    await newsletters.run_due()  # checked just now, so not due
    assert len(imap.searches) == searches


@pytest.mark.parametrize("host", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "::1", "::ffff:127.0.0.1"])
def test_private_addresses_are_refused(host, monkeypatch):
    monkeypatch.delenv("NEWSLETTER_ALLOW_PRIVATE_HOSTS", raising=False)
    with pytest.raises(newsletters.NewsletterError):
        newsletters._resolve(host, 993)
    monkeypatch.setenv("NEWSLETTER_ALLOW_PRIVATE_HOSTS", "true")
    assert newsletters._resolve(host, 993)
