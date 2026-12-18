"""HTTP fetching with a multi-layer fallback chain.

    Requests -> Playwright -> Selenium -> Scrapy -> final failure

``fetch_html()`` keeps its historical 5-tuple contract; ``fetch_html_ex()``
returns the richer ``FetchResult`` (adds ``method`` and per-engine attempts).
See ``fetch_support.py`` for the failure policy, stats and log format and
``scrapy_fallback.py`` for the last-resort Scrapy layer.
"""

import os
import re
import random
import threading
import logging
import warnings
from collections import OrderedDict
import secrets
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from datetime import datetime
import time

# === PHASE 1 SAFETY ADDITION ===
# Large HTML protection constant
MAX_HTML_SIZE_MB = 5

# Third-party imports
import requests
from requests.adapters import HTTPAdapter
try:
    from urllib3.util.retry import Retry
except ImportError:  # pragma: no cover
    Retry = None
from bs4 import BeautifulSoup
from bs4 import XMLParsedAsHTMLWarning

# Optional Selenium import
try:
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.common.exceptions import TimeoutException, WebDriverException
    SELENIUM_AVAILABLE = True
    
    # Enforce max 2 concurrent Selenium sessions
    SELENIUM_SEMAPHORE = threading.Semaphore(2)
    
except ImportError:
    SELENIUM_AVAILABLE = False
    SELENIUM_SEMAPHORE = None

# Optional Playwright import (preferred over Selenium for stability)
PLAYWRIGHT_AVAILABLE = False
try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
    PLAYWRIGHT_SEMAPHORE = threading.Semaphore(3)  # Max 3 concurrent Playwright sessions
except ImportError:
    PLAYWRIGHT_AVAILABLE = False
    PLAYWRIGHT_SEMAPHORE = None

# Local imports
from config.config import USER_AGENTS
from .utils import get_domain
from .fetch_support import (
    METHOD_REQUESTS, METHOD_PLAYWRIGHT, METHOD_SELENIUM, METHOD_SCRAPY,
    SELENIUM_FALLBACK_ENABLED, SCRAPY_FALLBACK_ENABLED, FETCH_CHAIN_BUDGET_SECONDS, MIN_STAGE_SECONDS,
    FetchAttempt, FetchResult, FetchFailedError, Deadline,
    status_requires_fallback, classify_failure_reason, log_fetch_event, safe_url, scrub_text,
    _fetch_stats, get_fetch_stats, reset_fetch_stats,
)
from .scrapy_fallback import fetch_html_scrapy, SCRAPY_AVAILABLE
from .proxy import Outcome, current_project_id, get_proxy_manager, record_exception, record_response
from .proxy.classify import classify_exception
from .proxy import requests_support as proxy_http
from .crawl_guard import assert_public_url, check_redirect, sandbox_args

# Suppress BeautifulSoup XML parsing warnings
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

