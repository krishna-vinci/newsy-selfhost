"""Runs due report schedules: catch-up, retries, history and delivery."""

import logging

logger = logging.getLogger(__name__)


async def run_due() -> None:
    """Called every minute by the scheduler in main.py."""
