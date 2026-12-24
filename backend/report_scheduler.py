"""Runs due report schedules: catch-up, retries, history and delivery."""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from backend import database, notifications, reports
from backend.timezone_catalog import normalize_timezone

logger = logging.getLogger(__name__)

RETRY_DELAYS = [timedelta(minutes=m) for m in (1, 5, 15)]
STALE_AFTER = timedelta(minutes=30)
FIRST_PERIOD = {"daily": timedelta(days=1), "weekly": timedelta(days=7)}
MAX_GAP = timedelta(days=31)


def next_run(schedule, tz: str, after: datetime) -> datetime:
    """First scheduled instant strictly after `after`, in UTC.

    fold=0 means an ambiguous local time fires on its first occurrence only,
    and a nonexistent one fires just after the spring-forward gap."""
    zone = ZoneInfo(normalize_timezone(tz))
    day = after.astimezone(zone).date() - timedelta(days=1)
    while True:
        if schedule["schedule_type"] != "weekly" or day.weekday() == schedule["weekday"]:
            candidate = datetime(
                day.year,
                day.month,
                day.day,
                schedule["schedule_hour"] or 0,
                schedule["schedule_minute"] or 0,
                tzinfo=zone,
            ).astimezone(timezone.utc)
            if candidate > after:
                return candidate
        day += timedelta(days=1)


def period_for(schedule, now: datetime) -> tuple[datetime, datetime]:
    start = schedule["last_period_end"] or now - FIRST_PERIOD[schedule["schedule_type"]]
    return max(start, now - MAX_GAP), now


async def run_due(now: Optional[datetime] = None) -> None:
    """Called every minute by the scheduler in main.py."""
    now = now or datetime.now(timezone.utc)
    await _refresh_next_runs(now)
    # Claim one at a time so a slow report never leaves others marked running.
    while run := await _claim_retry(now) or await _claim_due(now):
        await execute(run, now)


async def _refresh_next_runs(now: datetime) -> None:
    """Fill missing next_run_at, and follow timezone or schedule changes made
    elsewhere. Due rows are left alone so they still run."""
    conn = await database.get_db_connection()
    try:
        rows = await conn.fetch(
            """
            SELECT s.*, p.timezone FROM report_schedules s
            LEFT JOIN user_preferences p ON p.user_id = s.user_id
            WHERE s.enabled AND s.user_id IS NOT NULL
              AND (s.next_run_at IS NULL OR s.next_run_at > $1)
            """,
            now,
        )
        for row in rows:
            expected = next_run(row, row["timezone"], now)
            if row["next_run_at"] != expected:
                await conn.execute(
                    "UPDATE report_schedules SET next_run_at = $1 "
                    "WHERE id = $2 AND next_run_at IS NOT DISTINCT FROM $3",
                    expected,
                    row["id"],
                    row["next_run_at"],
                )
    finally:
        await database.release_db_connection(conn)


async def _claim_due(now: datetime):
    conn = await database.get_db_connection()
    try:
        while True:
            async with conn.transaction():
                schedule = await conn.fetchrow(
                    """
                    SELECT s.*, p.timezone FROM report_schedules s
                    LEFT JOIN user_preferences p ON p.user_id = s.user_id
                    WHERE s.enabled AND s.user_id IS NOT NULL AND s.next_run_at <= $1
                      AND NOT EXISTS (
                          SELECT 1 FROM report_runs r WHERE r.schedule_id = s.id
                            AND r.trigger = 'schedule' AND r.status IN ('running', 'retrying'))
                    ORDER BY s.next_run_at LIMIT 1
                    FOR UPDATE OF s SKIP LOCKED
                    """,
                    now,
                )
                if not schedule:
                    return None
                run = await insert_run(
                    conn, schedule, schedule["next_run_at"], now, "schedule"
                )
                await conn.execute(
                    "UPDATE report_schedules SET next_run_at = $1 WHERE id = $2",
                    next_run(schedule, schedule["timezone"], now),
                    schedule["id"],
                )
            if run:
                return run
    finally:
        await database.release_db_connection(conn)


async def insert_run(conn, schedule, scheduled_for, now, trigger):
    start, end = period_for(schedule, now)
    return await conn.fetchrow(
        """
        INSERT INTO report_runs (schedule_id, user_id, scheduled_for, period_start,
                                 period_end, status, trigger, attempts, started_at)
        VALUES ($1, $2, $3, $4, $5, 'running', $6, 1, $7)
        ON CONFLICT (schedule_id, scheduled_for) DO NOTHING
        RETURNING *
        """,
        schedule["id"],
        schedule["user_id"],
        scheduled_for,
        start,
        end,
        trigger,
        now,
    )