# Configure logging to suppress third-party errors
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("requests").setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# Pooled HTTP session (connection + TLS reuse).
# A single module-level Session with a sized connection pool eliminates the
# new-TCP+TLS-handshake-per-request cost of bare requests.get/head. The urllib3
# pool backing the adapter is thread-safe, so the Session is safe to share
# across the discovery ThreadPoolExecutor workers.
# ---------------------------------------------------------------------------
def _build_session() -> requests.Session:
    session = requests.Session()
    retry = None
    if Retry is not None:
        retry = Retry(
            total=1,
            connect=1,
            read=1,
            backoff_factor=0.3,
            status_forcelist=(502, 503, 504),
            allowed_methods=frozenset(["GET", "HEAD"]),
        )
    adapter = HTTPAdapter(
        pool_connections=20,
        pool_maxsize=50,
        max_retries=retry if retry is not None else 1,
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


_session = _build_session()

# Minimum number of anchors a static HTML page must contain before we trust it
# for link discovery without escalating to a (costly) browser render.
MIN_STATIC_ANCHORS = 5

# ---------------------------------------------------------------------------
# Response integrity validation.
#
# Forensic finding (2026-08-11): a 200 status with a body that decoded
# without raising an exception is NOT proof the body is real HTML. If the
# origin/CDN responds with a Content-Encoding this process can't decompress
# (e.g. Content-Encoding: br when the `brotli` package isn't installed),
# urllib3 has no registered decoder for it and silently hands back the
# still-compressed bytes with no error — _download_html_streaming()'s own
# raw.decode(encoding, errors="replace") then force-decodes that binary as
# text, producing a string dense with U+FFFD replacement characters that
# BeautifulSoup/lxml parse without complaint (yielding empty title/meta/
# links/images, not an exception). Confirmed live against krishnaeyecentre.com
# and vasaneye.com (both Content-Encoding: br) vs. asgeyehospital.com
# (Content-Encoding: gzip, natively supported, unaffected).
#
# Deliberately does NOT require specific tags (title, meta description,
# canonical, images, links) — a legitimate minimal HTML page can lack any of
# those. It only checks two encoding-agnostic corruption signals that a real
# HTML document essentially never exhibits.
# ---------------------------------------------------------------------------
_HTML_STRUCTURE_RE = re.compile(r"<!doctype\s+html|<html[\s>]|<head[\s>]|<body[\s>]", re.IGNORECASE)
_REPLACEMENT_CHAR = "�"
_STRUCTURE_CHECK_PREFIX_CHARS = 4096  # doctype/html/head/body always appear near the start
MAX_REPLACEMENT_CHAR_RATIO = float(os.environ.get("MAX_REPLACEMENT_CHAR_RATIO", "0.01"))


def validate_html_integrity(text: "str | None") -> "tuple[bool, dict]":
    """
    Determine whether `text` is genuinely-decoded HTML, or corrupted/binary
    data (most commonly a still-compressed body force-decoded as text) that
    happened to decode without raising.

    Returns (is_valid, diagnostics). diagnostics is always populated —
    callers can log/persist a useful reason even when is_valid is True.
    """
    length = len(text) if text else 0
    replacement_count = text.count(_REPLACEMENT_CHAR) if text else 0
    replacement_ratio = (replacement_count / length) if length else 0.0
    has_structure = bool(_HTML_STRUCTURE_RE.search(text[:_STRUCTURE_CHECK_PREFIX_CHARS])) if text else False

    diagnostics = {
        "length": length,
        "replacement_char_count": replacement_count,
        "replacement_char_ratio": round(replacement_ratio, 4),
        "has_html_structure_marker": has_structure,
        "reason": None,
    }

    if length == 0:
        diagnostics["reason"] = "EMPTY_CONTENT"
        return False, diagnostics

    if replacement_ratio > MAX_REPLACEMENT_CHAR_RATIO:
        diagnostics["reason"] = "HIGH_REPLACEMENT_CHAR_DENSITY"
        return False, diagnostics

    if not has_structure:
        diagnostics["reason"] = "NO_HTML_STRUCTURE_MARKER"
        return False, diagnostics

    return True, diagnostics


class InvalidHtmlContentError(Exception):
    """
    Raised by fetch_html() when a response cannot be validated as real HTML
    after exhausting every fallback (static HTTP + browser render). Carries
    structured diagnostics (see validate_html_integrity) so callers can
    record a useful failure reason instead of a generic exception message.
    """
    def __init__(self, message: str, diagnostics: "dict | None" = None):
        super().__init__(message)
        self.diagnostics = diagnostics or {}

# ---------------------------------------------------------------------------
# Per-URL rendering-decision cache.
#
# Deliberately keyed by the exact URL, never by domain: one page's rendering
# requirement must never be assumed for another page on the same site (a real
# site can easily mix static marketing pages with a JS-heavy app section on
# the same domain). Bounded + LRU-evicted so a long-lived worker process
# serving many audits over time cannot grow this without limit. Thread-safe
# via a single lock — reads/writes are O(1) dict operations, negligible next
# to actual page-fetch cost.
# ---------------------------------------------------------------------------
_RENDER_DECISION_CACHE_MAX_SIZE = 5000
_render_decision_cache: "OrderedDict[str, bool]" = OrderedDict()
_render_decision_cache_lock = threading.Lock()

# Fix B: Audit-level stable User-Agent — set once before fan-out, cleared after.
# Module-level so all 8 ThreadPoolExecutor threads read the same value without locking.
_audit_user_agent: str | None = None



# ── Cache-bypassing fetch (verification scrapes) ─────────────────────────────────────────────
# A verification scrape must see the page as it is now, not a page/CDN cache's older copy: every
# engine requests the URL with a unique query parameter (page caches and CDNs key on the full URL,
# so it is a cache miss) and Requests/Playwright also send no-cache request headers. The parameter is
# never stored: callers keep the original URL and the returned final_url has it removed.
CACHE_BYPASS_PARAM = "odito_verify"
CACHE_BYPASS_HEADERS = {"Cache-Control": "no-cache", "Pragma": "no-cache"}


def _without_bypass_param(query: str) -> list:
    return [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k != CACHE_BYPASS_PARAM]


def cache_bypass_url(url: str, token: "str | None" = None) -> str:
    """``url`` with a unique ``odito_verify`` query parameter (an existing one is replaced)."""
    parts = urlsplit(url)
    query = _without_bypass_param(parts.query)
    query.append((CACHE_BYPASS_PARAM, token or secrets.token_hex(8)))
    return urlunsplit(parts._replace(query=urlencode(query)))


def strip_cache_bypass(url: "str | None") -> "str | None":
    """``url`` without the ``odito_verify`` parameter (unchanged when it has none)."""
    if not url or CACHE_BYPASS_PARAM not in url:
        return url
    parts = urlsplit(url)
    return urlunsplit(parts._replace(query=urlencode(_without_bypass_param(parts.query))))


def _is_js_cached(url: str) -> bool | None:
    """Return this exact URL's previously-recorded rendering decision.

    Returns None if this URL has never been evaluated before — callers must
    treat None as "unknown", not as False.
    """
    url = strip_cache_bypass(url)
    with _render_decision_cache_lock:
        if url in _render_decision_cache:
            _render_decision_cache.move_to_end(url)
            return _render_decision_cache[url]
        return None


def _cache_js_domain(url: str, needs_js: bool = True):
    """Record this exact URL's rendering decision (page-specific, bounded, LRU-evicted).

    Kept under the historical name for callers already using it, but the
    cache key is now the URL itself, not its domain — see module docstring
    above for why domain-wide caching was removed.
    """
    url = strip_cache_bypass(url)
    with _render_decision_cache_lock:
        _render_decision_cache[url] = needs_js
        _render_decision_cache.move_to_end(url)
        if len(_render_decision_cache) > _RENDER_DECISION_CACHE_MAX_SIZE:
            _render_decision_cache.popitem(last=False)


def set_audit_user_agent(ua: str | None) -> None:
    """Set or clear the per-audit stable User-Agent shared across all worker threads."""
    global _audit_user_agent
    _audit_user_agent = ua


def _get_request_ua() -> str:
    """Return the audit-stable UA if one is set, else fall back to a random choice."""
    return _audit_user_agent if _audit_user_agent else random.choice(USER_AGENTS)


# ---------------------------------------------------------------------------
# Public, read-only accessors for internal fetch state.
#
# Added so callers outside this module (e.g. PAGE_SCRAPING's cloaking-detection
# feature) can reuse the same per-URL JS-rendering knowledge, connection
# pool, and stable User-Agent that fetch_html() already maintains, instead of
# duplicating a fresh HTTP session / UA-selection / cache of their own. These
# are pure wrappers — zero new logic, no change to fetch_html()'s behavior or
# return signature.
# ---------------------------------------------------------------------------
def is_js_rendering_domain(url: str) -> bool:
    """Was this exact URL previously determined (this process lifetime) to
    require JS rendering? Thin public wrapper around the internal per-URL
    cache used by fetch_html()'s static-first escalation logic.

    Despite the name (kept for backward compatibility with existing callers),
    this is a per-URL, not per-domain, decision — see the cache's own
    docstring above.
    """
    return _is_js_cached(url) is True


def get_request_user_agent() -> str:
    """Public accessor for the audit-stable User-Agent (falls back to random)."""
    return _get_request_ua()


def get_pooled_session() -> requests.Session:
    """Public accessor for the shared, connection-pooled requests.Session."""
    return _session


def probe_rendering_need(url: str, timeout: int = 10) -> bool:
    """Pre-probe whether this specific URL requires JS rendering.

    Called by PAGE_SCRAPING before its ThreadPoolExecutor starts, against a
    handful of that chunk's own URLs, purely as a warm-up: it pre-populates
    this one URL's entry in the per-URL rendering-decision cache so that if
    the same exact URL is fetched again later in the run, the redundant
    detection work (and, if applicable, a wasted static-HTTP attempt before
    falling back to Playwright) is skipped. It intentionally has no effect on
    any other URL, including other pages on the same domain — see the cache's
    own docstring for why domain-wide propagation was removed.

    Args:
        url: The specific URL to probe.
        timeout: HTTP timeout in seconds (kept short — probe is best-effort)

    Returns:
        True if this URL requires JS rendering, False if static HTML is
        sufficient. Failures are swallowed silently; worst case the per-page
        logic in fetch_html() runs the detection again on the real fetch.
    """
    cached = _is_js_cached(url)
    if cached is not None:
        return cached  # already decided for this exact URL this process lifetime

    try:
        headers = {
            "User-Agent": _get_request_ua(),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        res = proxy_http.get(url, session=_session, headers=headers, timeout=timeout, allow_redirects=True)
        html = res.text
        soup = BeautifulSoup(html, "lxml")

        if needs_js_rendering(html, soup=soup):
            _cache_js_domain(url, needs_js=True)
            print(f"[RENDER] probe: JS rendering required for {url!r} — cached for this URL")
            return True

        _cache_js_domain(url, needs_js=False)
        print(f"[RENDER] probe: static HTML sufficient for {url!r}")
        return False

    except Exception as e:
        print(f"[RENDER] probe: failed for {url!r} ({e!s:.80}) — per-page detection unchanged")
        return False


def _has_spa_framework_fingerprint(html_lower: str, soup: "BeautifulSoup") -> bool:
    """Look for genuine SPA hydration/framework fingerprints -- not generic
    container ids. A bare ``id="app"`` or ``id="root"`` div is a common,
    framework-agnostic layout convention used by plenty of static sites and
    page builders; on its own it is not evidence of any JS framework, so it
    is deliberately NOT checked here. Every check below is a marker that a
    real framework's own runtime writes into the page, and that ordinary
    prose/static HTML has no reason to ever contain.
    """
    # React: hydration attributes React itself writes onto rendered DOM nodes.
    if "data-reactroot" in html_lower or "data-reactid" in html_lower:
        return True

    # Next.js: the canonical hydration payload script Next.js always emits.
    if soup.find("script", id=re.compile(r"^__next_data__$", re.IGNORECASE)):
        return True
    if "/_next/static/" in html_lower:
        return True

    # Vue: SSR marker, or the data-v-XXXXXXXX scoped-style attribute every
    # compiled Vue single-file component carries on its rendered elements.
    if 'data-server-rendered="true"' in html_lower:
        return True
    if re.search(r"data-v-[0-9a-f]{6,}", html_lower):
        return True

    # Angular: the ng-version attribute Angular CLI apps always render on
    # their root component, or the legacy AngularJS 1.x ng-app directive --
    # both require the "=" immediately after so a coincidental substring in
    # unrelated text/URLs (e.g. "tracking-apps") can never match.
    if re.search(r"\bng-version\s*=", html_lower) or re.search(r"\bng-app\s*=", html_lower):
        return True

    # Gatsby: its own, near-unique root container id.
    if soup.find(id="___gatsby"):
        return True

    # Nuxt: its own root container id, or the runtime data global it sets.
    if soup.find(id="__nuxt") or "window.__nuxt__" in html_lower:
        return True

    return False


def _has_shopify_fingerprint(html_lower: str, soup: "BeautifulSoup") -> bool:
    """Look for genuine Shopify platform signals -- never a bare "shopify"
    text match, which matches equally well when a page's own prose simply
    *mentions* Shopify (e.g. an article titled "Shopify SEO" or a sentence
    listing well-known e-commerce brands). Every check below is something
    only an actual Shopify-hosted storefront's theme engine emits.
    """
    # Shopify's own asset CDN -- only ever appears in <script>/<link> src
    # attributes on a real Shopify storefront, never in ordinary body text.
    if "cdn.shopify.com" in html_lower or "cdn.shopifycdn.net" in html_lower:
        return True

    # The global `Shopify` JS object every Shopify theme initializes.
    if "window.shopify" in html_lower or re.search(r"\bshopify\s*=\s*shopify\s*\|\|", html_lower):
        return True

    # Shopify-specific meta tags (checkout API token, digital wallet, etc.)
    # and the occasional explicit generator meta tag.
    for meta in soup.find_all("meta"):
        name = (meta.get("name") or "").strip().lower()
        if name.startswith("shopify-"):
            return True
        if name == "generator" and "shopify" in (meta.get("content") or "").lower():
            return True

    return False


def needs_js_rendering(html: str, soup: "BeautifulSoup | None" = None) -> bool:
    """Determine if page needs JavaScript rendering.

    Enhanced detection for:
    - React/Next/Vue/Angular/Gatsby/Nuxt SPA frameworks (genuine fingerprints only)
    - Shopify storefronts (genuine platform signals only)
    - Client-side rendered content
    - Minimal server-side content

    Accepts an optional pre-parsed ``soup`` so callers that already parsed the
    HTML do not pay for a second BeautifulSoup parse (single-pass).

    Deliberately page-specific: this function only ever inspects the HTML it
    is given and returns a decision for that one page. Callers are
    responsible for not generalizing the result to any other URL (see the
    per-URL rendering-decision cache above).
    """
    if soup is None:
        soup = BeautifulSoup(html, "lxml")

    html_lower = html.lower()

    # Condition 1: Very light visible content (likely client-rendered).
    visible_text = soup.get_text(strip=True)
    is_light_content = len(visible_text) < 600

    # Condition 2: genuine SPA framework fingerprints (not generic container ids)
    has_js_markers = _has_spa_framework_fingerprint(html_lower, soup)

    # Condition 3: genuine Shopify platform signals (not a text mention of the word)
    has_shopify_markers = _has_shopify_fingerprint(html_lower, soup)

    # Condition 4: Missing critical content despite having HTML structure
    has_title = bool(soup.find("title"))
    is_suspicious = has_title and len(visible_text) <= 200

    # Trigger JS rendering if ANY condition is met
    return is_light_content or has_js_markers or has_shopify_markers or is_suspicious


def detect_js_framework_early(html_snippet: str, resp_headers: dict = None) -> str | None:
    """Detect JS framework from response headers or first ~3KB of HTML.

    Returns framework name if detected, None otherwise.
    Used to skip remaining HTTP retries and go straight to Playwright.

    Every pattern below anchors on an actual attribute assignment or a
    near-unique runtime token, never a bare word, so it cannot match generic
    prose, URL slugs, or filenames that merely happen to contain the same
    letters (e.g. "tracking-apps" must never match Angular's "ng-app").
    """
    # Check response headers first (cheapest detection). Headers are set by
    # the server/CDN itself, not page content, so these are already low-risk;
    # scoped to specific known header names/values rather than "any header
    # containing this substring" for extra precision.
    if resp_headers:
        headers_lower = {k.lower(): v.lower() for k, v in resp_headers.items() if isinstance(v, str)}

        # Next.js
        if 'x-powered-by' in headers_lower and 'next.js' in headers_lower['x-powered-by']:
            return 'nextjs'

        # Shopify: its own well-known response headers.
        if 'x-shopid' in headers_lower or 'x-shopify-stage' in headers_lower or 'x-sorting-hat-podid' in headers_lower:
            return 'shopify'

        # Nuxt
        if 'x-powered-by' in headers_lower and 'nuxt' in headers_lower['x-powered-by']:
            return 'nuxt'

    # Check first 3KB of HTML for framework markers (no full parse needed)
    snippet = html_snippet[:3000].lower() if html_snippet else ""

    if 'id="__next_data__"' in snippet or '/_next/static/' in snippet:
        return 'nextjs'
    if 'data-reactroot' in snippet or 'data-reactid' in snippet:
        return 'react'
    if re.search(r"\bng-version\s*=", snippet) or re.search(r"\bng-app\s*=", snippet):
        return 'angular'
    if 'id="__nuxt"' in snippet or 'window.__nuxt__' in snippet:
        return 'nuxt'
    if 'data-server-rendered="true"' in snippet or re.search(r"data-v-[0-9a-f]{6,}", snippet):
        return 'vue'
    if 'id="___gatsby"' in snippet or 'content="gatsby' in snippet:
        return 'gatsby'

    return None


def fetch_html_playwright(url: str, timeout: int = 30, user_agent: str = None, proxy=None,
                          extra_headers: "dict | None" = None) -> tuple[str, int, int, dict, str]:
    """Fetch HTML using Playwright for JavaScript rendering (preferred over Selenium).

    Uses a persistent, thread-local browser from the shared BrowserPool instead
    of launching a fresh Chromium per call. A new lightweight context/page is
    created per fetch and always closed. Readiness is detected via
    ``networkidle`` (with a bounded timeout) rather than a fixed 1.5s sleep.

    ``proxy`` (a ProxyEndpoint, or None for direct) is applied to the page's *context*, not the
    browser: the thread's persistent browser is shared by every project, each fetch's context
    carries its own project's proxy, so browser reuse/recycling and the concurrency limits are
    unchanged.

    Returns: (html, status_code, response_time_ms, response_headers, final_url)
    """
    if not PLAYWRIGHT_AVAILABLE:
        raise RuntimeError("Playwright not installed")

    from .browser_pool import get_browser_pool

    # Enforce a ceiling on *concurrent* renders to bound memory/CPU. With the
    # pool this also bounds how many browsers are simultaneously busy.
    if PLAYWRIGHT_SEMAPHORE:
        PLAYWRIGHT_SEMAPHORE.acquire()

    try:
        start_time = time.time()
        timeout_ms = timeout * 1000
        pool = get_browser_pool()

        with pool.page(timeout_ms=timeout_ms, block_resources=True, user_agent=user_agent, proxy=proxy) as page:
            if extra_headers:
                page.set_extra_http_headers(extra_headers)
            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)

            # Intelligent readiness: wait for network to settle, bounded so we
            # never hang on pages with long-polling/analytics. Falls back
            # gracefully if the page never reaches networkidle.
            try:
                page.wait_for_load_state("networkidle", timeout=min(5000, timeout_ms))
            except Exception:
                pass  # Continue with whatever has rendered so far

            html = page.content()
            status_code = response.status if response else 200
            try:
                final_url = page.url or url
            except Exception:
                final_url = url

        response_time_ms = int((time.time() - start_time) * 1000)
        if proxy is not None and status_code == 407:
            # Wrong proxy credentials do not raise in Playwright - goto() "succeeds" with the proxy's 407 page.
            err = RuntimeError("Playwright error: proxy rejected the credentials (407)")
            err.fetch_reason = "proxy_auth_failed"
            raise err
        return html, status_code, response_time_ms, {}, final_url

    except Exception as e:
        if getattr(e, "fetch_reason", None):
            raise
        raise RuntimeError(f"Playwright error: {str(e)}")
    finally:
        if PLAYWRIGHT_SEMAPHORE:
            PLAYWRIGHT_SEMAPHORE.release()


def _relay_fault(proxy) -> None:
    """The Selenium relay saw the proxy itself fail (unreachable / 407)."""
    from .proxy import Outcome
    try:
        get_proxy_manager().report_failure(proxy, Outcome.PROXY_FAULT)
    except Exception:
        pass


def _quit_selenium_driver(driver) -> None:
    """Best-effort teardown that never raises and never leaves chromedriver/Chrome behind."""
    try:
        driver.quit()
        return
    except Exception:
        pass
    # quit() failed (dead session, hung driver): stop the driver service
    # process directly so the chromedriver/Chrome tree is not leaked.
    try:
        driver.service.stop()
    except Exception:
        pass


def _chrome_error_page_code(driver) -> "str | None":
    """If Chrome rendered one of its own error pages (connection refused, unsafe port, ...)
    instead of the site, return the net error code. ``driver.get()`` does NOT raise for these,
    so without this check the error page's HTML would be returned as if it were the site."""
    try:
        is_error_page = driver.execute_script(
            "return !!(document.getElementById('main-frame-error') || "
            "(document.body && document.body.classList.contains('neterror')))"
        )
        if is_error_page is not True:
            return None
        text = driver.execute_script("return document.body ? document.body.innerText : ''") or ""
    except Exception:
        return None
    match = re.search(r"ERR_[A-Z0-9_]+", str(text))
    return match.group(0) if match else "UNKNOWN"


def fetch_html_selenium(url: str, timeout: int = 30, acquire_timeout: "float | None" = None,
                        proxy=None) -> tuple[str, int, int, dict, str]:
    """Fetch HTML using Selenium for JavaScript rendering (3rd layer of the fetch chain).

    ``acquire_timeout`` bounds how long to wait for one of the (max 2)
    concurrent Selenium slots; None waits indefinitely (legacy behavior).
    The slot is always released and the driver always quit, whatever happens.

    Returns: (html, status_code, response_time_ms, response_headers, final_url)
    Selenium exposes neither HTTP status nor headers, so those are 200 / {}.
    """
    if not SELENIUM_AVAILABLE:
        raise RuntimeError("Selenium not installed")

    # Enforce max 2 concurrent Selenium sessions
    if SELENIUM_SEMAPHORE and not SELENIUM_SEMAPHORE.acquire(timeout=acquire_timeout):
        err = RuntimeError("Selenium busy: no free session slot within the time budget")
        err.fetch_reason = "engine_busy"
        raise err

    driver = None
    try:
        start_time = time.time()
        options = Options()
        options.add_argument("--headless=new")
        for arg in sandbox_args():
            options.add_argument(arg)
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument(f"user-agent={random.choice(USER_AGENTS)}")
        if proxy is not None:
            # Chrome cannot authenticate to a proxy itself, so it is pointed at a local relay that
            # holds the credentials (see proxy/relay.py). Faults the relay observes are reported by it.
            from .proxy.relay import get_relay_url
            options.add_argument(f"--proxy-server={get_relay_url(proxy, on_fault=lambda: _relay_fault(proxy))}")

        driver = webdriver.Chrome(options=options)
        driver.set_page_load_timeout(timeout)
        driver.get(url)

        try:
            # Keep the whole call within ~timeout: the page load already used part of it.
            ready_wait = max(1, timeout - (time.time() - start_time))
            WebDriverWait(driver, ready_wait).until(
                lambda d: d.execute_script("return document.readyState") == "complete"
            )
        except TimeoutException:
            pass

        error_code = _chrome_error_page_code(driver)
        if error_code:
            raise RuntimeError(f"unknown error: net::{error_code} (Chrome error page)")

        try:
            final_url = driver.current_url or url
        except Exception:
            final_url = url
        response_time_ms = int((time.time() - start_time) * 1000)
        return driver.page_source, 200, response_time_ms, {}, final_url

    except WebDriverException as e:
        raise RuntimeError(str(e)) from e

    finally:
        if driver:
            _quit_selenium_driver(driver)
        # Release semaphore for next Selenium session
        if SELENIUM_SEMAPHORE:
            SELENIUM_SEMAPHORE.release()


def _detect_encoding(raw: bytes) -> "str | None":
    """Best-effort charset detection on already-downloaded bytes (never raises)."""
    if not raw:
        return None
    try:
        from charset_normalizer import from_bytes  # installed with requests
        best = from_bytes(raw[:65536]).best()
        return best.encoding if best else None
    except Exception:
        return None


def _download_html_streaming(url: str, headers: dict, timeout: int, max_bytes: int, proxy=None):
    """GET a URL with a streaming, size-capped read (no separate HEAD probe).

    Aborts the download as soon as the body exceeds ``max_bytes`` instead of
    paying for a HEAD round-trip up front. Returns the requests.Response (with
    body already consumed) and the decoded HTML string.
    """
    assert_public_url(url)
    res = _session.get(url, headers=headers, timeout=timeout, allow_redirects=True, stream=True,
                       hooks={"response": check_redirect},
                       proxies=proxy.requests_proxies() if proxy is not None else None)
    try:
        if proxy is not None and res.status_code == 407:
            # The PROXY rejected our credentials; this is not an answer from the target site, so it must
            # neither be returned as the page's 4xx nor escalate as if the site had refused us.
            raise requests.exceptions.ProxyError("proxy rejected the credentials (407)")
        # Only statuses that mean "the fetch failed" raise (5xx, 408). A 404/403/401/410...
        # is a legitimate answer from the site: it is returned to the caller as-is
        # instead of being escalated through every fallback engine.
        if status_requires_fallback(res.status_code):
            res.raise_for_status()
        total = 0
        chunks = []
        for chunk in res.iter_content(chunk_size=16384):
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"HTML too large: >{max_bytes} bytes (aborted mid-stream)")
            chunks.append(chunk)
        raw = b"".join(chunks)
    finally:
        res.close()

    # NOTE: res.apparent_encoding re-reads .content, which raises once the body was consumed by
    # iter_content() above (hit by any response without a Content-Type, e.g. bare 404 pages).
    # Detect from the bytes we already hold instead.
    encoding = res.encoding or _detect_encoding(raw) or "utf-8"
    try:
        html = raw.decode(encoding, errors="replace")
    except (LookupError, TypeError):
        html = raw.decode("utf-8", errors="replace")
    return res, html


