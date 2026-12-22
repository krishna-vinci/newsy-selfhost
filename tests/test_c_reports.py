import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException

import backend
from backend import notifications, report_scheduler, reports

# test_external_api_v2 stubs backend.reports if nothing has imported it yet;
# don't let collection order decide that.
del sys.modules["backend.reports"], backend.reports

UTC = timezone.utc


def at(*args, tz=UTC):
    return datetime(*args, tzinfo=tz).astimezone(UTC)


def sched(hour, minute=0, kind="daily", weekday=0):
    return {"schedule_type": kind, "schedule_hour": hour, "schedule_minute": minute, "weekday": weekday}


def test_next_run_dst_and_timezone():
    berlin = "Europe/Berlin"
    # 2026-03-29 02:30 does not exist; it fires once, just after the gap.
    first = report_scheduler.next_run(sched(2, 30), berlin, at(2026, 3, 28, 12))
    assert first == at(2026, 3, 29, 1, 30)
    assert report_scheduler.next_run(sched(2, 30), berlin, first) == at(2026, 3, 30, 0, 30)
    # 2026-10-25 02:30 happens twice; only the first counts.
    first = report_scheduler.next_run(sched(2, 30), berlin, at(2026, 10, 24, 12))
    assert first == at(2026, 10, 25, 0, 30)
    assert report_scheduler.next_run(sched(2, 30), berlin, first) == at(2026, 10, 26, 1, 30)
    assert report_scheduler.next_run(sched(8), "Asia/Kolkata", at(2026, 1, 1)) == at(2026, 1, 1, 2, 30)


def test_next_run_weekday():
    # 2026-12-22 is a Tuesday; weekday 0 is Monday.
    now = at(2026, 12, 22, 12)
    assert report_scheduler.next_run(sched(9, kind="weekly"), "UTC", now) == at(2026, 12, 28, 9)
    assert report_scheduler.next_run(sched(9, kind="weekly", weekday=4), "UTC", now) == at(2026, 12, 25, 9)


@pytest.fixture
def env(seeded, db, tmp_path, monkeypatch):
    monkeypatch.setattr(reports, "REPORTS_DIR", tmp_path)
    notices = []

    async def notify(user_id, category_id, title, *args, **kwargs):
        notices.append(title)
        return True

    for name in ("deliver_notification", "send_telegram_notification", "send_web_push_notification"):
        monkeypatch.setattr(notifications, name, notify)
    return SimpleNamespace(db=db, notices=notices, **seeded)


def request(user_id):
    return SimpleNamespace(state=SimpleNamespace(user={"id": user_id}))


@pytest.fixture(autouse=True)
def fake_auth(monkeypatch):
    monkeypatch.setattr(reports, "require_request_user", lambda r: r.state.user)


async def add_schedule(env, **fields):
    body = reports.ScheduleIn(category_ids=[env.category_id], schedule_hour=7, **fields)
    created = await reports._save(env.user_id, body)
    return created["id"]


async def add_article(env, title, published, group=None, ingested=None):
    return await env.db.fetchval(
        "INSERT INTO articles (user_id, category_id, feed_id, title, link, published_datetime, "
        "story_group_id, source, ingested_at) VALUES ($1,$2,$3,$4,$5,$6,$7::uuid,$4,$8) RETURNING id",
        env.user_id, env.category_id, env.feed_id, title, f"https://e.com/{title}", published, group,
        ingested or published,
    )


async def make_due(env, schedule_id, when):
    await env.db.execute("UPDATE report_schedules SET next_run_at=$1 WHERE id=$2", when, schedule_id)


async def runs(env):
    return await env.db.fetch("SELECT * FROM report_runs ORDER BY id")