async def _claim_retry(now: datetime):
    """A due retry, or a run whose process died while it was 'running'."""
    conn = await database.get_db_connection()
    try:
        return await conn.fetchrow(
            """
            UPDATE report_runs SET status = 'running', attempts = attempts + 1,
                   started_at = $1, next_retry_at = NULL
            WHERE id = (
                SELECT id FROM report_runs
                WHERE (status = 'retrying' AND next_retry_at <= $1)
                   OR (status = 'running' AND started_at < $2)
                ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING *
            """,
            now,
            now - STALE_AFTER,
        )
    finally:
        await database.release_db_connection(conn)


async def execute(run, now: Optional[datetime] = None) -> None:
    """Generate one claimed run, record the outcome, then deliver it."""
    now = now or datetime.now(timezone.utc)
    # A process that keeps dying mid-run must not be retried forever.
    if run["attempts"] > len(RETRY_DELAYS) + 1:
        await _fail(run, "Report generation did not finish", now)
        return
    try:
        conn = await database.get_db_connection()
        try:
            schedule = await conn.fetchrow(
                "SELECT * FROM report_schedules WHERE id = $1 AND user_id = $2",
                run["schedule_id"],
                run["user_id"],
            )
        finally:
            await database.release_db_connection(conn)
        if not schedule:
            return
        report = await reports.build_report(
            run["user_id"], schedule, run["period_start"], run["period_end"]
        )
        filename = None
        if report["article_count"]:
            filename = reports.write_report(
                run["user_id"], report["label"], schedule["schedule_type"],
                report["markdown"], report["timezone"],
            )
    except Exception as exc:
        logger.exception("Report run %s failed", run["id"])
        await _fail(run, str(exc), now)
        return

    status = "success" if filename else "empty"
    conn = await database.get_db_connection()
    try:
        async with conn.transaction():
            finished = await conn.fetchval(
                """
                UPDATE report_runs SET status = $1, article_count = $2, filename = $3,
                       error = NULL, finished_at = NOW()
                WHERE id = $4 AND attempts = $5 RETURNING id
                """,
                status,
                report["article_count"],
                filename,
                run["id"],
                run["attempts"],
            )
            if finished and run["trigger"] == "schedule":
                await conn.execute(
                    "UPDATE report_schedules SET last_period_end = "
                    "GREATEST(last_period_end, $1) WHERE id = $2",
                    run["period_end"],
                    run["schedule_id"],
                )
    finally:
        await database.release_db_connection(conn)

    if finished and filename:
        await _deliver(schedule, report)


async def _deliver(schedule, report) -> None:
    title = f"Report ready: {schedule['name'] or report['label']}"
    body = f"{report['article_count']} articles"
    if report["briefing"]:
        body = f"{report['briefing']}\n\n{body}"
    link = notifications.build_app_link("/reports")
    for wanted, send in (
        (schedule["deliver_telegram"], notifications.send_telegram_notification),
        (schedule["deliver_push"], notifications.send_web_push_notification),
    ):
        if not wanted:
            continue
        try:
            if not await send(schedule["user_id"], None, title, body, link):
                logger.warning("Report delivery for schedule %s not sent", schedule["id"])
        except Exception:
            logger.exception("Report delivery for schedule %s failed", schedule["id"])


async def _fail(run, error: str, now: datetime) -> None:
    retry = run["attempts"] <= len(RETRY_DELAYS)
    conn = await database.get_db_connection()
    try:
        updated = await conn.fetchval(
            """
            UPDATE report_runs SET status = $1, next_retry_at = $2, error = $3,
                   finished_at = $4
            WHERE id = $5 AND attempts = $6 RETURNING id
            """,
            "retrying" if retry else "failed",
            now + RETRY_DELAYS[run["attempts"] - 1] if retry else None,
            # The run history is shown to the user: no internal detail there.
            "Report generation failed" if error else None,
            None if retry else now,
            run["id"],
            run["attempts"],
        )
    finally:
        await database.release_db_connection(conn)
    if updated and not retry:
        try:
            await notifications.deliver_notification(
                run["user_id"],
                None,
                "Report failed",
                "A scheduled report could not be generated. See the Reports page.",
                notifications.build_app_link("/reports"),
                kind="system",
            )
        except Exception:
            logger.exception("Could not send failure notice for run %s", run["id"])
