"""Shared building blocks for the fetch fallback chain.

    Requests -> Playwright -> Selenium -> Scrapy -> final failure

The chain itself lives in ``fetcher.fetch_html_ex()``. This module holds the
engine-agnostic pieces so ``fetcher.py`` stays readable and so the pieces can
be unit-tested without importing any browser/crawler dependency:

* ``FetchResult`` / ``FetchAttempt`` - the normalized result every engine maps
  into. ``FetchResult.as_tuple()`` yields the historical 5-tuple that
  ``fetch_html()`` has always returned, so downstream callers are unchanged.
* ``FetchFailedError`` - the aggregated failure raised when every engine failed.
  Keeps each layer's reason and the original (first) exception.
* ``status_requires_fallback`` - which HTTP statuses count as a *failed* fetch
  (as opposed to a legitimate answer from the site such as a 404).
* ``classify_failure_reason`` - maps an engine exception to a short reason slug
  used in logs and stats.
* ``FetchStats`` - thread-safe in-process counters.
* ``log_fetch_event`` - ``KEY=value`` structured log lines with URL scrubbing.

Environment switches (all optional, defaults shown):
    FETCH_FALLBACK_SELENIUM_ENABLED=1     Selenium as 3rd layer
    FETCH_FALLBACK_SCRAPY_ENABLED=1       Scrapy as 4th (last) layer
    FETCH_HTTP_ERROR_STATUS_FALLBACK=0    1 = legacy: any HTTP >= 400 counts as a failed fetch
    FETCH_CHAIN_BUDGET_SECONDS=100        wall-clock ceiling for one fetch_html() call
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit

# ---------------------------------------------------------------------------
# Engine identifiers (also the value of FetchResult.method)
# ---------------------------------------------------------------------------
METHOD_REQUESTS = "requests"
METHOD_PLAYWRIGHT = "playwright"
METHOD_SELENIUM = "selenium"
METHOD_SCRAPY = "scrapy"
CHAIN_ORDER = (METHOD_REQUESTS, METHOD_PLAYWRIGHT, METHOD_SELENIUM, METHOD_SCRAPY)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


SELENIUM_FALLBACK_ENABLED = _env_flag("FETCH_FALLBACK_SELENIUM_ENABLED", True)
SCRAPY_FALLBACK_ENABLED = _env_flag("FETCH_FALLBACK_SCRAPY_ENABLED", True)
HTTP_ERROR_STATUS_FALLBACK = _env_flag("FETCH_HTTP_ERROR_STATUS_FALLBACK", False)
FETCH_CHAIN_BUDGET_SECONDS = _env_float("FETCH_CHAIN_BUDGET_SECONDS", 100.0)

# A fallback stage that would start with less than this left in the budget is
# skipped - it could not finish before the caller's own wall-clock cutoff.
MIN_STAGE_SECONDS = 3.0


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------
@dataclass
class FetchAttempt:
    """One engine's contribution to a fetch. ``skipped`` attempts never ran."""

    method: str
    ok: bool
    reason: Optional[str] = None
    error: Optional[str] = None
    elapsed_ms: int = 0
    skipped: bool = False


@dataclass
class FetchResult:
    html: str
    status_code: int
    response_time_ms: int
    headers: dict
    final_url: str
    method: str
    attempts: list = field(default_factory=list)

    def as_tuple(self) -> "tuple[str, int, int, dict, str]":
        """The historical ``fetch_html()`` return contract."""
        return self.html, self.status_code, self.response_time_ms, self.headers, self.final_url


class FetchFailedError(RuntimeError):
    """Every engine in the chain failed (or was unavailable).

    Subclasses RuntimeError because the pre-chain code raised RuntimeError for
    "all fetch methods failed". ``primary_error`` is the first genuine
    exception (normally the Requests failure) so callers can still classify
    the *root cause* (DNS, SSL, timeout ...) instead of seeing only the last
    layer's error.
    """

    def __init__(self, url: str, attempts: list, primary_error: Optional[BaseException] = None):
        self.url = url
        self.attempts = list(attempts)
        self.primary_error = primary_error
        super().__init__(self.summary())
        if primary_error is not None:
            self.__cause__ = primary_error

    def summary(self) -> str:
        parts = []
        for a in self.attempts:
            tag = "skipped" if a.skipped else "failed"
            detail = f"{a.reason}" + (f" ({a.error})" if a.error else "")
            parts.append(f"{a.method}[{tag}]: {detail}")
        return f"All fetch methods failed for {safe_url(self.url)} -> " + "; ".join(parts)


# ---------------------------------------------------------------------------
# HTTP status policy
# ---------------------------------------------------------------------------
def status_requires_fallback(status_code: int) -> bool:
    """Is this HTTP status a *failed fetch* (True) or a legitimate answer (False)?

    301/302/304/401/403/404/410 and every other 4xx are real responses from the
    site: another engine would receive the same answer, so escalating would
    only burn resources. Server-side failures (5xx) and 408 are transient
    transport-level trouble where a different engine is worth trying.
    """
    if status_code is None:
        return False
    if HTTP_ERROR_STATUS_FALLBACK and status_code >= 400:
        return True
    return status_code >= 500 or status_code == 408


