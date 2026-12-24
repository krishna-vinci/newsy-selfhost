"""Scheduled backups with retention and off-site upload."""

import asyncio
import logging
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel, Field

from backend import backup_restore, database, notifications
from backend.config import Config

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/backups", tags=["backup_schedule"])

# Retention only ever deletes names matching this; manual backups don't
SCHEDULED_NAME_RE = re.compile(r"backup_\d{8}_\d{6}(_\d+)?_scheduled\.sql\.gz")

REQUIRED_ENV = {
    "local": [],
    "s3": ["BACKUP_S3_BUCKET", "BACKUP_S3_ACCESS_KEY", "BACKUP_S3_SECRET_KEY"],
    "webdav": ["BACKUP_WEBDAV_URL"],
}


class ScheduleSettings(BaseModel):
    enabled: bool
    hour: int = Field(ge=0, le=23)
    minute: int = Field(ge=0, le=59)
    timezone: str
    retention_count: int = Field(ge=1, le=365)
    destination: Literal["local", "s3", "webdav"]


def _missing_env(destination: str) -> list[str]:
    return [name for name in REQUIRED_ENV[destination] if not os.getenv(name)]


def next_run(hour: int, minute: int, tz: str, after: datetime) -> datetime:
    """First hour:minute in `tz` strictly after `after`, as UTC.

    A time skipped by DST runs an hour later; a repeated one runs once.
    """
    zone = ZoneInfo(tz)
    day = after.astimezone(zone).date()
    while True:
        candidate = datetime.combine(day, time(hour, minute), tzinfo=zone)
        if candidate.astimezone(timezone.utc) > after:
            return candidate.astimezone(timezone.utc)
        day += timedelta(days=1)


# --- Off-site destinations ---


def _s3_client():
    import boto3

    client = boto3.client(
        "s3",
        endpoint_url=os.getenv("BACKUP_S3_ENDPOINT") or None,
        region_name=os.getenv("BACKUP_S3_REGION") or None,
        aws_access_key_id=os.getenv("BACKUP_S3_ACCESS_KEY"),
        aws_secret_access_key=os.getenv("BACKUP_S3_SECRET_KEY"),
    )
    prefix = os.getenv("BACKUP_S3_PREFIX", "").strip("/")
    return client, os.getenv("BACKUP_S3_BUCKET"), f"{prefix}/" if prefix else ""


def _upload_s3(path: Path) -> None:
    client, bucket, prefix = _s3_client()
    client.upload_file(str(path), bucket, prefix + path.name)


def _prune_s3(keep: int) -> None:
    client, bucket, prefix = _s3_client()
    names = []
    for page in client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=prefix
    ):
        for item in page.get("Contents", []):
            name = item["Key"][len(prefix) :]
            if SCHEDULED_NAME_RE.fullmatch(name):
                names.append(name)
    for name in sorted(names, reverse=True)[keep:]:
        client.delete_object(Bucket=bucket, Key=prefix + name)


def _webdav_client() -> httpx.AsyncClient:
    username = os.getenv("BACKUP_WEBDAV_USERNAME")
    auth = (username, os.getenv("BACKUP_WEBDAV_PASSWORD", "")) if username else None
    return httpx.AsyncClient(auth=auth, timeout=httpx.Timeout(600, connect=30))


def _webdav_url(name: str = "") -> str:
    return os.getenv("BACKUP_WEBDAV_URL", "").rstrip("/") + "/" + quote(name)


async def _file_chunks(path: Path):
    with path.open("rb") as handle:
        while chunk := await asyncio.to_thread(handle.read, 1024 * 1024):
            yield chunk


async def _upload_webdav(path: Path) -> None:
    async with _webdav_client() as client:
        try:
            response = await client.put(
                _webdav_url(path.name),
                content=_file_chunks(path),
                headers={"Content-Length": str(path.stat().st_size)},
            )
            response.raise_for_status()
        except httpx.HTTPError:
            # Don't leave a truncated file looking like a backup
            try:
                await client.delete(_webdav_url(path.name))
            except httpx.HTTPError:
                pass
            raise