# ---------------------------------------------------------------------------
# Fallback chain:  Requests -> Playwright -> Selenium -> Scrapy -> failure
# ---------------------------------------------------------------------------
# Requests errors that describe a malformed *input*, not a failed fetch: no
# other engine can fix them, so they are raised immediately instead of being
# escalated.
_NON_FALLBACK_REQUEST_ERRORS = (
    requests.exceptions.InvalidURL,
    requests.exceptions.MissingSchema,
    requests.exceptions.InvalidSchema,
)


def _browser_html_usable(html: str) -> bool:
    """Is HTML from a fallback engine real, decoded HTML (not empty / corrupted)?"""
    return validate_html_integrity(html)[0]


class _FetchRun:
    """Book-keeping for ONE fetch_html_ex() call: attempts, stats, budget, logging.

    Each engine is attempted at most once per call, with its own try/except,
    so a failure in one layer can never mask or abort the next.
    """

    def __init__(self, url: str, timeout: int, project_id: "str | None" = None, extra_headers: "dict | None" = None):
        self.url = url
        self.timeout = timeout
        self.extra_headers = extra_headers
        # Which project's identity this fetch uses. The chain never picks a proxy itself - it asks the
        # ProxyManager, which answers the same for every engine until health forces a move.
        self.project_id = str(project_id) if project_id else current_project_id()
        self.deadline = Deadline(FETCH_CHAIN_BUDGET_SECONDS)
        self.attempts: list = []
        self.primary_error: "BaseException | None" = None
        self.fallbacks = 0

    # -- helpers -----------------------------------------------------------
    def tried(self, method: str) -> bool:
        return any(a.method == method and not a.skipped for a in self.attempts)

    def _skip_reason(self, method: str) -> "str | None":
        if method == METHOD_PLAYWRIGHT:
            reason = None if PLAYWRIGHT_AVAILABLE else "engine_unavailable"
        elif method == METHOD_SELENIUM:
            if not SELENIUM_AVAILABLE:
                reason = "engine_unavailable"
            elif not SELENIUM_FALLBACK_ENABLED:
                reason = "disabled"
            else:
                reason = None
        elif method == METHOD_SCRAPY:
            if not SCRAPY_AVAILABLE:
                reason = "engine_unavailable"
            elif not SCRAPY_FALLBACK_ENABLED:
                reason = "disabled"
            else:
                reason = None
        else:
            reason = "unknown_engine"
        if reason is None and self.deadline.remaining() < MIN_STAGE_SECONDS:
            reason = "budget_exhausted"
        return reason

    def record_requests(self, ok: bool, reason: "str | None" = None, exc: "BaseException | None" = None,
                        elapsed_ms: int = 0) -> None:
        self.attempts.append(FetchAttempt(
            METHOD_REQUESTS, ok, reason, (scrub_text(exc) if exc is not None else None), elapsed_ms))
        _fetch_stats.record_attempt(METHOD_REQUESTS, ok)

    def requests_result(self, html, status, rt, headers, final_url) -> FetchResult:
        self.record_requests(True, elapsed_ms=rt)
        return FetchResult(html, status, rt, headers, final_url, METHOD_REQUESTS)

    def finish(self, result: FetchResult) -> FetchResult:
        result.attempts = list(self.attempts)
        log_fetch_event("FETCH_SUCCESS", self.url, method=result.method,
                        status=result.status_code, ms=result.response_time_ms, fallbacks=self.fallbacks)
        return result

    def fail(self) -> FetchFailedError:
        """Record + log the final failure and build the aggregated exception."""
        _fetch_stats.incr("final_failures")
        ran = [a.method for a in self.attempts if not a.skipped]
        skipped = [f"{a.method}:{a.reason}" for a in self.attempts if a.skipped]
        log_fetch_event("FETCH_FAILED", self.url, attempts=",".join(ran) or "none",
                        skipped=",".join(skipped) or None)
        return FetchFailedError(self.url, self.attempts, self.primary_error)

    # -- proxy -------------------------------------------------------------
    def proxy(self):
        """This project's proxy (None = direct). Asked again before every engine attempt, so a proxy
        that health tracking has just quarantined is replaced - but otherwise every engine of one
        fetch (and every fetch of the project) gets the same one."""
        return get_proxy_manager().get_proxy(self.project_id)

    # -- engines -----------------------------------------------------------
    def _call_engine(self, method: str, remaining: float, proxy=None):
        # Names are resolved at call time (module globals) so each engine
        # stays individually replaceable/patchable.
        if method == METHOD_PLAYWRIGHT:
            if self.extra_headers:
                return fetch_html_playwright(self.url, int(min(self.timeout * 3, remaining)),
                                             user_agent=_get_request_ua(), proxy=proxy, extra_headers=self.extra_headers)
            return fetch_html_playwright(self.url, int(min(self.timeout * 3, remaining)),
                                         user_agent=_get_request_ua(), proxy=proxy)
        if method == METHOD_SELENIUM:
            return fetch_html_selenium(self.url, int(min(self.timeout * 3, remaining)),
                                       acquire_timeout=remaining, proxy=proxy)
        return fetch_html_scrapy(self.url, int(min(self.timeout * 2, remaining)),
                                 user_agent=_get_request_ua(), acquire_timeout=remaining, proxy=proxy)

    def _run_engine(self, method: str, accept) -> "FetchResult | None":
        remaining = self.deadline.remaining()
        proxy = self.proxy()
        log_fetch_event("FETCH_ATTEMPT", self.url, method=method, proxy=proxy.id if proxy else None)
        started = time.time()
        try:
            html, status, rt, hdrs, final_url = self._call_engine(method, remaining, proxy)
            assert_public_url(final_url or self.url)  # the engine may have been redirected to an internal address
        except Exception as exc:  # each engine fails independently
            # (Selenium's local relay reports proxy faults itself; don't count Chrome's echo of them too)
            record_exception(proxy, exc, self.url, self.project_id,
                             proxy_faults_reported_elsewhere=(method == METHOD_SELENIUM))
            self._engine_failed(method, classify_failure_reason(exc), exc, started)
            return None
        record_response(proxy, status, html, self.url, self.project_id)
        if not html:
            self._engine_failed(method, "empty_html", None, started)
            return None
        if accept is not None and not accept(html):
            self._engine_failed(method, "unusable_html", None, started)
            return None
        self.attempts.append(FetchAttempt(method, True, elapsed_ms=int((time.time() - started) * 1000)))
        _fetch_stats.record_attempt(method, True)
        return FetchResult(html, status, rt, hdrs or {}, final_url or self.url, method)

    def _engine_failed(self, method: str, reason: str, exc: "BaseException | None", started: float) -> None:
        self.attempts.append(FetchAttempt(
            method, False, reason, (scrub_text(exc) if exc is not None else None),
            int((time.time() - started) * 1000)))
        _fetch_stats.record_attempt(method, False)
        if exc is not None and self.primary_error is None:
            self.primary_error = exc
        log_fetch_event("FETCH_ENGINE_FAILED", self.url, method=method, reason=reason)

    def run_chain(self, methods, accept, from_method: "str | None", from_reason: "str | None") -> "FetchResult | None":
        """Try ``methods`` in order until one yields usable HTML.

        Engines already attempted in this call, unavailable/disabled engines and
        engines the remaining time budget cannot accommodate are skipped.
        """
        prev, prev_reason = from_method, from_reason
        for method in methods:
            if self.tried(method):
                continue
            skip = self._skip_reason(method)
            if skip:
                self.attempts.append(FetchAttempt(method, False, skip, skipped=True))
                continue
            if prev:
                self.fallbacks += 1
                _fetch_stats.incr("total_fallbacks")
                log_fetch_event("FETCH_FALLBACK", self.url, **{"from": prev, "to": method, "reason": prev_reason})
            result = self._run_engine(method, accept)
            if result is not None:
                return result
            prev, prev_reason = method, self.attempts[-1].reason
        return None


