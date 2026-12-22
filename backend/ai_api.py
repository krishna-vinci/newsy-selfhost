"""AI settings, usage, status, preview and feedback endpoints."""

import logging

from fastapi import APIRouter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["ai_api"])