@pytest.mark.asyncio
async def test_catch_up_once_no_double_run_and_contiguous_periods(env):
    now = datetime.now(UTC)
    sid = await add_schedule(env)
    last = now - timedelta(days=5)
    await env.db.execute("UPDATE report_schedules SET last_period_end=$1 WHERE id=$2", last, sid)
    await make_due(env, sid, now - timedelta(days=4))
    await add_article(env, "old", now - timedelta(days=3))

    await asyncio.gather(report_scheduler.run_due(now), report_scheduler.run_due(now))
    (run,) = await runs(env)
    assert (run["status"], run["article_count"]) == ("success", 1)
    assert (run["period_start"], run["period_end"]) == (last, now)

    later = now + timedelta(days=1, hours=1)
    await report_scheduler.run_due(later)
    second = (await runs(env))[1]
    assert second["period_start"] == now
    assert second["status"] == "empty" and second["filename"] is None
    await report_scheduler.run_due(later + timedelta(minutes=1))
    assert len(await runs(env)) == 2


@pytest.mark.asyncio
async def test_retry_backoff_then_failure_notice(env, monkeypatch):
    async def boom(*args):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(reports, "build_report", boom)
    now = datetime.now(UTC)
    sid = await add_schedule(env)
    await make_due(env, sid, now)
    await report_scheduler.run_due(now)
    for delay in (1, 5, 15):
        (run,) = await runs(env)
        assert run["status"] == "retrying"
        assert run["next_retry_at"] == now + timedelta(minutes=delay)
        assert not env.notices
        now = run["next_retry_at"]
        await report_scheduler.run_due(now)
    (run,) = await runs(env)
    assert (run["status"], run["attempts"], run["error"]) == ("failed", 4, "Report generation failed")
    assert env.notices == ["Report failed"]