def fetch_html_ex(url: str, timeout: int = 8, prefer_static_for_links: bool = False,
                  project_id: "str | None" = None, extra_headers: "dict | None" = None) -> FetchResult:
    """Fetch a page through the fallback chain and return a normalized ``FetchResult``.

        1. Requests    - static fetch (pooled session, size cap, integrity check, 2 tries)
        2. Playwright  - when the page needs JS rendering, or Requests failed / returned corrupt HTML
        3. Selenium    - when Playwright fails
        4. Scrapy      - last resort, only when the *fetch itself* failed (never for "needs JS":
                         Scrapy does not execute JS, so on a page Requests already fetched it
                         could only return the same static HTML)
        5. FetchFailedError (or InvalidHtmlContentError if a body arrived but no engine could
           produce valid HTML from it)

    A legitimate HTTP answer (404, 403, 401, 410, other 4xx) is returned as-is by layer 1 -
    it is NOT a reason to start another engine. 5xx / 408 / transport errors are.

    When ``prefer_static_for_links`` is True (link discovery), the expensive browser render
    is only triggered if the static HTML yields too few anchors to be useful.

    ``project_id`` (default: the ambient ``project_scope``) selects the project's stable proxy; every
    engine in the chain uses that same proxy. No project / proxies disabled = direct connection.
    """

    # Track the final (post-redirect) URL; defaults to the input until a fetch resolves it
    final_url = url

    # === PHASE 1 SAFETY ADDITION ===
    # Large HTML protection
    MAX_HTML_SIZE = MAX_HTML_SIZE_MB * 1024 * 1024  # Convert MB to bytes

    # Validate URL format
    if not url or not isinstance(url, str):
        raise ValueError(f"Invalid URL: {url}")

    # Safe URL normalization - don't modify original
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            raise ValueError(f"Malformed URL: {url}")
    except Exception as e:
        raise ValueError(f"URL parsing failed: {url} - {e}")

    assert_public_url(url)
    run = _FetchRun(url, timeout, project_id, extra_headers)

    # Step 1: Check if this is a Shopify site or cached for JS rendering
    # For Shopify sites, use Playwright directly (more reliable than HTTP)
    domain = get_domain(url)
    is_shopify = False

    # Check if URL indicates Shopify
    if domain and ('shopify' in domain.lower() or 'myshopify.com' in url.lower()):
        is_shopify = True
        print(f"[FETCH] Shopify site detected, using Playwright directly: {safe_url(url)}")

    # Static-first mode (link discovery) skips the eager browser path; it will
    # escalate to a render later only if the static HTML has too few anchors.
    # _is_js_cached(url) is a per-URL decision (see cache docstring above) --
    # only THIS exact URL's own prior outcome can shortcut straight to a
    # browser render here, never another page's.
    if (is_shopify or _is_js_cached(url) is True) and not prefer_static_for_links:
        # Known-JS URL: skip the doomed static attempt and render first. Playwright is the
        # preferred renderer; Selenium only stands in when Playwright is not installed. If the
        # render fails we fall through to Requests (layer 1) and the chain continues from there.
        eager = METHOD_PLAYWRIGHT if PLAYWRIGHT_AVAILABLE else METHOD_SELENIUM
        rendered = run.run_chain([eager], _browser_html_usable, None, None)
        if rendered is not None and len(rendered.html) > 1000:
            _cache_js_domain(url)
            rendered.headers = {}
            return run.finish(rendered)
        if rendered is not None:
            print(f"[FETCH] {eager.capitalize()} returned minimal content, falling back to HTTP")
        else:
            print(f"[FETCH] {eager.capitalize()} unavailable or failed, falling back to HTTP")

    headers = {
        "User-Agent": _get_request_ua(),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1"
    }
    if extra_headers:
        headers.update(extra_headers)

    # === PHASE 2: HTTP retry with exponential backoff ===
    # NOTE: the previous HEAD-before-GET probe was removed. We now stream the GET
    # and abort mid-download if it exceeds MAX_HTML_SIZE, saving one full
    # round-trip (and TLS handshake) per page.
    http_error = None
    for attempt in range(2):  # Reduced from 3 to 2 — early detection catches JS sites faster
        proxy = run.proxy()
        log_fetch_event("FETCH_ATTEMPT", url, method=METHOD_REQUESTS, attempt=attempt + 1,
                        proxy=proxy.id if proxy else None)
        start_time = time.time()
        try:
            res, html = _download_html_streaming(url, headers, timeout, MAX_HTML_SIZE, proxy=proxy)
        except _NON_FALLBACK_REQUEST_ERRORS:
            raise  # malformed URL: no engine can fix it
        except requests.RequestException as e:
            http_error = e
            record_exception(proxy, e, url, run.project_id)
            print(f"[FETCH] HTTP attempt {attempt + 1} failed for {safe_url(url)}: {scrub_text(e, 100)}")
            if attempt == 0:
                # Single backoff: 0.5s
                backoff_time = 0.5
                print(f"[FETCH] Retrying in {backoff_time}s after attempt {attempt + 1} failure")
                time.sleep(backoff_time)
            continue

        final_url = res.url or url  # post-redirect URL from the HTTP response
        resp_headers = dict(res.headers)
        response_time_ms = int((time.time() - start_time) * 1000)
        record_response(proxy, res.status_code, html, url, run.project_id)

        # === Legitimate error answer (404/403/401/410/other 4xx) ===
        # The site answered; another engine would get the same answer. Return it
        # untouched - the caller's existing non-200 handling classifies it.
        if res.status_code >= 400 and not status_requires_fallback(res.status_code):
            return run.finish(run.requests_result(html, res.status_code, response_time_ms, resp_headers, final_url))

        # Single-pass parse: parse the HTML once and reuse the soup for both
        # JS detection and (in static-first mode) anchor counting.
        soup = BeautifulSoup(html, "lxml")

        # === Response integrity validation ===
        # Must run before the static-first short-circuit below — a
        # corrupted/still-compressed body could coincidentally contain
        # enough '<a' -like byte noise to pass the anchor-count check,
        # so integrity is checked first, unconditionally, for every
        # caller (PAGE_SCRAPING and LINK_DISCOVERY's prefer_static_for_links
        # mode alike). On failure, escalate through the engines exactly
        # like the JS-rendering-needed path below — a browser's own
        # network stack decompresses every Content-Encoding correctly
        # regardless of what's importable in this Python process, so
        # this self-heals without any manual decompression code (no
        # double-decompression risk: no decompression code was added at
        # all, this only adds validation + reuses the existing fallback
        # chain). Scrapy is included: its own stack is another independent
        # decoder.
        is_valid, integrity_diagnostics = validate_html_integrity(html)
        if not is_valid:
            print(f"[FETCH] Response failed integrity validation for {safe_url(url)} | reason={integrity_diagnostics['reason']} | replacement_ratio={integrity_diagnostics['replacement_char_ratio']}")
            content_encoding = resp_headers.get('Content-Encoding') or resp_headers.get('content-encoding')

            run.record_requests(False, "invalid_html", elapsed_ms=response_time_ms)
            recovered = run.run_chain(
                [METHOD_PLAYWRIGHT, METHOD_SELENIUM, METHOD_SCRAPY], _browser_html_usable,
                METHOD_REQUESTS, "invalid_html")
            if recovered is not None:
                return run.finish(recovered)

            _fetch_stats.incr("final_failures")
            log_fetch_event("FETCH_FAILED", url,
                            attempts=",".join(a.method for a in run.attempts if not a.skipped),
                            reason="invalid_html")
            raise InvalidHtmlContentError(
                f"Response body failed HTML integrity validation for {url}",
                diagnostics={
                    **integrity_diagnostics,
                    "content_encoding": content_encoding,
                    "content_type": resp_headers.get('Content-Type') or resp_headers.get('content-type'),
                    "http_status": res.status_code,
                }
            )

        # === Static-first short-circuit (link discovery) ===
        # If the server-rendered HTML already contains enough anchors, trust
        # it and skip the browser entirely — even for SPA/Shopify markers.
        if prefer_static_for_links:
            anchor_count = len(soup.find_all("a", href=True))
            if anchor_count >= MIN_STATIC_ANCHORS:
                return run.finish(run.requests_result(html, res.status_code, response_time_ms, resp_headers, final_url))
            print(f"[FETCH] Static HTML had only {anchor_count} anchors for {safe_url(url)}, considering render")

        # === Early framework detection / JS detection — escalate to a rendered DOM ===
        framework = detect_js_framework_early(html, resp_headers)
        needs_js = False
        if framework:
            print(f"[FETCH] Framework detected: {framework} for {safe_url(url)}, skipping to browser")
            needs_js = True
        elif needs_js_rendering(html, soup=soup):
            print(f"[FETCH] JS rendering detected for {safe_url(url)}, switching to browser")
            needs_js = True

        if needs_js:
            _cache_js_domain(url)
            _fetch_stats.incr("requests_js_escalations")
            # Requests succeeded, so Scrapy is not offered here: it cannot execute JS and would
            # only re-fetch the same static HTML. Playwright, then Selenium; if neither can
            # render, the static HTML below is still returned (unchanged legacy degradation).
            rendered = run.run_chain([METHOD_PLAYWRIGHT, METHOD_SELENIUM], _browser_html_usable,
                                     METHOD_REQUESTS, "js_rendering_required")
            if rendered is not None and len(rendered.html) > 1000:
                if not rendered.headers:
                    rendered.headers = resp_headers  # engines expose no headers; keep the HTTP ones
                return run.finish(rendered)
            if rendered is not None:
                print(f"[FETCH] Browser returned minimal content ({len(rendered.html)} chars), using HTTP HTML")
            elif not (PLAYWRIGHT_AVAILABLE or SELENIUM_AVAILABLE):
                print(f"[FETCH] No browser available, using HTTP-only HTML")
            else:
                print(f"[FETCH] Browser rendering failed, using HTTP HTML")

        return run.finish(run.requests_result(html, res.status_code, response_time_ms, resp_headers, final_url))

    # === Requests failed on both tries: Playwright -> Selenium -> Scrapy ===
    http_reason = classify_failure_reason(http_error)
    run.record_requests(False, http_reason, http_error)
    run.primary_error = http_error
    print(f"[FETCH] All HTTP attempts failed, using browser fallback for {safe_url(url)}")
    if classify_exception(http_error) is not Outcome.PROXY_FAULT:
        # Remember "this URL needs a browser" - but not when the proxy was at fault: that says nothing
        # about the page, and would send the URL to Playwright first even after the proxy is replaced.
        _cache_js_domain(url)

    recovered = run.run_chain([METHOD_PLAYWRIGHT, METHOD_SELENIUM, METHOD_SCRAPY], _browser_html_usable,
                              METHOD_REQUESTS, http_reason)
    if recovered is not None:
        return run.finish(recovered)
    raise run.fail()


def fetch_html(url: str, timeout: int = 8, prefer_static_for_links: bool = False,
               project_id: "str | None" = None, cache_bypass: bool = False) -> tuple[str, int, int, dict, str]:
    """Primary HTML fetching: Requests -> Playwright -> Selenium -> Scrapy (see ``fetch_html_ex``).

    Returns: (html, status_code, response_time_ms, response_headers, final_url)
             final_url is the post-redirect URL (falls back to the input url).
    Raises FetchFailedError (every engine failed), InvalidHtmlContentError (a body arrived
    but no engine produced valid HTML) or ValueError (bad URL / oversized body).
    """
    if not cache_bypass:
        return fetch_html_ex(url, timeout, prefer_static_for_links, project_id).as_tuple()
    # Verification scrape: unique query parameter + no-cache headers on the request; the parameter
    # is removed from the returned final_url (callers store the original URL).
    result = fetch_html_ex(cache_bypass_url(url), timeout, prefer_static_for_links, project_id,
                           extra_headers=dict(CACHE_BYPASS_HEADERS))
    result.final_url = strip_cache_bypass(result.final_url) or url
    return result.as_tuple()
