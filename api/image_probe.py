"""SSRF-safe image verification for schema logo candidates.

Answers one question about a URL that came out of a customer's website: "does this
URL actually serve an image, and how big is it?" - without trusting the status line,
the file extension or the Content-Type header, and without being usable as a request
forgery primitive.

Reuses api.safe_fetch (not a second HTTP client): every hop - the original URL and
each redirect - is validated, the hostname is resolved by us, every resolved address
must be globally routable, and the connection is made to that validated address, so a
DNS record that flips to 169.254.169.254 between "check" and "connect" cannot be used.
The body is streamed and capped.

HEAD is deliberately not used: many servers and CDNs answer HEAD with 403/405/404 for
assets that GET serves fine, and a HEAD response says nothing about the bytes. A single
bounded GET gives status, redirects, bytes and dimensions in one request.

Image type is decided from the bytes (PNG/JPEG/GIF/WebP/BMP/ICO/SVG signatures);
dimensions are measured from the file header, never assumed.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass, asdict
from typing import Optional, Tuple
from urllib.parse import urljoin

import httpx

from api.safe_fetch import (
    BlockedUrlError,
    FetchError,
    MAX_REDIRECTS,
    REDIRECT_STATUSES,
    Resolver,
    pin_target,
    resolve_public_addresses,
)

MAX_IMAGE_BYTES = 2 * 1024 * 1024      # a logo larger than this is not a usable schema logo
MIN_IMAGE_SIDE = 16                    # smaller is a tracking pixel / spacer, not a logo
DEFAULT_TIMEOUT = 8.0


# ─── Byte-level sniffing ────────────────────────────────────────────────────

def _jpeg_size(data: bytes) -> Optional[Tuple[int, int]]:
    i, n = 2, len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if marker == 0xFF:
            i += 1
            continue
        seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(">HH", data[i + 5:i + 9])
            return width, height
        i += 2 + seg_len
    return None


def _webp_size(data: bytes) -> Optional[Tuple[int, int]]:
    chunk = data[12:16]
    if chunk == b"VP8 " and len(data) >= 30:
        width, height = struct.unpack("<HH", data[26:30])
        return width & 0x3FFF, height & 0x3FFF
    if chunk == b"VP8L" and len(data) >= 25:
        b0, b1, b2, b3 = data[21:25]
        return 1 + (((b1 & 0x3F) << 8) | b0), 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
    if chunk == b"VP8X" and len(data) >= 30:
        return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
    return None


_SVG_PROLOG = re.compile(rb"^\s*(?:\xef\xbb\xbf)?(?:<\?xml[^>]*\?>\s*|<!--.*?-->\s*|<!DOCTYPE[^>]*>\s*)*", re.S | re.I)
_SVG_ROOT = re.compile(rb"^<svg\b([^>]*)>", re.I)


def _svg_size(data: bytes) -> Optional[Tuple[Optional[int], Optional[int]]]:
    """(width, height) for an SVG document, (None, None) if it has no usable size, None if it is not an SVG."""
    head = data[:8192]
    rest = head[_SVG_PROLOG.match(head).end():]
    root = _SVG_ROOT.match(rest)
    if not root:
        return None
    attrs = root.group(1).decode("utf-8", errors="ignore")

    def attr(name: str) -> Optional[str]:
        m = re.search(rf'\b{name}\s*=\s*["\']([^"\']+)["\']', attrs, re.I)
        return m.group(1) if m else None

    def px(value: Optional[str]) -> Optional[int]:
        if not value:
            return None
        m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(px)?\s*", value)
        return int(round(float(m.group(1)))) if m else None

    width, height = px(attr("width")), px(attr("height"))
    if width is None or height is None:
        vb = attr("viewBox")
        if vb:
            parts = re.split(r"[\s,]+", vb.strip())
            if len(parts) == 4:
                try:
                    width = width or int(round(float(parts[2])))
                    height = height or int(round(float(parts[3])))
                except ValueError:
                    pass
    return width, height


def sniff_image(data: bytes) -> Optional[Tuple[str, Optional[int], Optional[int]]]:
    """(format, width, height) from the file's own bytes, or None when it is not an image we recognise."""
    if len(data) < 10:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return "png", width, height
    if data.startswith((b"GIF87a", b"GIF89a")):
        width, height = struct.unpack("<HH", data[6:10])
        return "gif", width, height
    if data.startswith(b"\xff\xd8"):
        size = _jpeg_size(data)
        return ("jpeg", *size) if size else None
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        size = _webp_size(data)
        return ("webp", *size) if size else None
    if data.startswith(b"BM") and len(data) >= 26:
        width, height = struct.unpack("<ii", data[18:26])
        return "bmp", abs(width), abs(height)
    if data[:4] == b"\x00\x00\x01\x00" and len(data) >= 22:
        w, h = data[6] or 256, data[7] or 256
        return "ico", w, h
    svg = _svg_size(data)
    if svg is not None:
        return "svg", svg[0], svg[1]
    return None


