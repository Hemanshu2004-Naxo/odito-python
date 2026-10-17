"""Image verification tests (stdlib unittest, no network, no real DNS).

Run from python_workers/:
    python -m unittest api.test_image_probe -v

DNS is an injected resolver and HTTP is httpx.MockTransport, exactly as in
test_safe_fetch.py, so these prove status handling, byte sniffing, dimension
measurement, redirect re-validation and the SSRF refusals without any I/O.
"""

import ipaddress
import struct
import unittest
import zlib

import httpx

from api.image_probe import MAX_IMAGE_BYTES, probe_image, sniff_image
from api.logo_verification import MAX_CANDIDATES, verify_urls
from api.safe_fetch import BlockedUrlError, FetchError, is_public_ip, resolve_public_addresses


# ─── Real (tiny) image bytes ────────────────────────────────────────────────

def png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x80" * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def gif(width: int, height: int) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00;"


def jpeg(width: int, height: int) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = b"\xff\xc0" + struct.pack(">H", 11) + b"\x08" + struct.pack(">HH", height, width) + b"\x01\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof + b"\xff\xd9"


def webp_vp8x(width: int, height: int) -> bytes:
    payload = b"VP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00" + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", 4 + len(payload)) + b"WEBP" + payload


def svg(attrs: str = 'width="200" height="80"') -> bytes:
    return f'<?xml version="1.0"?>\n<!-- logo -->\n<svg xmlns="http://www.w3.org/2000/svg" {attrs}><rect width="10" height="10"/></svg>'.encode()


HTML_404_PAGE = b"<!doctype html><html><head><title>Not found</title></head><body><h1>Page not found</h1></body></html>"


def resolver_for(mapping):
    async def resolve(host, port):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            return await resolve_public_addresses(host, port)
        if host not in mapping:
            raise FetchError("dns_failed", "Could not find this website. Please check the address.")
        addrs = mapping[host]
        if not all(is_public_ip(a) for a in addrs):
            raise BlockedUrlError()
        return addrs

    return resolve


PUBLIC = resolver_for({"example.com": ["93.184.216.34"], "cdn.example.net": ["93.184.216.35"], "evil.test": ["10.0.0.7"], "meta.test": ["169.254.169.254"]})


async def run(handler, url="https://example.com/logo.png", **kw):
    return await probe_image(url, resolver=PUBLIC, transport=httpx.MockTransport(handler), **kw)


def image_response(body, ctype="image/png", status=200):
    return httpx.Response(status, content=body, headers={"content-type": ctype})


class SniffTests(unittest.TestCase):
    def test_png_dimensions_are_read_from_the_header(self):
        self.assertEqual(sniff_image(png(178, 59)), ("png", 178, 59))

    def test_jpeg_gif_webp_dimensions(self):
        self.assertEqual(sniff_image(jpeg(300, 120)), ("jpeg", 300, 120))
        self.assertEqual(sniff_image(gif(64, 32)), ("gif", 64, 32))
        self.assertEqual(sniff_image(webp_vp8x(512, 128)), ("webp", 512, 128))

    def test_svg_uses_width_height_then_viewbox(self):
        self.assertEqual(sniff_image(svg()), ("svg", 200, 80))
        self.assertEqual(sniff_image(svg('viewBox="0 0 120 40"')), ("svg", 120, 40))
        self.assertEqual(sniff_image(svg('')), ("svg", None, None))

    def test_html_and_text_are_not_images(self):
        self.assertIsNone(sniff_image(HTML_404_PAGE))
        self.assertIsNone(sniff_image(b"just some text that is long enough"))
        self.assertIsNone(sniff_image(b"<html><body><svg width='10' height='10'></svg></body></html>"))

    def test_truncated_garbage_is_not_an_image(self):
        self.assertIsNone(sniff_image(b"\x89PNG"))
        self.assertIsNone(sniff_image(b""))


class ProbeStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_valid_png_is_ok_with_measured_dimensions(self):
        r = await run(lambda req: image_response(png(178, 59)))
        self.assertTrue(r.ok)
        self.assertEqual((r.status, r.format, r.width, r.height), ("ok", "png", 178, 59))
        self.assertEqual(r.content_type, "image/png")

    async def test_404_is_conclusively_broken(self):
        r = await run(lambda req: httpx.Response(404, content=HTML_404_PAGE, headers={"content-type": "text/html"}))
        self.assertFalse(r.ok)
        self.assertEqual((r.status, r.http_status, r.conclusive), ("http_error", 404, True))

    async def test_403_and_503_are_not_conclusive(self):
        for code in (401, 403, 429, 500, 503):
            r = await run(lambda req, c=code: httpx.Response(c))
            self.assertEqual((r.status, r.conclusive), ("http_error", False), code)

    async def test_http_200_html_error_page_is_not_an_image(self):
        r = await run(lambda req: httpx.Response(200, content=HTML_404_PAGE, headers={"content-type": "text/html"}))
        self.assertEqual((r.ok, r.status, r.conclusive), (False, "not_image", True))

    async def test_extension_and_200_alone_are_not_trusted(self):
        r = await run(lambda req: image_response(HTML_404_PAGE, ctype="image/png"), url="https://example.com/logo.png")
        self.assertEqual(r.status, "not_image")

    async def test_bytes_decide_not_the_content_type_header(self):
        r = await run(lambda req: image_response(png(100, 100), ctype="text/html"))
        self.assertTrue(r.ok)
        self.assertTrue(r.content_type_mismatch)

    async def test_head_is_never_needed_get_works_when_head_would_be_rejected(self):
        methods = []

        def handler(req):
            methods.append(req.method)
            return httpx.Response(405) if req.method == "HEAD" else image_response(png(120, 120))

        r = await run(handler)
        self.assertTrue(r.ok)
        self.assertEqual(methods, ["GET"])

    async def test_redirect_to_a_valid_image_is_followed_and_reported(self):
        def handler(req):
            if req.headers["host"] == "example.com":
                return httpx.Response(301, headers={"location": "https://cdn.example.net/assets/logo.webp"})
            return image_response(webp_vp8x(400, 100), ctype="image/webp")

        r = await run(handler)
        self.assertTrue(r.ok)
        self.assertEqual((r.redirects, r.format, r.width, r.height), (1, "webp", 400, 100))
        self.assertEqual(r.final_url, "https://cdn.example.net/assets/logo.webp")

    async def test_relative_redirect_is_resolved_against_the_hop(self):
        def handler(req):
            if req.url.path.endswith("/old.png"):
                return httpx.Response(302, headers={"location": "/new.png"})
            return image_response(png(80, 80))

        r = await run(handler, url="https://example.com/a/old.png")
        self.assertTrue(r.ok)
        self.assertEqual(r.final_url, "https://example.com/new.png")

    async def test_redirect_loop_is_cut_off(self):
        r = await run(lambda req: httpx.Response(302, headers={"location": "https://example.com/again.png"}))
        self.assertEqual(r.status, "too_many_redirects")

    async def test_tracking_pixel_is_too_small_to_be_a_logo(self):
        r = await run(lambda req: image_response(gif(1, 1), ctype="image/gif"))
        self.assertEqual((r.ok, r.status, r.conclusive), (False, "too_small", True))

    async def test_oversized_body_is_rejected_while_streaming(self):
        big = png(100, 100) + b"\x00" * (MAX_IMAGE_BYTES + 10)
        r = await run(lambda req: image_response(big))
        self.assertEqual(r.status, "too_large")

    async def test_declared_oversize_is_rejected_from_the_header(self):
        r = await run(lambda req: httpx.Response(200, content=png(10 + 10, 20), headers={"content-type": "image/png", "content-length": str(MAX_IMAGE_BYTES + 1)}))
        self.assertEqual(r.status, "too_large")

    async def test_timeout_is_not_a_broken_logo(self):
        def handler(req):
            raise httpx.ConnectTimeout("slow")

        r = await run(handler)
        self.assertEqual((r.status, r.conclusive), ("timeout", False))

    async def test_connection_error_is_not_a_broken_logo(self):
        def handler(req):
            raise httpx.ConnectError("refused")

        r = await run(handler)
        self.assertEqual((r.status, r.conclusive), ("connection_failed", False))

    async def test_unresolvable_host(self):
        r = await probe_image("https://nope.invalid/logo.png", resolver=PUBLIC, transport=httpx.MockTransport(lambda req: image_response(png(50, 50))))
        self.assertEqual((r.status, r.conclusive), ("dns_failed", False))


class ProbeSsrfTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_resolution_is_blocked_before_any_request(self):
        sent = []
        r = await run(lambda req: sent.append(req) or image_response(png(50, 50)), url="https://evil.test/logo.png")
        self.assertEqual((r.status, r.conclusive), ("blocked", False))
        self.assertEqual(sent, [])

    async def test_cloud_metadata_address_is_blocked(self):
        sent = []
        for url in ("https://meta.test/latest", "http://169.254.169.254/latest/meta-data/", "http://metadata.google.internal/x.png"):
            r = await run(lambda req: sent.append(req) or image_response(png(50, 50)), url=url)
            self.assertEqual(r.status, "blocked", url)
        self.assertEqual(sent, [])

    async def test_loopback_literals_and_localhost_are_blocked(self):
        for url in ("http://127.0.0.1/logo.png", "http://localhost/logo.png", "https://[::1]/logo.png", "http://0.0.0.0/logo.png", "http://[::ffff:127.0.0.1]/logo.png"):
            r = await run(lambda req: image_response(png(50, 50)), url=url)
            self.assertEqual(r.status, "blocked", url)

    async def test_unsafe_schemes_credentials_and_ports_are_refused(self):
        for url in ("file:///etc/passwd", "ftp://example.com/logo.png", "gopher://example.com/", "https://user:pw@example.com/logo.png", "https://example.com:8443/logo.png", "javascript:alert(1)"):
            r = await run(lambda req: image_response(png(50, 50)), url=url)
            self.assertFalse(r.ok, url)
            self.assertIn(r.status, ("blocked", "invalid_url"), url)

    async def test_redirect_to_an_internal_service_is_blocked_on_the_hop(self):
        def handler(req):
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

        r = await run(handler)
        self.assertEqual(r.status, "blocked")

    async def test_redirect_to_a_hostname_that_resolves_privately_is_blocked(self):
        seen_hosts = []

        def handler(req):
            seen_hosts.append(req.headers["host"])
            return httpx.Response(302, headers={"location": "https://evil.test/internal.png"})

        r = await run(handler)
        self.assertEqual(r.status, "blocked")
        self.assertEqual(seen_hosts, ["example.com"])

    async def test_connection_goes_to_the_validated_ip_not_the_hostname(self):
        urls = []
        await run(lambda req: urls.append(str(req.url)) or image_response(png(50, 50)))
        self.assertEqual(urls, ["https://93.184.216.34/logo.png"])


class VerifyUrlsTests(unittest.IsolatedAsyncioTestCase):
    async def test_dedupes_caps_and_preserves_order(self):
        calls = []

        async def prober(u):
            calls.append(u)
            from api.image_probe import ImageProbe
            return ImageProbe(url=u, ok=True, status="ok")

        urls = ["https://example.com/a.png", "https://example.com/a.png", " https://example.com/b.png "] + [f"https://example.com/{i}.png" for i in range(10)]
        out = await verify_urls(urls, prober=prober)
        self.assertEqual(len(out), MAX_CANDIDATES)
        self.assertEqual([r.url for r in out][:2], ["https://example.com/a.png", "https://example.com/b.png"])
        self.assertEqual(len(calls), MAX_CANDIDATES)

    async def test_non_strings_are_ignored(self):
        async def prober(u):
            from api.image_probe import ImageProbe
            return ImageProbe(url=u, ok=True, status="ok")

        out = await verify_urls([None, 5, "", "https://example.com/a.png"], prober=prober)
        self.assertEqual([r.url for r in out], ["https://example.com/a.png"])


if __name__ == "__main__":
    unittest.main()