async def _prune_webdav(keep: int) -> None:
    async with _webdav_client() as client:
        response = await client.request("PROPFIND", _webdav_url(), headers={"Depth": "1"})
        response.raise_for_status()
        names = set()
        for href in ET.fromstring(response.content).iter("{DAV:}href"):
            name = unquote((href.text or "").rstrip("/").rsplit("/", 1)[-1])
            if SCHEDULED_NAME_RE.fullmatch(name):
                names.add(name)
        for name in sorted(names, reverse=True)[keep:]:
            (await client.delete(_webdav_url(name))).raise_for_status()


def _prune_local(keep: int) -> None:
    names = sorted(
        (
            path.name
            for path in backup_restore.BACKUPS_DIR.iterdir()
            if SCHEDULED_NAME_RE.fullmatch(path.name)
        ),
        reverse=True,
    )
    for name in names[keep:]:
        (backup_restore.BACKUPS_DIR / name).unlink(missing_ok=True)


async def _prune(destination: str, keep: int) -> None:
    await asyncio.to_thread(_prune_local, keep)
    if destination == "s3":
        await asyncio.to_thread(_prune_s3, keep)
    elif destination == "webdav":
        await _prune_webdav(keep)


# --- Runs ---


def _sanitise(error: Exception) -> str:
    text = str(error) or type(error).__name__
    for secret in (
        Config.DB_PASSWORD,
        os.getenv("BACKUP_S3_ACCESS_KEY"),
        os.getenv("BACKUP_S3_SECRET_KEY"),
        os.getenv("BACKUP_WEBDAV_PASSWORD"),
    ):
        if secret and len(secret) >= 4:
            text = text.replace(secret, "***")
    return re.sub(r"(\w+://)[^/\s]*@", r"\1", text)[:500]


async def _execute_query(method: str, query: str, *args):
    """Run one query on its own connection, so none is held during a backup."""
    conn = await database.get_db_connection()
    try:
        return await getattr(conn, method)(query, *args)
    finally:
        await database.release_db_connection(conn)


async def _start_run(trigger: str, destination: str) -> int:
    return await _execute_query(
        "fetchval",
        "INSERT INTO backup_runs (trigger, status, destination) "
        "VALUES ($1, 'running', $2) RETURNING id",
        trigger,
        destination,
    )


async def _notify_admins(error: str) -> None:
    try:
        admins = await _execute_query(
            "fetch", "SELECT id FROM users WHERE role = 'admin' AND is_active"
        )
        for admin in admins:
            await notifications.deliver_notification(
                admin["id"], None, "Backup failed", error, None, kind="system"
            )
    except Exception:
        logger.exception("Could not notify admins about the failed backup")


async def _perform_run(run_id: int, trigger: str, destination: str, keep: int) -> None:
    filename = size = None
    try:
        missing = _missing_env(destination)
        if missing:
            raise RuntimeError(f"Missing environment variables: {', '.join(missing)}")
        path = await asyncio.to_thread(
            backup_restore.run_pg_dump, scheduled=trigger == "schedule"
        )
        filename, size = path.name, path.stat().st_size
        if destination == "s3":
            await asyncio.to_thread(_upload_s3, path)
        elif destination == "webdav":
            await _upload_webdav(path)
    except Exception as e:
        error = _sanitise(e)
        logger.error("Backup run %s failed: %s", run_id, error)
        await _execute_query(
            "execute",
            "UPDATE backup_runs SET status = 'failed', filename = $2, size_bytes = $3, "
            "error = $4, finished_at = NOW() WHERE id = $1",
            run_id,
            filename,
            size,
            error,
        )
        if trigger == "schedule" and filename:
            # The dump itself worked; don't fill the disk while uploads fail
            await asyncio.to_thread(_prune_local, keep)
        await _notify_admins(error)
        return

    await _execute_query(
        "execute",
        "UPDATE backup_runs SET status = 'success', filename = $2, size_bytes = $3, "
        "finished_at = NOW() WHERE id = $1",
        run_id,
        filename,
        size,
    )
    if trigger == "schedule":
        try:
            await _prune(destination, keep)
        except Exception as e:
            logger.warning("Backup retention failed: %s", _sanitise(e))