# ─── Probe ──────────────────────────────────────────────────────────────────

@dataclass
class ImageProbe:
    url: str
    ok: bool
    status: str                      # ok | http_error | not_image | too_large | too_small | blocked | dns_failed | timeout | connection_failed | too_many_redirects | invalid_url
    http_status: Optional[int] = None
    final_url: Optional[str] = None
    content_type: Optional[str] = None
    format: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    bytes_read: int = 0
    redirects: int = 0
    content_type_mismatch: bool = False
    # True only when the asset itself is demonstrably unusable (404/410, a 200 that is not an
    # image, a tracking pixel). Timeouts, DNS failures, blocked destinations and 401/403/429/5xx
    # say nothing certain about the asset, so they are never "conclusive".
    conclusive: bool = False
    reason: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


def _result(url: str, status: str, reason: str, conclusive: bool = False, **kw) -> ImageProbe:
    return ImageProbe(url=url, ok=False, status=status, reason=reason, conclusive=conclusive, **kw)


async def probe_image(
    url: str,
    *,
    resolver: Resolver = resolve_public_addresses,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_IMAGE_BYTES,
    user_agent: str = "OditoBot/1.0 (+https://odito.ai/bot)",
) -> ImageProbe:
    """Fetch `url` with a single bounded GET and report what it really is. Never raises for a bad target."""
    current = url
    redirects = 0
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, verify=False, transport=transport) as client:
            for _ in range(MAX_REDIRECTS + 1):
                target = await pin_target(current, resolver)
                extensions = {"sni_hostname": target.sni_hostname} if target.sni_hostname else {}
                headers = {
                    "Host": target.host_header,
                    "User-Agent": user_agent,
                    "Accept": "image/avif,image/webp,image/png,image/svg+xml,image/*;q=0.8",
                }
                async with client.stream("GET", target.request_url, headers=headers, extensions=extensions) as response:
                    if response.status_code in REDIRECT_STATUSES:
                        location = response.headers.get("location")
                        if not location:
                            return _result(url, "http_error", "Redirect without a Location header", http_status=response.status_code, redirects=redirects)
                        current = urljoin(target.display_url, location)
                        redirects += 1
                        continue

                    content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower() or None
                    common = dict(http_status=response.status_code, final_url=target.display_url, content_type=content_type, redirects=redirects)

                    if response.status_code >= 400:
                        gone = response.status_code in (404, 410)
                        return _result(url, "http_error", f"HTTP {response.status_code}", conclusive=gone, **common)

                    declared = response.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > max_bytes:
                        return _result(url, "too_large", f"Image is larger than {max_bytes // 1024} KB", conclusive=True, **common)

                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            return _result(url, "too_large", f"Image is larger than {max_bytes // 1024} KB", conclusive=True, bytes_read=size, **common)
                        chunks.append(chunk)
                    body = b"".join(chunks)

                    sniffed = sniff_image(body)
                    if not sniffed:
                        return _result(url, "not_image", "The URL answered successfully but the response is not an image file", conclusive=True, bytes_read=size, **common)

                    fmt, width, height = sniffed
                    if width is not None and height is not None and (width <= 0 or height <= 0 or min(width, height) < MIN_IMAGE_SIDE):
                        return _result(url, "too_small", f"Image is only {width}x{height}px", conclusive=True, bytes_read=size, format=fmt, width=width, height=height, **common)

                    mismatch = not (content_type or "").startswith("image/") if content_type else False
                    return ImageProbe(
                        url=url, ok=True, status="ok", http_status=response.status_code, final_url=target.display_url,
                        content_type=content_type, format=fmt, width=width, height=height, bytes_read=size,
                        redirects=redirects, content_type_mismatch=mismatch, conclusive=True,
                    )
            return _result(url, "too_many_redirects", "Too many redirects", redirects=redirects)
    except BlockedUrlError:
        return _result(url, "blocked", "This URL points somewhere that is not allowed (non-public address, credentials or non-standard port)", redirects=redirects)
    except FetchError as e:
        status = "dns_failed" if e.code == "dns_failed" else "invalid_url"
        return _result(url, status, e.message, redirects=redirects)
    except httpx.TimeoutException:
        return _result(url, "timeout", "The server did not respond in time", redirects=redirects)
    except httpx.HTTPError:
        return _result(url, "connection_failed", "Could not connect to the server", redirects=redirects)
