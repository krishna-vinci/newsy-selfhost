"""Newsletters as feeds, read from an IMAP inbox."""

import logging

from fastapi import APIRouter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/newsletters", tags=["newsletters"])


async def run_due() -> None:
    """Called every minute by the scheduler in main.py."""
