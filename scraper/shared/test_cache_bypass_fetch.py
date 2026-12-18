"""Verification scrapes fetch past page/CDN caches (fetcher.fetch_html(cache_bypass=True)).

The local server below behaves like a page cache / CDN: it caches by the FULL request URL and ignores
request headers (as most CDNs do), so only the unique query parameter gets past it.
"""
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from scraper.shared import fetcher
from scraper.shared.fetcher import CACHE_BYPASS_PARAM, cache_bypass_url, strip_cache_bypass

PAGE = "<!doctype html><html><head><title>{t}</title></head><body><main><h1>{t}</h1>" + "<p>text</p>" * 80 + "</main></body></html>"


def setUpModule():
    """These tests crawl a server on this machine, which crawl_guard blocks (its own tests cover that)."""
    from unittest import mock
    from scraper.shared import crawl_guard
    patcher = mock.patch.object(crawl_guard, "_host_is_public", lambda host: True)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class _CachingSite(BaseHTTPRequestHandler):
    cache: dict = {}
    origin_version = "fresh"
    seen: list = []

    def do_GET(self):  # noqa: N802
        type(self).seen.append((self.path, dict(self.headers)))
        body = self.cache.get(self.path)
        if body is None:  # cache miss -> origin
            body = PAGE.format(t=type(self).origin_version)
            self.cache[self.path] = body
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class CacheBypassUrlTest(unittest.TestCase):
    def test_adds_a_unique_parameter_and_strips_it_again(self):
        a = cache_bypass_url("https://ex.test/post/")
        b = cache_bypass_url("https://ex.test/post/")
        self.assertIn(f"?{CACHE_BYPASS_PARAM}=", a)
        self.assertNotEqual(a, b)
        self.assertEqual(strip_cache_bypass(a), "https://ex.test/post/")

    def test_keeps_other_query_parameters_and_replaces_an_old_bypass_value(self):
        u = cache_bypass_url(f"https://ex.test/p/?lang=en&{CACHE_BYPASS_PARAM}=old", token="new")
        self.assertEqual(u, f"https://ex.test/p/?lang=en&{CACHE_BYPASS_PARAM}=new")
        self.assertEqual(strip_cache_bypass(u), "https://ex.test/p/?lang=en")
        self.assertEqual(strip_cache_bypass("https://ex.test/p/?lang=en"), "https://ex.test/p/?lang=en")

    def test_fetch_html_passes_the_parameter_and_headers_only_when_asked(self):
        calls = []

        def fake_ex(url, timeout, prefer, project_id, extra_headers=None):
            calls.append((url, extra_headers))
            return fetcher.FetchResult("<html></html>", 200, 5, {}, url, "requests")

        with mock.patch.object(fetcher, "fetch_html_ex", side_effect=fake_ex):
            *_, final = fetcher.fetch_html("https://ex.test/a/", 30, cache_bypass=True)
            fetcher.fetch_html("https://ex.test/a/", 30)
        self.assertIn(CACHE_BYPASS_PARAM, calls[0][0])
        self.assertEqual(calls[0][1], {"Cache-Control": "no-cache", "Pragma": "no-cache"})
        self.assertEqual(final, "https://ex.test/a/", "the parameter never comes back in final_url")
        self.assertEqual(calls[1], ("https://ex.test/a/", None), "a normal scrape is unchanged")


class StaleCachedCopyTest(unittest.TestCase):
    """A page cache holds an older copy of the page; the origin has the new one."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _CachingSite)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}/post/"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _CachingSite.cache.clear()
        _CachingSite.seen.clear()
        _CachingSite.origin_version = "old copy"
        fetcher.fetch_html(self.url, 10)          # a visitor primes the cache with the old page
        _CachingSite.origin_version = "new copy"  # Odito changes the page; the cache is not purged
        self.mark = len(_CachingSite.seen)

    def test_a_normal_scrape_gets_the_stale_cached_copy(self):
        html, status, *_ = fetcher.fetch_html(self.url, 10)
        self.assertEqual(status, 200)
        self.assertIn("<h1>old copy</h1>", html)

    def test_a_verification_scrape_gets_the_page_as_it_is_now(self):
        html, status, _rt, _h, final_url = fetcher.fetch_html(self.url, 10, cache_bypass=True)
        self.assertEqual(status, 200)
        self.assertIn("<h1>new copy</h1>", html)
        self.assertEqual(final_url, self.url)
        page_requests = [(p, h) for p, h in _CachingSite.seen[self.mark:] if p.startswith("/post/")]
        self.assertTrue(page_requests)
        self.assertTrue(all(f"{CACHE_BYPASS_PARAM}=" in p for p, _ in page_requests), page_requests)
        self.assertTrue(any(h.get("Cache-Control") == "no-cache" and h.get("Pragma") == "no-cache" for _, h in page_requests))

    def test_scrape_page_data_stores_the_original_url(self):
        from scraper.shared.orchestrator import scrape_page_data
        data = scrape_page_data(self.url, {}, cache_bypass=True)
        self.assertIsNotNone(data)
        self.assertEqual(data["final_url"], self.url)
        self.assertNotIn(CACHE_BYPASS_PARAM, data.get("url", "") or "")
        self.assertIn("new copy", data.get("raw_html", ""))


if __name__ == "__main__":
    unittest.main()