@pytest.mark.asyncio
async def test_stale_running_recovered_and_delivery_failure_ignored(env, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("telegram down")

    monkeypatch.setattr(notifications, "send_telegram_notification", broken)
    now = datetime.now(UTC)
    sid = await add_schedule(env, deliver_telegram=True)
    await add_article(env, "a", now - timedelta(hours=1))
    await make_due(env, sid, now)
    assert await report_scheduler._claim_due(now)  # process dies here
    await report_scheduler.run_due(now + timedelta(minutes=5))
    assert (await runs(env))[0]["status"] == "running"
    await report_scheduler.run_due(now + timedelta(minutes=31))
    (run,) = await runs(env)
    assert (run["status"], run["attempts"]) == ("success", 2)


@pytest.mark.asyncio
async def test_timezone_change_moves_next_run(env):
    sid = await add_schedule(env)

    async def local_hour(tz):
        value = await env.db.fetchval("SELECT next_run_at FROM report_schedules WHERE id=$1", sid)
        return value.astimezone(ZoneInfo(tz)).hour

    assert await local_hour("Europe/Berlin") == 7
    await env.db.execute("UPDATE user_preferences SET timezone='Asia/Tokyo'")
    await report_scheduler.run_due()
    assert await local_hour("Asia/Tokyo") == 7


@pytest.mark.asyncio
async def test_grouping_ai_order_briefing_and_underscore_names(env, monkeypatch):
    now = datetime.now(UTC)
    group = "11111111-1111-1111-1111-111111111111"
    await env.db.execute("UPDATE categories SET name='a_b_c', ai_enabled=true")
    first = await add_article(env, "plain", now - timedelta(hours=1), group)
    await add_article(env, "dupe", now - timedelta(hours=2), group)
    top = await add_article(env, "top", now - timedelta(hours=3))
    bad = await add_article(env, "rejected", now - timedelta(hours=1))
    for article, status, important in ((top, "match", 0.9), (bad, "reject", 0.9), (first, "match", 0.1)):
        await env.db.execute(
            "INSERT INTO article_ai_decisions (article_id, category_id, user_id, prompt_hash, status, important) "
            "VALUES ($1,$2,$3,'h',$4,$5)", article, env.category_id, env.user_id, status, important,
        )
    prompts = []

    async def complete(system, prompt, **kwargs):
        prompts.append(prompt)
        return SimpleNamespace(text="BRIEF")

    from backend import ai_client

    monkeypatch.setattr(ai_client, "complete", complete)
    body = reports.ScheduleIn(category_ids=[env.category_id], ai_briefing=True)
    preview = await reports.preview_report(body, request(env.user_id))
    text = preview["markdown"]
    assert preview["article_count"] == 3 and "rejected" not in text
    assert text.index("BRIEF") < text.index("1. top") < text.index("2. plain")
    assert "Also covered by:** [dupe]" in text
    assert "<articles>" in prompts[0]

    async def fail(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr(ai_client, "complete", fail)
    assert "briefing unavailable" in (await reports.preview_report(body, request(env.user_id)))["markdown"]

    one = reports.write_report(env.user_id, "a_b_c", "daily", "x", "Europe/Berlin")
    two = reports.write_report(env.user_id, "a_b_c", "daily", "y", "Europe/Berlin")
    assert one != two
    listed = reports.list_user_report_files(env.user_id)
    assert {f["category"] for f in listed} == {"a_b_c"} and len(listed) == 2


@pytest.mark.asyncio
async def test_saved_search_and_isolation(env, monkeypatch):
    main = SimpleNamespace(_saved_search_badge_terms=lambda query: [query])
    monkeypatch.setitem(sys.modules, "backend.main", main)
    now = datetime.now(UTC)
    await add_article(env, "rocket launch", now - timedelta(hours=1))
    search = await env.db.fetchval(
        "INSERT INTO saved_searches (user_id, name, query_text, query_dsl) VALUES ($1,'space','rocket','rocket') RETURNING id",
        env.user_id,
    )
    body = reports.ScheduleIn(saved_search_ids=[search])
    preview = await reports.preview_report(body, request(env.user_id))
    assert preview["article_count"] == 1

    other = await env.db.fetchval(
        "INSERT INTO users (username, email, password_hash, role) VALUES ('bob','b@e.com','x','user') RETURNING id"
    )
    sid = await add_schedule(env)
    for call in (
        reports.preview_report(body, request(other)),
        reports.preview_report(reports.ScheduleIn(category_ids=[env.category_id]), request(other)),
        reports.update_schedule(sid, reports.ScheduleIn(enabled=False), request(other)),
        reports.delete_schedule(sid, request(other)),
        reports.run_schedule_now(sid, request(other)),
    ):
        with pytest.raises(HTTPException):
            await call
    assert json.loads((await reports.get_schedules(request(other))).body) == []
    assert json.loads((await reports.list_runs(request(other), None, 30)).body) == []


@pytest.mark.asyncio
async def test_old_body_and_manual_run_leave_schedule_alone(env):
    old = reports.ScheduleIn(category="Tech", schedule_type="daily", schedule_hour=6)
    sid = json.loads((await reports.create_schedule(old, request(env.user_id))).body)["id"]
    before = await env.db.fetchrow("SELECT * FROM report_schedules WHERE id=$1", sid)
    response = await reports.run_schedule_now(sid, request(env.user_id))
    assert response.status_code == 202
    await asyncio.gather(*reports._manual_tasks)
    after = await env.db.fetchrow("SELECT * FROM report_schedules WHERE id=$1", sid)
    assert (await runs(env))[0]["status"] == "empty"
    assert after["next_run_at"] == before["next_run_at"] and after["last_period_end"] is None
    toggled = await reports.update_schedule(
        sid, reports.ScheduleIn(category="Tech", enabled=False), request(env.user_id)
    )
    assert json.loads(toggled.body)["schedule_hour"] == 6


@pytest.mark.asyncio
async def test_article_fetched_after_a_report_lands_in_the_next_one(env):
    now = datetime.now(UTC)
    sid = await add_schedule(env)
    schedule = await env.db.fetchrow("SELECT * FROM report_schedules WHERE id=$1", sid)
    await add_article(env, "late", now - timedelta(minutes=5), ingested=now + timedelta(minutes=5))
    await add_article(env, "back-catalogue", now - timedelta(days=90), ingested=now + timedelta(minutes=5))

    before = await reports.build_report(env.user_id, schedule, now - timedelta(days=1), now)
    after = await reports.build_report(env.user_id, schedule, now, now + timedelta(days=1))
    assert before["article_count"] == 0
    assert after["article_count"] == 1 and "late" in after["markdown"]
