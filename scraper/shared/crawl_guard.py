"""Keeps the crawler away from internal addresses, and decides Chrome's sandbox.

Crawled URLs come from users and from the pages of crawled sites, so any of them (or a redirect) can point at this
server's own services, the private network or a cloud metadata address. Every engine asks this module first.

  * assert_public_url(url)      raises BlockedCrawlUrl when the host is, or resolves to, a non-public address
  * check_redirect(response)    `requests` response hook: the same check for each redirect, before it is followed
  * httpx_request_hook          the same check for httpx, which calls it for every redirect hop
  * chrome_no_sandbox()         True only when CHROME_NO_SANDBOX=true (see below)

A host that does not resolve is let through: the fetch then fails with its normal DNS error.
Known limit: Chrome follows redirects and resolves names itself, so for the browser engines a redirect is only judged
after it happened (the result is discarded). Block private ranges for this user in the server's firewall as well.
"""

import asyncio
import ipaddress
import os
import socket
import threading
import time
from urllib.parse import urljoin, urlsplit

import requests

from api.safe_fetch import INTERNAL_SUFFIXES, METADATA_HOSTS, is_public_ip

_TTL_SECONDS = 60
_MAX_CACHED_HOSTS = 5000
_cache: dict = {}
_lock = threading.Lock()


class BlockedCrawlUrl(requests.exceptions.InvalidURL):
    """Also a requests error and a ValueError, so existing handlers apply; never worth another engine."""

    fetch_reason = "blocked_url"

    def __init__(self):
        super().__init__("This URL is not allowed for security reasons")


def _host_is_public(host: str) -> bool:
    if host == "localhost" or host in METADATA_HOSTS or host.endswith(INTERNAL_SUFFIXES):
        return False
    try:
        ipaddress.ip_address(host)
        return is_public_ip(host)
    except ValueError:
        pass
    now = time.monotonic()
    with _lock:
        hit = _cache.get(host)
    if hit and hit[0] > now:
        return hit[1]
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return True  # does not resolve: nothing to reach
    ok = all(is_public_ip(info[4][0]) for info in infos)
    with _lock:
        if len(_cache) >= _MAX_CACHED_HOSTS:
            _cache.clear()
        _cache[host] = (now + _TTL_SECONDS, ok)
    return ok


def is_allowed_url(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return True  # malformed: the fetch itself rejects it with its usual error
    return not host or _host_is_public(host)


def assert_public_url(url: str) -> None:
    if not is_allowed_url(url):
        raise BlockedCrawlUrl()


def check_redirect(response, *args, **kwargs):
    location = response.headers.get("location") if response.is_redirect else None
    if location:
        assert_public_url(urljoin(response.url, location))


async def is_allowed_url_async(url: str) -> bool:
    return await asyncio.to_thread(is_allowed_url, url)


async def httpx_request_hook(request) -> None:
    if not await is_allowed_url_async(str(request.url)):
        raise BlockedCrawlUrl()


async def block_internal_requests(page) -> None:
    """Async Playwright page: abort requests to internal addresses, hand the rest to the page's other routes."""
    async def handle(route):
        await (route.fallback() if await is_allowed_url_async(route.request.url) else route.abort())
    await page.route("**/*", handle)


def chrome_no_sandbox() -> bool:
    """Chrome's sandbox is what stops a hostile page from reaching the server, so it stays on by default.

    Chrome refuses to start as root with its sandbox on: run the workers as a normal user. CHROME_NO_SANDBOX=true is
    only for a container that gives the same protection itself.
    """
    return os.getenv("CHROME_NO_SANDBOX", "").strip().lower() == "true"


def sandbox_args() -> list:
    return ["--no-sandbox", "--disable-setuid-sandbox"] if chrome_no_sandbox() else []
