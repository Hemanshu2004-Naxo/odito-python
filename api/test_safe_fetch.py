"""SSRF-safe fetching tests (stdlib unittest, no network, no real DNS).

Run from python_workers/:
    python -m unittest api.test_safe_fetch -v

DNS is replaced with an injected resolver and HTTP with httpx.MockTransport, so
these prove the validation order (resolve -> check -> connect to the validated
IP) and the redirect/size behaviour without touching the network.
"""

import ipaddress
import unittest

import httpx

from api.safe_fetch import (
    BlockedUrlError,
    FetchError,
    is_public_ip,
    pin_target,
    resolve_public_addresses,
    safe_fetch_html,
    validate_url_syntax,
)

HTML = {"content-type": "text/html; charset=utf-8"}


def resolver_for(mapping):
    """Fake DNS: host -> [addresses]. Records every lookup."""
    calls = []

    async def resolve(host, port):
        calls.append(host)
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            # IP literals never reach DNS in the real resolver - use it as-is.
            return await resolve_public_addresses(host, port)
        if host not in mapping:
            raise FetchError("dns_failed", "Could not find this website. Please check the address.")
        addrs = mapping[host]
        if not all(is_public_ip(a) for a in addrs):
            raise BlockedUrlError()
        return addrs

    resolve.calls = calls
    return resolve


class IsPublicIpTests(unittest.TestCase):
    def test_public_addresses(self):
        for ip in ("93.184.216.34", "8.8.8.8", "2606:4700:4700::1111"):
            self.assertTrue(is_public_ip(ip), ip)

    def test_internal_addresses_are_not_public(self):
        for ip in (
            "127.0.0.1", "10.0.0.5", "172.16.3.1", "192.168.1.1",
            "169.254.169.254",          # cloud metadata
            "100.64.0.1",               # CGNAT
            "0.0.0.0", "224.0.0.1",
            "::1", "fe80::1", "fc00::1",
            "::ffff:127.0.0.1", "::ffff:10.0.0.1",  # IPv4-mapped wrappers
            "not-an-ip",
        ):
            self.assertFalse(is_public_ip(ip), ip)


class ValidateUrlSyntaxTests(unittest.TestCase):
    def test_rejects_unsupported_schemes_credentials_ports_and_internal_names(self):
        for bad in (
            "file:///etc/passwd", "ftp://example.com", "javascript:alert(1)",
            "http://user:pw@example.com", "https://example.com:8443/", "http://example.com:22",
            "http://localhost/", "http://foo.localhost/", "http://svc.internal/",
            "http://metadata.google.internal/computeMetadata/v1/", "http:///nohost", "", "x" * 3000,
        ):
            with self.assertRaises(BlockedUrlError, msg=bad):
                validate_url_syntax(bad)

    def test_accepts_plain_public_urls(self):
        for ok in ("https://naxonify.com", "http://example.com/path?q=1", "https://example.com:443/"):
            self.assertIn(validate_url_syntax(ok).scheme, ("http", "https"))


class PinTargetTests(unittest.IsolatedAsyncioTestCase):
    async def test_connects_to_validated_ip_but_keeps_host_and_sni(self):
        t = await pin_target("https://naxonify.com/a?b=1", resolver_for({"naxonify.com": ["93.184.216.34"]}))
        self.assertEqual(t.request_url, "https://93.184.216.34/a?b=1")
        self.assertEqual(t.host_header, "naxonify.com")
        self.assertEqual(t.sni_hostname, "naxonify.com")

    async def test_ipv6_literal_is_bracketed(self):
        t = await pin_target("http://example.com/", resolver_for({"example.com": ["2606:4700:4700::1111"]}))
        self.assertEqual(t.request_url, "http://[2606:4700:4700::1111]/")
        self.assertIsNone(t.sni_hostname)

    async def test_hostname_resolving_to_private_ip_is_blocked(self):
        # public-looking name, internal record: the DNS-rebinding / split-horizon case
        with self.assertRaises(BlockedUrlError):
            await pin_target("https://evil.example/", resolver_for({"evil.example": ["10.0.0.7"]}))

    async def test_mixed_public_and_private_records_are_blocked(self):
        with self.assertRaises(BlockedUrlError):
            await pin_target("https://mixed.example/", resolver_for({"mixed.example": ["93.184.216.34", "127.0.0.1"]}))


