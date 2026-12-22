"""Stream D: scheduled backups, restore safety and feed health."""

import gzip
import shutil
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException

from backend import backup_restore, backup_schedule, database, feed_health

needs_pg_client = pytest.mark.skipif(
    not (shutil.which("pg_dump") and shutil.which("psql")), reason="no pg client"
)

OLD = [f"backup_2020010{i}_030000_scheduled.sql.gz" for i in range(1, 4)]
KEEP = ["backup_20190101_030000.sql.gz", "notes.txt"]


@pytest.fixture
def backups(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_restore, "BACKUPS_DIR", tmp_path)
    return tmp_path


def fake_dump(monkeypatch, directory):
    def dump(scheduled=False):
        path = directory / backup_restore.create_backup_filename(scheduled)
        path.write_bytes(gzip.compress(b"SELECT 1;\n"))
        return path

    monkeypatch.setattr(backup_restore, "run_pg_dump", dump)


def test_next_run_is_dst_safe():
    def at(*args):
        return datetime(*args, tzinfo=timezone.utc)

    run = backup_schedule.next_run
    # Spring forward: 02:30 does not exist in Berlin on 2026-03-29
    assert run(2, 30, "Europe/Berlin", at(2026, 3, 29, 0, 0)) == at(2026, 3, 29, 1, 30)
    # Fall back: 02:30 happens twice on 2026-10-25, run only the first
    first = run(2, 30, "Europe/Berlin", at(2026, 10, 24, 12, 0))
    assert first == at(2026, 10, 25, 0, 30)
    assert run(2, 30, "Europe/Berlin", first) == at(2026, 10, 26, 1, 30)


@pytest.mark.parametrize(
    "name",
    ["../etc/passwd", "backup_../../x.sql.gz", "/etc/passwd", "backup_x.sql", "x.sql.gz"],
)
def test_bad_backup_names_are_rejected(backups, name):
    with pytest.raises(HTTPException) as error:
        backup_restore.backup_path(name)
    assert error.value.status_code == 404


def test_failed_dump_leaves_nothing(backups, monkeypatch):
    monkeypatch.setattr(
        backup_restore, "_pg_command", lambda *a: (["sh", "-c", "echo partial; exit 1"], {})
    )
    with pytest.raises(backup_restore.BackupError):
        backup_restore.run_pg_dump()
    assert list(backups.iterdir()) == []


@needs_pg_client
@pytest.mark.asyncio
async def test_dump_and_restore_round_trip(db, seeded, backups):
    path = backup_restore.run_pg_dump()
    await db.execute("UPDATE feeds SET name = 'changed'")

    broken = backups / "backup_broken.sql.gz"
    broken.write_bytes(gzip.compress(b"THIS IS NOT SQL;\n"))
    truncated = backups / "backup_truncated.sql.gz"
    truncated.write_bytes(path.read_bytes()[:-200])
    for bad in (broken, truncated):
        with pytest.raises(HTTPException):
            await backup_restore.restore_backup(
                backup_restore.RestoreRequest(filename=bad.name)
            )
        assert await db.fetchval("SELECT name FROM feeds") == "changed"

    await backup_restore.restore_backup(
        backup_restore.RestoreRequest(filename=path.name)
    )
    conn = await database.get_db_connection()
    try:
        assert await conn.fetchval("SELECT name FROM feeds") == "Feed"
    finally:
        await database.release_db_connection(conn)


@pytest.mark.asyncio
async def test_run_due_claims_once_and_prunes_only_scheduled(db, backups, monkeypatch):
    fake_dump(monkeypatch, backups)
    for name in OLD + KEEP:
        (backups / name).write_bytes(b"x")
    await db.execute(
        "UPDATE backup_settings SET enabled = true, retention_count = 2, "
        "next_run_at = NOW() - INTERVAL '3 days'"
    )
    await db.execute(
        "INSERT INTO backup_runs (status, destination, started_at) "
        "VALUES ('running', 'local', NOW() - INTERVAL '3 hours')"
    )

    await backup_schedule.run_due()
    await backup_schedule.run_due()

    statuses = await db.fetch("SELECT status FROM backup_runs ORDER BY id")
    assert [r["status"] for r in statuses] == ["failed", "success"]
    left = sorted(p.name for p in backups.iterdir())
    assert len(left) == 4 and OLD[2] in left and set(KEEP) <= set(left)
    assert await db.fetchval("SELECT next_run_at > NOW() FROM backup_settings")