# ---------------------------------------------------------------------------
# Failure classification (reason slugs for logs / stats / aggregated errors)
# ---------------------------------------------------------------------------
def classify_failure_reason(exc: BaseException) -> str:
    """Map an engine exception to a short, stable reason slug."""
    explicit = getattr(exc, "fetch_reason", None)
    if explicit:
        return explicit

    import requests  # local: keep module import-light

    if isinstance(exc, requests.exceptions.SSLError):
        return "ssl_error"
    if isinstance(exc, requests.exceptions.Timeout):
        return "timeout"
    if isinstance(exc, requests.exceptions.HTTPError):
        resp = getattr(exc, "response", None)
        code = getattr(resp, "status_code", None)
        return f"http_{code}" if code else "http_error"
    if isinstance(exc, requests.exceptions.ConnectionError):
        s = str(exc).lower()
        if "getaddrinfo" in s or "name or service not known" in s or "nodename nor servname" in s:
            return "dns_error"
        if "reset" in s or "aborted" in s:
            return "connection_reset"
        return "connection_error"
    if isinstance(exc, requests.exceptions.RequestException):
        return "request_error"

    s = f"{type(exc).__name__} {exc}".lower()
    if "executable doesn't exist" in s or "browsertype.launch" in s or "session not created" in s \
            or "cannot find chrome" in s or "unable to obtain driver" in s or "not installed" in s:
        return "browser_launch_error"
    if "crash" in s:
        return "page_crash"
    if "timeout" in s or "timed out" in s:
        return "timeout"
    if "err_name_not_resolved" in s or "getaddrinfo" in s:
        return "dns_error"
    if "err_cert" in s or "ssl" in s:
        return "ssl_error"
    if "err_connection_reset" in s:
        return "connection_reset"
    if "err_connection" in s or "connection refused" in s:
        return "connection_error"
    if "has been closed" in s or "browser has disconnected" in s or "chrome not reachable" in s \
            or "disconnected" in s or "invalid session id" in s:
        return "browser_closed"
    if "net::err" in s or "navigat" in s:
        return "browser_navigation_error"
    if "webdriver" in s or "chromedriver" in s or "selenium" in s:
        return "driver_error"
    return "unexpected_error"


# ---------------------------------------------------------------------------
# Deadline helper
# ---------------------------------------------------------------------------
class Deadline:
    """Monotonic wall-clock budget shared by all stages of one fetch call."""

    def __init__(self, seconds: float):
        self._end = time.monotonic() + max(0.0, seconds)

    def remaining(self) -> float:
        return max(0.0, self._end - time.monotonic())


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------
_STAT_KEYS = (
    "requests_success", "requests_failed",
    "playwright_success", "playwright_failed",
    "selenium_success", "selenium_failed",
    "scrapy_success", "scrapy_failed",
    "total_fallbacks", "final_failures",
    # Requests answered fine but the page needed a rendered DOM; not a failure.
    "requests_js_escalations",
)


class FetchStats:
    """Thread-safe in-process counters (reset on worker restart)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._counts = {k: 0 for k in _STAT_KEYS}

    def incr(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._counts[key] = self._counts.get(key, 0) + n

    def record_attempt(self, method: str, ok: bool) -> None:
        self.incr(f"{method}_{'success' if ok else 'failed'}")

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._counts)

    def reset(self) -> None:
        with self._lock:
            self._counts = {k: 0 for k in _STAT_KEYS}


_fetch_stats = FetchStats()


def get_fetch_stats() -> dict:
    """Snapshot of the fallback counters for this worker process."""
    return _fetch_stats.snapshot()


def reset_fetch_stats() -> None:
    _fetch_stats.reset()


# ---------------------------------------------------------------------------
# Structured logging
# ---------------------------------------------------------------------------
def safe_url(url: str) -> str:
    """Log-safe form of a URL: no userinfo (credentials), no query, no fragment.

    Query strings routinely carry tokens/session ids, so only their presence
    is indicated.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        out = f"{parts.scheme}://{host}{parts.path}"
        if parts.query:
            out += "?..."
        return out
    except Exception:
        return "<unparseable-url>"


_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>)]+", re.IGNORECASE)


def scrub_text(text: object, limit: int = 200) -> str:
    """Make free text (exception messages, ...) safe to log/store: every embedded
    URL is reduced to ``scheme://host/path`` (no credentials, no query)."""
    return _URL_IN_TEXT_RE.sub(lambda m: safe_url(m.group(0)), str(text))[:limit]


def log_fetch_event(event: str, url: str, **fields) -> None:
    """Emit ``EVENT url=... key=value ...`` (print, matching the module's logging convention)."""
    extras = " ".join(f"{k}={v}" for k, v in fields.items() if v is not None)
    print(f"{event} url={safe_url(url)}" + (f" {extras}" if extras else ""))