class SafeFetchHtmlTests(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, url, handler, dns):
        resolver = resolver_for(dns)
        out = await safe_fetch_html(url, resolver=resolver, transport=httpx.MockTransport(handler))
        return out, resolver

    async def test_fetches_html_from_pinned_ip_with_original_host_header(self):
        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            seen["host"] = request.headers["host"]
            return httpx.Response(200, headers=HTML, content=b"<html><title>Hi</title></html>")

        html, _ = await self.fetch("https://naxonify.com/", handler, {"naxonify.com": ["93.184.216.34"]})
        self.assertIn("<title>Hi</title>", html)
        self.assertEqual(seen["url"], "https://93.184.216.34/")
        self.assertEqual(seen["host"], "naxonify.com")

    async def test_follows_a_public_redirect_and_revalidates_each_hop(self):
        def handler(request):
            if request.headers["host"] == "old.example":
                return httpx.Response(301, headers={"location": "https://www.new.example/home"})
            return httpx.Response(200, headers=HTML, content=b"<html>new</html>")

        html, resolver = await self.fetch(
            "https://old.example/", handler,
            {"old.example": ["93.184.216.34"], "www.new.example": ["93.184.216.35"]},
        )
        self.assertIn("new", html)
        self.assertEqual(resolver.calls, ["old.example", "www.new.example"])

    async def test_redirect_to_cloud_metadata_ip_is_refused(self):
        hits = []

        def handler(request):
            hits.append(str(request.url))
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

        with self.assertRaises(BlockedUrlError):
            await self.fetch("https://good.example/", handler, {"good.example": ["93.184.216.34"]})
        self.assertEqual(len(hits), 1, "the internal target must never be requested")

    async def test_redirect_to_localhost_and_internal_hostname_is_refused(self):
        for target in ("http://localhost:5000/admin", "http://127.0.0.1/", "http://db.internal/", "file:///etc/passwd"):
            def handler(request, target=target):
                return httpx.Response(307, headers={"location": target})

            with self.assertRaises(BlockedUrlError, msg=target):
                await self.fetch("https://good.example/", handler, {"good.example": ["93.184.216.34"]})

    async def test_redirect_to_hostname_that_resolves_internally_is_refused(self):
        def handler(request):
            return httpx.Response(302, headers={"location": "https://sneaky.example/"})

        with self.assertRaises(BlockedUrlError):
            await self.fetch("https://good.example/", handler,
                             {"good.example": ["93.184.216.34"], "sneaky.example": ["192.168.0.10"]})

    async def test_redirect_loop_is_bounded(self):
        def handler(request):
            return httpx.Response(302, headers={"location": "https://loop.example/again"})

        with self.assertRaises(FetchError) as ctx:
            await self.fetch("https://loop.example/", handler, {"loop.example": ["93.184.216.34"]})
        self.assertEqual(ctx.exception.code, "too_many_redirects")

    async def test_response_body_is_capped_while_streaming(self):
        async def chunks():
            for _ in range(100):
                yield b"a" * 100

        def handler(request):
            # chunked (no Content-Length), so the streaming cap is what has to stop it
            return httpx.Response(200, headers=HTML, content=chunks())

        out = await safe_fetch_html(
            "https://big.example/", resolver=resolver_for({"big.example": ["93.184.216.34"]}),
            transport=httpx.MockTransport(handler), max_bytes=1000,
        )
        self.assertEqual(len(out), 1000)

    async def test_non_html_and_http_errors_have_safe_codes_and_no_upstream_text(self):
        cases = [
            (httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF"), "not_html"),
            (httpx.Response(500, headers=HTML, content=b"SECRET stack trace at /srv/app.py"), "http_error"),
            (httpx.Response(403, headers=HTML, content=b"forbidden"), "http_error"),
        ]
        for response, code in cases:
            with self.assertRaises(FetchError) as ctx:
                await self.fetch("https://x.example/", lambda r, resp=response: resp, {"x.example": ["93.184.216.34"]})
            self.assertEqual(ctx.exception.code, code)
            self.assertNotIn("SECRET", ctx.exception.message)

    async def test_unknown_host_is_a_dns_failure_not_a_block(self):
        with self.assertRaises(FetchError) as ctx:
            await self.fetch("https://nope.example/", lambda r: httpx.Response(200), {})
        self.assertEqual(ctx.exception.code, "dns_failed")


if __name__ == "__main__":
    unittest.main()
