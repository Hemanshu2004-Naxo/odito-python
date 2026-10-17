"""Logo candidate verification API.

POST /api/verify-logo-candidates  { "urls": [ ... up to 6 ... ] }

Called by the Node backend while it assembles evidence for an Organization-schema
recommendation. Every URL here came from a customer website and is untrusted: the
actual fetching (DNS pinning, redirect re-validation, size cap) lives in
api.image_probe / api.safe_fetch, not here.
"""

import asyncio
import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter
from pydantic import BaseModel

from api.image_probe import ImageProbe, probe_image

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_CANDIDATES = 6
PER_URL_DEADLINE = 15.0   # total wall-clock per candidate, across all redirect hops
CONCURRENCY = 3


class LogoVerificationRequest(BaseModel):
    urls: List[str]


class LogoVerificationResponse(BaseModel):
    success: bool
    data: Optional[Dict[str, Any]] = None
    message: Optional[str] = None
    error: Optional[str] = None


async def verify_urls(urls: List[str], *, prober=probe_image) -> List[ImageProbe]:
    seen, unique = set(), []
    for u in urls:
        if isinstance(u, str) and u.strip() and u.strip() not in seen:
            seen.add(u.strip())
            unique.append(u.strip())
    unique = unique[:MAX_CANDIDATES]
    sem = asyncio.Semaphore(CONCURRENCY)

    async def one(u: str) -> ImageProbe:
        async with sem:
            try:
                return await asyncio.wait_for(prober(u), timeout=PER_URL_DEADLINE)
            except asyncio.TimeoutError:
                return ImageProbe(url=u, ok=False, status="timeout", reason="The server did not respond in time")

    return list(await asyncio.gather(*(one(u) for u in unique)))


@router.post("/api/verify-logo-candidates", response_model=LogoVerificationResponse)
async def verify_logo_candidates(request: LogoVerificationRequest):
    if not request.urls:
        return LogoVerificationResponse(success=False, error="no_urls", message="At least one URL is required")
    try:
        results = await verify_urls(request.urls)
        return LogoVerificationResponse(success=True, data={"results": [r.to_dict() for r in results]})
    except Exception:
        logger.exception("[LOGO_VERIFICATION] Unexpected error")
        return LogoVerificationResponse(success=False, error="verification_failed", message="Logo verification failed")