@pytest.mark.asyncio
async def test_put_names_missing_env(db, monkeypatch):
    for name in backup_schedule.REQUIRED_ENV["s3"]:
        monkeypatch.delenv(name, raising=False)
    settings = backup_schedule.ScheduleSettings(
        enabled=True, hour=3, minute=0, timezone="UTC", retention_count=7, destination="s3"
    )
    with pytest.raises(HTTPException) as error:
        await backup_schedule.put_schedule(settings)
    assert "BACKUP_S3_BUCKET" in error.value.detail
    assert (await backup_schedule.get_schedule())["destinations_available"] == ["local"]

    settings.destination = "local"
    assert (await backup_schedule.put_schedule(settings))["next_run_at"]


class StubS3:
    def __init__(self, names):
        self.keys = {f"newsy/{n}" for n in names}

    def upload_file(self, path, bucket, key):
        self.keys.add(key)

    def get_paginator(self, _):
        page = {"Contents": [{"Key": k} for k in self.keys]}
        return SimpleNamespace(paginate=lambda **kw: [page])

    def delete_object(self, Bucket, Key):
        self.keys.remove(Key)


@pytest.mark.asyncio
async def test_s3_upload_and_retention(db, backups, monkeypatch):
    fake_dump(monkeypatch, backups)
    stub = StubS3(OLD + KEEP)
    monkeypatch.setattr(backup_schedule, "_s3_client", lambda: (stub, "b", "newsy/"))
    for name in backup_schedule.REQUIRED_ENV["s3"]:
        monkeypatch.setenv(name, "value")
    run_id = await backup_schedule._start_run("schedule", "s3")
    await backup_schedule._perform_run(run_id, "schedule", "s3", 2)
    assert len(stub.keys) == 4
    assert {f"newsy/{n}" for n in [OLD[2], *KEEP]} <= stub.keys


@pytest.mark.asyncio
async def test_webdav_upload_retention_and_failure(db, backups, monkeypatch):
    fake_dump(monkeypatch, backups)
    files = {name: b"x" for name in OLD + KEEP}
    fail = []

    class Dav(BaseHTTPRequestHandler):
        def reply(self, code, body=b""):
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_PUT(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            if fail:
                return self.reply(507)
            files[self.path.rsplit("/", 1)[-1]] = data
            self.reply(201)

        def do_PROPFIND(self):
            hrefs = "".join(f"<d:href>/dav/{n}</d:href>" for n in files)
            body = f'<d:multistatus xmlns:d="DAV:">{hrefs}</d:multistatus>'
            self.reply(207, body.encode())

        def do_DELETE(self):
            files.pop(self.path.rsplit("/", 1)[-1], None)
            self.reply(204)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Dav)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("BACKUP_WEBDAV_URL", f"http://127.0.0.1:{server.server_port}/dav/")
    try:
        run_id = await backup_schedule._start_run("schedule", "webdav")
        await backup_schedule._perform_run(run_id, "schedule", "webdav", 2)
        assert len(files) == 4 and set(KEEP) | {OLD[2]} <= set(files)
        uploaded = next(n for n in files if n not in OLD + KEEP)
        assert gzip.decompress(files[uploaded]) == b"SELECT 1;\n"

        fail.append(True)
        before = set(files)
        background = BackgroundTasks()
        await db.execute("UPDATE backup_settings SET destination = 'webdav'")
        await backup_schedule.run_now(background)
        with pytest.raises(HTTPException):
            await backup_schedule.run_now(background)
        await background()
        assert set(files) == before
        run = (await backup_schedule.list_runs())["runs"][0]
        assert run["status"] == "failed" and "507" in run["error"]
    finally:
        server.shutdown()


@pytest.mark.asyncio
async def test_feed_health_and_retry(db, seeded):
    request = SimpleNamespace(state=SimpleNamespace(user={"id": seeded["user_id"]}))
    feed = seeded["feed_id"]

    async def health():
        return (await feed_health.feed_health(request))["feeds"][0]

    assert (await health())["status"] == "stale"
    await db.execute(
        "INSERT INTO articles (title, link, feed_id, user_id, published_datetime) "
        "VALUES ('a', 'https://example.com/a', $1, $2, NOW())",
        feed,
        seeded["user_id"],
    )
    item = await health()
    assert (item["status"], item["articles_7d"]) == ("ok", 1)

    await db.execute(
        "UPDATE feeds SET parsing_error_count = 10, parsing_error_msg = repeat('e', 400)"
    )
    item = await health()
    assert item["status"] == "failing" and item["gave_up"] and len(item["error"]) == 300

    stranger = SimpleNamespace(state=SimpleNamespace(user={"id": seeded["user_id"] + 1}))
    with pytest.raises(HTTPException) as error:
        await feed_health.retry_feed(feed, stranger)
    assert error.value.status_code == 404

    await feed_health.retry_feed(feed, request)
    assert (await health())["error_count"] == 0
    await db.execute('UPDATE feeds SET "isActive" = false')
    assert (await health())["status"] == "paused"
