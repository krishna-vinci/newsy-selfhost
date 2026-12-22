"""Scheduled backups with retention and off-site upload."""

import logging

from fastapi import APIRouter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/backups", tags=["backup_schedule"])


async def run_due() -> None:
    """Called every minute by the scheduler in main.py."""
