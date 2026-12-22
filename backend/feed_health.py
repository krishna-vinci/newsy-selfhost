"""Which feeds are failing, stale or paused."""

import logging

from fastapi import APIRouter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/feed-health", tags=["feed_health"])

