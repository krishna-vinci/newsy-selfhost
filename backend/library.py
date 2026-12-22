"""Tags and notes on articles."""

import logging

from fastapi import APIRouter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/library", tags=["library"])

