"""Decide what a request outcome says about the PROXY (vs. the target website).

The rule of thumb is deliberately conservative - a proxy is only blamed for
things only a proxy can cause:

    PROXY_FAULT   407 from the proxy, proxy unreachable / refused / connect timeout
    BLOCK_SIGNAL  403, 429, or a small "verify you are human" interstitial page.
                  Never acted on from a single occurrence (see PROXY_BLOCK_THRESHOLD).
    NEUTRAL       says nothing reliable: 502/503/504 (proxy gateway OR target), target DNS /
                  SSL errors, read timeouts, tunnel errors, anything unrecognised
    SUCCESS       the proxy delivered an answer. This INCLUDES 404/410/401/5xx-from-origin:
                  those are the target's response, proof the proxy works.
"""

from __future__ import annotations

import re
from typing import Optional

from .models import Outcome

_INTERSTITIAL_PHRASES = (
    "verify you are human", "checking your browser before accessing", "cf-browser-verification",
    "attention required! | cloudflare", "px-captcha", "captcha-delivery", "unusual traffic from your computer",
    "are you a robot", "ddos protection by", "enable javascript and cookies to continue",
    "challenge-platform", "request unsuccessful. incapsula",
)
_INTERSTITIAL_MAX_BYTES = 20_000  # real pages are bigger; challenge pages are tiny
_PROXY_BROWSER_ERRORS = ("err_proxy_connection_failed", "err_proxy_auth", "err_proxy_certificate",
                         "err_no_supported_proxies")
_TUNNEL_5XX = re.compile(r"tunnel connection failed:\s*50[234]", re.I)


def looks_like_block_interstitial(html: Optional[str], status: Optional[int]) -> bool:
    """True for a small challenge / access-denied page. Conservative on purpose: a contact page that
    merely embeds reCAPTCHA is large and does not contain these phrases."""
    if not html or len(html) > _INTERSTITIAL_MAX_BYTES:
        return False
    if status is not None and status not in (200, 403, 429, 503):
        return False
    low = html.lower()
    return any(p in low for p in _INTERSTITIAL_PHRASES)


def classify_status(status: Optional[int], html: Optional[str] = None) -> Outcome:
    if status is None:
        return Outcome.NEUTRAL
    if status == 407:
        return Outcome.PROXY_FAULT
    if status in (403, 429):
        return Outcome.BLOCK_SIGNAL
    if status in (502, 503, 504):
        # A proxy answers 502/504 when IT cannot reach the target; an origin answers 503 when overloaded.
        # Either way it is not evidence against this proxy - unless it is a challenge page.
        return Outcome.BLOCK_SIGNAL if looks_like_block_interstitial(html, status) else Outcome.NEUTRAL
    if looks_like_block_interstitial(html, status):
        return Outcome.BLOCK_SIGNAL
    return Outcome.SUCCESS


def classify_exception(exc: BaseException) -> Outcome:
    """Classify an exception raised by a request that WAS sent through a proxy."""
    reason = getattr(exc, "fetch_reason", None)  # set by the browser / Scrapy fetchers
    if reason in ("proxy_error", "proxy_auth_failed"):
        return Outcome.PROXY_FAULT

    text = f"{type(exc).__name__} {exc}".lower()
    if any(code in text for code in _PROXY_BROWSER_ERRORS):
        return Outcome.PROXY_FAULT

    try:
        import requests
        if isinstance(exc, requests.exceptions.ProxyError):
            # "Tunnel connection failed: 502" = the proxy could not reach the target (not the proxy's fault).
            return Outcome.NEUTRAL if _TUNNEL_5XX.search(str(exc)) else Outcome.PROXY_FAULT
        if isinstance(exc, requests.exceptions.ConnectTimeout):
            return Outcome.PROXY_FAULT  # the TCP connect of a proxied request is to the proxy
        if isinstance(exc, requests.exceptions.ConnectionError) and "proxy" in text:
            return Outcome.PROXY_FAULT
    except ImportError:  # pragma: no cover
        pass
    try:
        import httpx
        if isinstance(exc, httpx.ProxyError):
            return Outcome.NEUTRAL if _TUNNEL_5XX.search(str(exc)) else Outcome.PROXY_FAULT
        if isinstance(exc, httpx.ConnectTimeout):
            return Outcome.PROXY_FAULT
    except ImportError:  # pragma: no cover
        pass
    return Outcome.NEUTRAL