async def _fail_stale_runs() -> None:
    await _execute_query(
        "execute",
        "UPDATE backup_runs SET status = 'failed', error = 'Interrupted', "
        "finished_at = NOW() "
        "WHERE status = 'running' AND started_at < NOW() - INTERVAL '2 hours'",
    )


async def run_due() -> None:
    """Called every minute by the scheduler in main.py."""
    await _fail_stale_runs()
    settings = await _execute_query(
        "fetchrow", "SELECT * FROM backup_settings WHERE id = 1 AND enabled"
    )
    if not settings:
        return
    now = datetime.now(timezone.utc)
    due = settings["next_run_at"]
    if due and due > now:
        return
    upcoming = next_run(settings["hour"], settings["minute"], settings["timezone"], now)
    # Compare-and-set: only the process that moves next_run_at runs the backup
    claimed = await _execute_query(
        "fetchval",
        "UPDATE backup_settings SET next_run_at = $1 "
        "WHERE id = 1 AND enabled AND next_run_at IS NOT DISTINCT FROM $2 RETURNING id",
        upcoming,
        due,
    )
    if claimed and due:
        run_id = await _start_run("schedule", settings["destination"])
        await _perform_run(
            run_id, "schedule", settings["destination"], settings["retention_count"]
        )


# --- API (admin only, enforced by the auth middleware) ---


async def _schedule_response() -> dict:
    row = await _execute_query("fetchrow", "SELECT * FROM backup_settings WHERE id = 1")
    data = {name: row[name] for name in ScheduleSettings.model_fields}
    data["next_run_at"] = (
        row["next_run_at"].isoformat() if row["next_run_at"] else None
    )
    data["destinations_available"] = [d for d in REQUIRED_ENV if not _missing_env(d)]
    return data


@router.get("/schedule")
async def get_schedule():
    return await _schedule_response()


@router.put("/schedule")
async def put_schedule(settings: ScheduleSettings):
    try:
        ZoneInfo(settings.timezone)
    except Exception:
        raise HTTPException(status_code=400, detail="Unknown timezone")
    missing = _missing_env(settings.destination)
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Missing environment variables: {', '.join(missing)}",
        )
    upcoming = None
    if settings.enabled:
        upcoming = next_run(
            settings.hour,
            settings.minute,
            settings.timezone,
            datetime.now(timezone.utc),
        )
    await _execute_query(
        "execute",
        "UPDATE backup_settings SET enabled = $1, hour = $2, minute = $3, "
        "timezone = $4, retention_count = $5, destination = $6, next_run_at = $7 "
        "WHERE id = 1",
        settings.enabled,
        settings.hour,
        settings.minute,
        settings.timezone,
        settings.retention_count,
        settings.destination,
        upcoming,
    )
    return await _schedule_response()


@router.post("/schedule/run", status_code=202)
async def run_now(background: BackgroundTasks):
    """Start a backup to the configured destination. Poll /runs for the result."""
    await _fail_stale_runs()
    if await _execute_query(
        "fetchval", "SELECT 1 FROM backup_runs WHERE status = 'running' LIMIT 1"
    ):
        raise HTTPException(status_code=409, detail="A backup is already running")
    settings = await _execute_query(
        "fetchrow", "SELECT * FROM backup_settings WHERE id = 1"
    )
    run_id = await _start_run("manual", settings["destination"])
    background.add_task(
        _perform_run,
        run_id,
        "manual",
        settings["destination"],
        settings["retention_count"],
    )
    return {"run_id": run_id, "status": "running"}


@router.get("/runs")
async def list_runs():
    rows = await _execute_query(
        "fetch", "SELECT * FROM backup_runs ORDER BY started_at DESC, id DESC LIMIT 50"
    )
    return {
        "runs": [
            {
                key: value.isoformat() if isinstance(value, datetime) else value
                for key, value in row.items()
            }
            for row in rows
        ]
    }
