"""Feed request outcomes back to the ProxyManager. Never raises, never logs credentials.

Every engine reports through these two functions, so classification (what counts as a proxy
fault vs. a target-site response) lives in ``classify.py`` and nowhere else.
"""

from __future__ import annotations

from typing import Optional
from urllib.parse import urlsplit

from .classify import classify_exception, classify_status
from .manager import get_proxy_manager
from .models import Outcome, ProxyEndpoint


def _host(url: Optional[str]) -> str:
    try:
        return urlsplit(url or "").hostname or ""
    except ValueError:
        return ""


def _dispatch(proxy: ProxyEndpoint, outcome: Outcome, project_id: Optional[str], url: Optional[str]) -> None:
    try:
        manager = get_proxy_manager()
        if outcome is Outcome.SUCCESS:
            manager.report_success(proxy, project_id)
        elif outcome in (Outcome.PROXY_FAULT, Outcome.BLOCK_SIGNAL):
            manager.report_failure(proxy, outcome, project_id=project_id, host=_host(url))
        # NEUTRAL: deliberately nothing - the outcome says nothing reliable about the proxy
    except Exception:
        pass  # health bookkeeping must never break a fetch


def record_response(proxy: Optional[ProxyEndpoint], status: Optional[int], html: Optional[str] = None,
                    url: Optional[str] = None, project_id: Optional[str] = None,
                    count_blocks: bool = True) -> Outcome:
    """A response arrived through ``proxy`` (no-op for direct connections).

    ``count_blocks=False`` for requests to hosts that are not the audited site (e.g. the broken-link
    checker HEADing third-party links): social networks answer bots with 403/429/999 as a matter of
    course, which says nothing about whether this IP is burned for the project's own site."""
    if proxy is None:
        return Outcome.NEUTRAL
    outcome = classify_status(status, html)
    if outcome is Outcome.BLOCK_SIGNAL and not count_blocks:
        outcome = Outcome.NEUTRAL
    _dispatch(proxy, outcome, project_id, url)
    return outcome


def record_exception(proxy: Optional[ProxyEndpoint], exc: BaseException, url: Optional[str] = None,
                     project_id: Optional[str] = None, proxy_faults_reported_elsewhere: bool = False) -> Outcome:
    """A request through ``proxy`` raised. ``proxy_faults_reported_elsewhere``: the local relay (Selenium)
    already reports faults it sees, so the browser's generic network error must not count twice."""
    if proxy is None:
        return Outcome.NEUTRAL
    outcome = classify_exception(exc)
    if proxy_faults_reported_elsewhere and outcome is Outcome.PROXY_FAULT:
        outcome = Outcome.NEUTRAL
    _dispatch(proxy, outcome, project_id, url)
    return outcome
