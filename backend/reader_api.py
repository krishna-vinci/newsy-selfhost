"""Google Reader compatible API for mobile reader apps."""

import logging

from fastapi import APIRouter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/greader", tags=["reader_api"])

