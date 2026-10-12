"""SSRF-safe page fetching for customer-supplied website URLs.

Why this exists: the onboarding "continue with your website" path hands a
user-typed URL to this worker, which fetches it from inside our network. A
syntactic check on the URL (done by the Node API) cannot stop:

  * a public-looking hostname whose DNS record points at 10.x / 127.0.0.1 /
    169.254.169.254 (cloud metadata), or
  * a public page that 302-redirects to one of those.

So every hop - the original URL and each redirect - is validated here, the
hostname is resolved by us, every resolved address must be globally routable,
and the connection is then made to that *validated address* (not re-resolved by
the HTTP client), which closes the DNS-rebinding window between "check" and
"connect". The body is streamed and capped, so a huge response cannot exhaust
memory before a size check runs.

Nothing here logs or returns URLs' credentials/response bodies; callers get a
short machine-readable `code` on every failure.
"""

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from typing import Awaitable, Callable, List, Optional
from urllib.parse import urljoin, urlsplit

import httpx

MAX_REDIRECTS = 5
MAX_HTML_BYTES = 5 * 1024 * 1024  # hard cap on bytes actually read from the socket
ALLOWED_PORTS = (None, 80, 443)
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
INTERNAL_SUFFIXES = (".local", ".localhost", ".internal", ".intranet", ".lan", ".home", ".corp", ".home.arpa")
METADATA_HOSTS = ("metadata", "metadata.google.internal", "instance-data")


class FetchError(Exception):
    """A fetch failed in a way the caller should report with `code`."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class BlockedUrlError(FetchError):
    def __init__(self, message: str = "This URL is not allowed for security reasons"):
        super().__init__("blocked_url", message)


Resolver = Callable[[str, int], Awaitable[List[str]]]


def is_public_ip(address: str) -> bool:
    """True only for globally routable addresses (not private/loopback/link-local/
    CGNAT/reserved/multicast, and not an IPv4-mapped IPv6 wrapper around one)."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public_ip(str(ip.ipv4_mapped))
        if ip.sixtofour is not None and not is_public_ip(str(ip.sixtofour)):
            return False
        if ip.teredo is not None:
            return False
    return bool(ip.is_global) and not ip.is_multicast


async def resolve_public_addresses(host: str, port: int) -> List[str]:
    """Resolve `host` and require EVERY returned address to be public.

    Requiring all (not just one) stops a record set that mixes a public and an
    internal address from being used to reach the internal one.
    """
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None

    if literal is not None:
        if not is_public_ip(host):
            raise BlockedUrlError()
        return [host]

    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise FetchError("dns_failed", "Could not find this website. Please check the address.")

    addresses: List[str] = []
    for info in infos:
        addr = info[4][0]
        if addr not in addresses:
            addresses.append(addr)
    if not addresses:
        raise FetchError("dns_failed", "Could not find this website. Please check the address.")
    if not all(is_public_ip(a) for a in addresses):
        raise BlockedUrlError()
    return addresses


@dataclass
class PinnedTarget:
    request_url: str   # URL to connect to - hostname replaced by the validated IP
    host_header: str   # original Host (with non-default port)
    sni_hostname: Optional[str]  # original hostname for TLS SNI (https only)
    display_url: str   # the validated original URL (for resolving relative redirects)


def validate_url_syntax(url: str):
    """Scheme/credentials/port/hostname checks. Returns the SplitResult."""
    if not isinstance(url, str) or not url.strip() or len(url) > 2048:
        raise BlockedUrlError("Invalid URL")
    try:
        parts = urlsplit(url.strip())
        port = parts.port  # raises ValueError on a malformed port
    except ValueError:
        raise BlockedUrlError("Invalid URL")

    if parts.scheme not in ("http", "https"):
        raise BlockedUrlError("Only HTTP and HTTPS URLs are allowed")
    if parts.username or parts.password:
        raise BlockedUrlError()
    if port not in ALLOWED_PORTS:
        raise BlockedUrlError()

    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise BlockedUrlError("Invalid URL")
    if host == "localhost" or host in METADATA_HOSTS or host.endswith(INTERNAL_SUFFIXES):
        raise BlockedUrlError()
    return parts


async def pin_target(url: str, resolver: Resolver = resolve_public_addresses) -> PinnedTarget:
    parts = validate_url_syntax(url)
    host = parts.hostname.lower().rstrip(".")
    port = parts.port or (443 if parts.scheme == "https" else 80)

    addresses = await resolver(host, port)
    ip = addresses[0]
    netloc_ip = f"[{ip}]" if ":" in ip else ip
    if parts.port:
        netloc_ip = f"{netloc_ip}:{parts.port}"

    host_header = host if not parts.port else f"{host}:{parts.port}"
    path = parts.path or "/"
    request_url = f"{parts.scheme}://{netloc_ip}{path}" + (f"?{parts.query}" if parts.query else "")
    return PinnedTarget(
        request_url=request_url,
        host_header=host_header,
        sni_hostname=host if parts.scheme == "https" else None,
        display_url=url.strip(),
    )


async def safe_fetch_html(
    url: str,
    *,
    resolver: Resolver = resolve_public_addresses,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    timeout: float = 25.0,
    max_bytes: int = MAX_HTML_BYTES,
    user_agent: str = "OditoBot/1.0 (+https://odito.ai/bot)",
) -> str:
    """Fetch an HTML page, validating every redirect hop. Raises FetchError."""
    current = url
    # verify=False is a deliberate, pre-existing choice (small-business sites with
    # broken certificates); it is safe here only because we connect to an IP we
    # validated ourselves rather than trusting the certificate to prove identity.
    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, verify=False, transport=transport
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            target = await pin_target(current, resolver)
            extensions = {"sni_hostname": target.sni_hostname} if target.sni_hostname else {}
            headers = {
                "Host": target.host_header,
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            }
            async with client.stream("GET", target.request_url, headers=headers, extensions=extensions) as response:
                if response.status_code in REDIRECT_STATUSES:
                    location = response.headers.get("location")
                    if not location:
                        raise FetchError("http_error", "The website returned an invalid redirect.")
                    current = urljoin(target.display_url, location)
                    continue

                if response.status_code >= 400:
                    raise FetchError("http_error", f"The website responded with an error (HTTP {response.status_code}).")

                content_type = response.headers.get("content-type", "")
                if "text/html" not in content_type and "application/xhtml" not in content_type:
                    raise FetchError("not_html", "This address does not return a web page.")

                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes * 4:
                    raise FetchError("too_large", "This web page is too large to analyze.")

                chunks, size = [], 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        chunks.append(chunk[: max_bytes - (size - len(chunk))])
                        break  # truncate: structured data we need lives near the top
                    chunks.append(chunk)
                encoding = response.charset_encoding or "utf-8"
                try:
                    return b"".join(chunks).decode(encoding, errors="replace")
                except LookupError:
                    return b"".join(chunks).decode("utf-8", errors="replace")

    raise FetchError("too_many_redirects", "This website redirected too many times.")
