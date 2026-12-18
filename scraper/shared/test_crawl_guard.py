"""Run: python -m unittest scraper.shared.test_crawl_guard (from python_workers)."""
import asyncio
import os
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import httpx
import requests

from scraper.shared import crawl_guard as cg

_real_getaddrinfo = socket.getaddrinfo


def _fake_dns(host, port, *args, **kwargs):
    table = {"public.example": "93.184.216.34", "rebind.example": "10.0.0.5"}
    if host in table:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (table[host], port or 0))]
    return _real_getaddrinfo(host, port, *args, **kwargs)


class UrlRules(unittest.TestCase):
    def setUp(self):
        cg._cache.clear()
        patcher = mock.patch.object(cg.socket, "getaddrinfo", _fake_dns)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_internal_targets_are_blocked(self):
        for url in ("http://127.0.0.1:27017/", "http://localhost:5000/", "http://169.254.169.254/latest/meta-data/",
                    "http://[::1]/", "http://10.1.2.3/", "http://x.internal/", "http://rebind.example/"):
            with self.assertRaises(cg.BlockedCrawlUrl, msg=url):
                cg.assert_public_url(url)

    def test_public_and_unresolvable_hosts_pass(self):
        for url in ("https://public.example/a", "https://public.example:8443/", "http://no-such-host.invalid/", "data:,x"):
            cg.assert_public_url(url)

    def test_fetch_chain_refuses_before_any_engine(self):
        from scraper.shared import fetcher
        with mock.patch.object(fetcher, "fetch_html_playwright") as pw:
            with self.assertRaises(requests.exceptions.InvalidURL):
                fetcher.fetch_html_ex("http://127.0.0.1:1/")
            pw.assert_not_called()


class Redirects(unittest.TestCase):
    """A local server stands in for a public site (only its own port is allowed) that redirects to an internal one."""

    def setUp(self):
        self.hits = []
        hits = self.hits

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(302 if self.path == "/go" else 200)
                if self.path == "/go":
                    self.send_header("Location", f"http://localhost:{self.server.server_port}/internal")
                self.send_header("Content-Length", "0")
                self.end_headers()
            do_HEAD = do_GET

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        real = cg._host_is_public
        patcher = mock.patch.object(cg, "_host_is_public", lambda host: host == "127.0.0.1" or real(host))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.url = f"http://127.0.0.1:{self.server.server_port}/go"

    def test_requests_redirect_to_internal_is_not_followed(self):
        from scraper.shared.proxy import requests_support
        with self.assertRaises(cg.BlockedCrawlUrl):
            requests_support.get(self.url, timeout=5)
        self.assertEqual(self.hits, ["/go"])

    def test_httpx_redirect_to_internal_is_not_followed(self):
        async def run():
            async with httpx.AsyncClient(event_hooks={"request": [cg.httpx_request_hook]}) as client:
                await client.get(self.url, follow_redirects=True)
        with self.assertRaises(cg.BlockedCrawlUrl):
            asyncio.run(run())
        self.assertEqual(self.hits, ["/go"])


class Sandbox(unittest.TestCase):
    def test_on_unless_switched_off(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("CHROME_NO_SANDBOX", None)
            self.assertEqual(cg.sandbox_args(), [])
            os.environ["CHROME_NO_SANDBOX"] = "true"
            self.assertIn("--no-sandbox", cg.sandbox_args())


if __name__ == "__main__":
    unittest.main()
