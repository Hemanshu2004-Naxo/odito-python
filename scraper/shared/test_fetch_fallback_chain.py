"""
Tests for the fetch fallback chain:

    Requests -> Playwright -> Selenium -> Scrapy -> final failure

Stdlib unittest only (repo convention, see test_fetcher_integrity.py). The chain
logic is tested with mocked engines (no browser, no network). The Scrapy layer
additionally has real integration tests against a local HTTP/HTTPS server
(skipped when Scrapy is not installed).

Run from python_workers/:
    python -m unittest scraper.shared.test_fetch_fallback_chain -v
"""

import contextlib
import datetime
import io
import ipaddress
import os
import ssl
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import requests

from scraper.shared import fetcher
from scraper.shared import fetch_support
from scraper.shared import orchestrator
from scraper.shared import scrapy_fallback

URL = "https://example.test/page"

# >600 visible chars, no SPA/Shopify fingerprint => needs_js_rendering() is False.
STATIC_HTML = (
    "<!DOCTYPE html><html lang='en'><head><title>Static page</title></head><body>"
    "<h1>Static page</h1>"
    + "".join(f"<p>Paragraph {i}: plain server-rendered content that is long enough to be trusted "
              f"without a browser render. Lorem ipsum dolor sit amet.</p>" for i in range(12))
    + "</body></html>"
)

# Next.js shell: framework fingerprint + almost no visible text => needs a render.
JS_SHELL_HTML = (
    "<!DOCTYPE html><html><head><title>App</title></head><body><div id='__next'></div>"
    "<script id='__NEXT_DATA__' type='application/json'>{}</script>"
    "<script src='/_next/static/chunks/main.js'></script></body></html>"
)

RENDERED_HTML = (
    "<!DOCTYPE html><html><head><title>Rendered</title></head><body>"
    + "<p>Rendered by a real browser.</p>" * 60 + "</body></html>"
)


def fake_response(status=200, html=STATIC_HTML, url=URL, headers=None):
    res = mock.Mock()
    res.url = url
    res.status_code = status
    res.headers = headers or {"Content-Type": "text/html"}
    return res, html


def engine_result(html=RENDERED_HTML, status=200, rt=50, headers=None, final_url=URL):
    return (html, status, rt, headers or {}, final_url)


def setUpModule():
    """These tests crawl a server on this machine, which crawl_guard blocks (its own tests cover that)."""
    from unittest import mock
    from scraper.shared import crawl_guard
    patcher = mock.patch.object(crawl_guard, "_host_is_public", lambda host: True)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class ChainTestBase(unittest.TestCase):
    """Patches availability flags/switches and silences + captures the log output."""

    def setUp(self):
        fetch_support.reset_fetch_stats()
        patches = [
            mock.patch.object(fetcher, "PLAYWRIGHT_AVAILABLE", True),
            mock.patch.object(fetcher, "SELENIUM_AVAILABLE", True),
            mock.patch.object(fetcher, "SCRAPY_AVAILABLE", True),
            mock.patch.object(fetcher, "SELENIUM_FALLBACK_ENABLED", True),
            mock.patch.object(fetcher, "SCRAPY_FALLBACK_ENABLED", True),
            mock.patch.object(fetcher, "_is_js_cached", return_value=None),
            mock.patch.object(fetcher, "_cache_js_domain"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self._out = io.StringIO()
        redirect = contextlib.redirect_stdout(self._out)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    @property
    def log(self):
        return self._out.getvalue()

    def engines(self, playwright=None, selenium=None, scrapy=None):
        """Patch the three fallback engines. Each arg: a result tuple, an Exception, or None=must-not-be-called."""
        mocks = {}
        for name, spec in (("fetch_html_playwright", playwright),
                           ("fetch_html_selenium", selenium),
                           ("fetch_html_scrapy", scrapy)):
            if isinstance(spec, BaseException):
                m = mock.Mock(side_effect=spec)
            elif spec is None:
                m = mock.Mock(side_effect=AssertionError(f"{name} must not be called"))
            else:
                m = mock.Mock(return_value=spec)
            p = mock.patch.object(fetcher, name, m)
            p.start()
            self.addCleanup(p.stop)
            mocks[name] = m
        return mocks

    def requests_fails(self, exc=None):
        p = mock.patch.object(fetcher, "_download_html_streaming",
                              side_effect=exc or requests.exceptions.ConnectionError("getaddrinfo failed"))
        m = p.start()
        self.addCleanup(p.stop)
        p2 = mock.patch.object(fetcher.time, "sleep")  # skip the 0.5s retry backoff
        p2.start()
        self.addCleanup(p2.stop)
        return m

    def requests_returns(self, status=200, html=STATIC_HTML):
        p = mock.patch.object(fetcher, "_download_html_streaming", return_value=fake_response(status, html))
        m = p.start()
        self.addCleanup(p.stop)
        return m


# ---------------------------------------------------------------------------
# Tests 1-5, 7: the fallback order
# ---------------------------------------------------------------------------
class FallbackOrderTests(ChainTestBase):

    def test_1_requests_succeeds_no_other_engine_called(self):
        self.requests_returns()
        m = self.engines()  # all three would raise AssertionError if called
        result = fetcher.fetch_html_ex(URL, timeout=5)
        self.assertEqual(result.method, "requests")
        for engine in m.values():
            engine.assert_not_called()
        stats = fetch_support.get_fetch_stats()
        self.assertEqual(stats["requests_success"], 1)
        self.assertEqual(stats["total_fallbacks"], 0)
        self.assertNotIn("FETCH_FALLBACK", self.log)
        self.assertIn("FETCH_SUCCESS", self.log)

    def test_2_requests_fails_playwright_succeeds(self):
        self.requests_fails()
        m = self.engines(playwright=engine_result())
        result = fetcher.fetch_html_ex(URL, timeout=5)
        self.assertEqual(result.method, "playwright")
        m["fetch_html_playwright"].assert_called_once()
        stats = fetch_support.get_fetch_stats()
        self.assertEqual((stats["requests_failed"], stats["playwright_success"], stats["total_fallbacks"]), (1, 1, 1))
        self.assertIn("FETCH_FALLBACK url=https://example.test/page from=requests to=playwright reason=dns_error", self.log)
        self.assertEqual([a.method for a in result.attempts], ["requests", "playwright"])

    def test_3_requests_playwright_fail_selenium_succeeds(self):
        self.requests_fails()
        m = self.engines(playwright=RuntimeError("Playwright error: net::ERR_ABORTED navigation failed"),
                         selenium=engine_result())
        result = fetcher.fetch_html_ex(URL, timeout=5)
        self.assertEqual(result.method, "selenium")
        m["fetch_html_playwright"].assert_called_once()
        m["fetch_html_selenium"].assert_called_once()
        m["fetch_html_scrapy"].assert_not_called()
        stats = fetch_support.get_fetch_stats()
        self.assertEqual((stats["playwright_failed"], stats["selenium_success"], stats["total_fallbacks"]), (1, 1, 2))
        self.assertIn("from=playwright to=selenium reason=browser_navigation_error", self.log)

    def test_4_requests_playwright_selenium_fail_scrapy_succeeds(self):
        self.requests_fails()
        m = self.engines(playwright=RuntimeError("Playwright error: Timeout 30000ms exceeded"),
                         selenium=RuntimeError("session not created: Chrome failed to start"),
                         scrapy=engine_result(html=STATIC_HTML, headers={"Server": "x"}))
        result = fetcher.fetch_html_ex(URL, timeout=5)
        self.assertEqual(result.method, "scrapy")
        self.assertEqual(result.html, STATIC_HTML)
        for engine in m.values():
            engine.assert_called_once()
        stats = fetch_support.get_fetch_stats()
        self.assertEqual((stats["scrapy_success"], stats["total_fallbacks"], stats["final_failures"]), (1, 3, 0))
        self.assertIn("from=playwright to=selenium reason=timeout", self.log)
        self.assertIn("from=selenium to=scrapy reason=browser_launch_error", self.log)

    def test_5_all_four_fail_aggregated_failure(self):
        req_exc = requests.exceptions.ConnectTimeout("connect timed out")
        self.requests_fails(req_exc)
        self.engines(playwright=RuntimeError("Playwright error: Timeout 30000ms exceeded"),
                     selenium=RuntimeError("chrome not reachable"),
                     scrapy=scrapy_fallback.ScrapyFetchError("boom", "connection_error"))
        with self.assertRaises(fetch_support.FetchFailedError) as ctx:
            fetcher.fetch_html_ex(URL, timeout=5)
        err = ctx.exception
        self.assertIsInstance(err, RuntimeError)  # legacy "all fetch methods failed" type
        self.assertIs(err.primary_error, req_exc)  # root cause preserved, not just the last layer
        self.assertEqual([(a.method, a.reason) for a in err.attempts],
                         [("requests", "timeout"), ("playwright", "timeout"),
                          ("selenium", "browser_closed"), ("scrapy", "connection_error")])
        for layer in ("requests", "playwright", "selenium", "scrapy"):
            self.assertIn(layer, str(err))
        stats = fetch_support.get_fetch_stats()
        self.assertEqual((stats["final_failures"], stats["scrapy_failed"]), (1, 1))
        self.assertIn("FETCH_FAILED url=https://example.test/page attempts=requests,playwright,selenium,scrapy", self.log)

    def test_5b_orchestrator_classifies_aggregate_by_root_cause(self):
        self.requests_fails(requests.exceptions.ConnectionError("getaddrinfo failed"))
        self.engines(playwright=RuntimeError("x"), selenium=RuntimeError("y"), scrapy=RuntimeError("z"))
        failure = {}
        self.assertIsNone(orchestrator.scrape_page_data(URL, failure))
        self.assertEqual(failure["failure_type"], "DNS_ERROR")  # same vocabulary as before
        for layer in ("requests", "playwright", "selenium", "scrapy"):
            self.assertIn(layer, failure["error_message"])

    def test_7_valid_static_html_launches_no_browser(self):
        self.requests_returns()
        # Real (unpatched) Playwright path: it must never touch the browser pool.
        with mock.patch("scraper.shared.browser_pool.get_browser_pool",
                        side_effect=AssertionError("browser pool must not be used")) as pool, \
             mock.patch.object(fetcher, "webdriver", create=True) as wd:
            html, status, rt, headers, final_url = fetcher.fetch_html(URL, timeout=5)
        self.assertEqual((html, status), (STATIC_HTML, 200))
        pool.assert_not_called()
        wd.Chrome.assert_not_called()

    def test_fetch_html_keeps_five_tuple_contract(self):
        self.requests_returns()
        out = fetcher.fetch_html(URL, timeout=5)
        self.assertIsInstance(out, tuple)
        self.assertEqual(len(out), 5)

    def test_integrity_failure_recovers_through_chain_including_scrapy(self):
        corrupted = "�" * 500
        self.requests_returns(html=corrupted)
        m = self.engines(playwright=RuntimeError("Playwright error: crashed"),
                         selenium=RuntimeError("tab crashed"), scrapy=engine_result(html=STATIC_HTML))
        result = fetcher.fetch_html_ex(URL, timeout=5)
        self.assertEqual(result.method, "scrapy")
        self.assertEqual(fetch_support.get_fetch_stats()["requests_failed"], 1)

    def test_integrity_failure_all_engines_fail_keeps_invalid_html_error(self):
        self.requests_returns(html="�" * 500)
        self.engines(playwright=RuntimeError("a"), selenium=RuntimeError("b"), scrapy=RuntimeError("c"))
        with self.assertRaises(fetcher.InvalidHtmlContentError):
            fetcher.fetch_html_ex(URL, timeout=5)
        self.assertEqual(fetch_support.get_fetch_stats()["final_failures"], 1)

    def test_malformed_url_errors_do_not_escalate(self):
        self.requests_fails(requests.exceptions.InvalidURL("bad url"))
        self.engines()
        with self.assertRaises(requests.exceptions.InvalidURL):
            fetcher.fetch_html_ex(URL, timeout=5)


# ---------------------------------------------------------------------------
# Test 6: legitimate HTTP answers are NOT failures
# ---------------------------------------------------------------------------
class HttpStatusPolicyTests(ChainTestBase):

    def _fake_session_response(self, status, body=b"<html><body>answer</body></html>"):
        import urllib3
        http_resp = urllib3.HTTPResponse(body=io.BytesIO(body), headers={"Content-Type": "text/html; charset=UTF-8"},
                                         status=status, preload_content=False)
        resp = requests.Response()
        resp.status_code = status
        resp.raw = http_resp
        resp.url = URL
        resp.headers = requests.structures.CaseInsensitiveDict({"Content-Type": "text/html; charset=UTF-8"})
        resp.encoding = "utf-8"
        return resp

    def test_6_valid_error_answers_return_without_any_fallback(self):
        for status in (401, 403, 404, 410, 429):
            with self.subTest(status=status):
                fetch_support.reset_fetch_stats()
                m = self.engines()
                with mock.patch.object(fetcher, "_session") as sess:
                    sess.get.return_value = self._fake_session_response(status)
                    html, got_status, _, _, _ = fetcher.fetch_html(URL, timeout=5)
                self.assertEqual(got_status, status)
                self.assertEqual(sess.get.call_count, 1)  # no retry either
                for engine in m.values():
                    engine.assert_not_called()
                stats = fetch_support.get_fetch_stats()
                self.assertEqual(stats["total_fallbacks"], 0)
                self.assertEqual(stats["requests_success"], 1)
                self.assertEqual(stats["playwright_failed"] + stats["selenium_failed"] + stats["scrapy_failed"], 0)

    def test_6b_empty_404_body_returned_not_escalated(self):
        m = self.engines()
        with mock.patch.object(fetcher, "_session") as sess:
            sess.get.return_value = self._fake_session_response(404, body=b"")
            html, status, *_ = fetcher.fetch_html(URL, timeout=5)
        self.assertEqual((html, status), ("", 404))
        for engine in m.values():
            engine.assert_not_called()

    def test_6d_error_page_without_content_type_header_does_not_crash(self):
        # Real-engine finding: a bare 404 (no Content-Type) used to hit res.apparent_encoding after
        # the stream was consumed -> RuntimeError("content ... already consumed").
        import urllib3
        body = b"<html><body>gone</body></html>"
        http_resp = urllib3.HTTPResponse(body=io.BytesIO(body), headers={}, status=404, preload_content=False)
        resp = requests.Response()
        resp.status_code, resp.raw, resp.url = 404, http_resp, URL
        resp.headers = requests.structures.CaseInsensitiveDict({})
        resp.encoding = None
        m = self.engines()
        with mock.patch.object(fetcher, "_session") as sess:
            sess.get.return_value = resp
            html, status, *_ = fetcher.fetch_html(URL, timeout=5)
        self.assertEqual((html, status), (body.decode(), 404))
        for engine in m.values():
            engine.assert_not_called()

    def test_6c_downstream_still_reports_non_200(self):
        self.engines()
        with mock.patch.object(fetcher, "_session") as sess:
            sess.get.return_value = self._fake_session_response(404)
            failure = {}
            self.assertIsNone(orchestrator.scrape_page_data(URL, failure))
        self.assertEqual(failure["failure_type"], "NON_200_STATUS")
        self.assertEqual(failure["http_status_code"], 404)

    def test_5xx_and_408_are_failed_fetches_and_do_escalate(self):
        for status in (500, 503, 408):
            with self.subTest(status=status):
                fetch_support.reset_fetch_stats()
                m = self.engines(playwright=engine_result())
                with mock.patch.object(fetcher, "_session") as sess, mock.patch.object(fetcher.time, "sleep"):
                    sess.get.side_effect = lambda *a, **k: self._fake_session_response(status)
                    result = fetcher.fetch_html_ex(URL, timeout=5)
                self.assertEqual(result.method, "playwright")
                m["fetch_html_playwright"].assert_called_once()
                self.assertEqual(fetch_support.get_fetch_stats()["requests_failed"], 1)

    def test_legacy_switch_restores_escalation_on_any_http_error(self):
        with mock.patch.object(fetch_support, "HTTP_ERROR_STATUS_FALLBACK", True):
            self.assertTrue(fetch_support.status_requires_fallback(404))
        self.assertFalse(fetch_support.status_requires_fallback(404))
        self.assertTrue(fetch_support.status_requires_fallback(502))


# ---------------------------------------------------------------------------
# Test 8: JS detection is preserved
# ---------------------------------------------------------------------------
class JsDetectionTests(ChainTestBase):

    def test_8_js_shell_goes_to_playwright_and_keeps_http_headers(self):
        self.requests_returns(html=JS_SHELL_HTML)
        m = self.engines(playwright=engine_result())
        html, status, rt, headers, final_url = fetcher.fetch_html(URL, timeout=5)
        self.assertEqual(html, RENDERED_HTML)
        m["fetch_html_playwright"].assert_called_once()
        m["fetch_html_selenium"].assert_not_called()
        self.assertEqual(headers, {"Content-Type": "text/html"})  # HTTP headers kept (legacy behavior)
        stats = fetch_support.get_fetch_stats()
        self.assertEqual(stats["requests_js_escalations"], 1)
        self.assertEqual(stats["requests_failed"], 0)  # a deliberate escalation is not a failure
        self.assertIn("reason=js_rendering_required", self.log)

    def test_8b_js_page_playwright_fails_selenium_renders(self):
        self.requests_returns(html=JS_SHELL_HTML)
        m = self.engines(playwright=RuntimeError("Playwright error: Target page has been closed"),
                         selenium=engine_result())
        result = fetcher.fetch_html_ex(URL, timeout=5)
        self.assertEqual(result.method, "selenium")
        m["fetch_html_scrapy"].assert_not_called()

    def test_8c_js_page_no_renderer_works_returns_static_html_never_scrapy(self):
        self.requests_returns(html=JS_SHELL_HTML)
        m = self.engines(playwright=RuntimeError("p"), selenium=RuntimeError("s"))
        result = fetcher.fetch_html_ex(URL, timeout=5)
        self.assertEqual(result.method, "requests")
        self.assertEqual(result.html, JS_SHELL_HTML)
        m["fetch_html_scrapy"].assert_not_called()  # Scrapy cannot render JS; static HTML already in hand
        self.assertEqual(fetch_support.get_fetch_stats()["requests_success"], 1)

    def test_8d_light_static_page_does_not_escalate_when_content_is_enough(self):
        self.requests_returns(html=STATIC_HTML)
        self.engines()
        self.assertEqual(fetcher.fetch_html_ex(URL, timeout=5).method, "requests")

    def test_known_js_url_renders_first_then_falls_back_to_requests(self):
        with mock.patch.object(fetcher, "_is_js_cached", return_value=True):
            self.requests_returns()
            m = self.engines(playwright=RuntimeError("Playwright error: launch failed"), selenium=None)
            result = fetcher.fetch_html_ex(URL, timeout=5)
        self.assertEqual(result.method, "requests")
        m["fetch_html_playwright"].assert_called_once()
        m["fetch_html_selenium"].assert_not_called()

    def test_playwright_failed_eagerly_is_not_retried_in_final_chain(self):
        with mock.patch.object(fetcher, "_is_js_cached", return_value=True):
            self.requests_fails()
            m = self.engines(playwright=RuntimeError("Playwright error: boom"), selenium=engine_result())
            result = fetcher.fetch_html_ex(URL, timeout=5)
        self.assertEqual(result.method, "selenium")
        m["fetch_html_playwright"].assert_called_once()  # not re-run after Requests failed

    def test_static_first_link_discovery_skips_browser_when_enough_anchors(self):
        html = ("<!DOCTYPE html><html><head><title>t</title></head><body>"
                + "".join(f"<a href='/p{i}'>l{i}</a>" for i in range(8)) + "</body></html>")
        self.requests_returns(html=html)
        self.engines()
        self.assertEqual(fetcher.fetch_html_ex(URL, timeout=5, prefer_static_for_links=True).method, "requests")


# ---------------------------------------------------------------------------
# Switches, budget, logging, stats
# ---------------------------------------------------------------------------
class ControlTests(ChainTestBase):

    def test_selenium_and_scrapy_can_be_disabled(self):
        self.requests_fails()
        m = self.engines(playwright=RuntimeError("p"), selenium=None, scrapy=None)
        with mock.patch.object(fetcher, "SELENIUM_FALLBACK_ENABLED", False), \
             mock.patch.object(fetcher, "SCRAPY_FALLBACK_ENABLED", False):
            with self.assertRaises(fetch_support.FetchFailedError) as ctx:
                fetcher.fetch_html_ex(URL, timeout=5)
        skipped = {a.method: a.reason for a in ctx.exception.attempts if a.skipped}
        self.assertEqual(skipped, {"selenium": "disabled", "scrapy": "disabled"})

    def test_missing_engines_are_skipped_not_fatal(self):
        self.requests_fails()
        self.engines(playwright=None, selenium=None, scrapy=engine_result(html=STATIC_HTML))
        with mock.patch.object(fetcher, "PLAYWRIGHT_AVAILABLE", False), \
             mock.patch.object(fetcher, "SELENIUM_AVAILABLE", False):
            self.assertEqual(fetcher.fetch_html_ex(URL, timeout=5).method, "scrapy")

    def test_budget_exhaustion_skips_remaining_engines(self):
        self.requests_fails()
        m = self.engines(playwright=RuntimeError("p"), selenium=None, scrapy=None)
        with mock.patch.object(fetcher, "FETCH_CHAIN_BUDGET_SECONDS", 0.0):
            with self.assertRaises(fetch_support.FetchFailedError) as ctx:
                fetcher.fetch_html_ex(URL, timeout=5)
        self.assertTrue(all(a.reason == "budget_exhausted" for a in ctx.exception.attempts if a.skipped))
        m["fetch_html_playwright"].assert_not_called()

    def test_stage_timeouts_are_clipped_to_remaining_budget(self):
        self.requests_fails()
        m = self.engines(playwright=engine_result())
        with mock.patch.object(fetcher, "FETCH_CHAIN_BUDGET_SECONDS", 20.0):
            fetcher.fetch_html_ex(URL, timeout=30)  # would normally give Playwright 90s
        self.assertLessEqual(m["fetch_html_playwright"].call_args.args[1], 20)

    def test_logs_never_contain_credentials_or_query_strings(self):
        secret_url = "https://user:hunter2@example.test/page?token=SECRET123&session=abc#frag"
        self.requests_fails()
        self.engines(playwright=engine_result(final_url=secret_url))
        fetcher.fetch_html_ex(secret_url, timeout=5)
        for needle in ("hunter2", "SECRET123", "session=abc", "user:"):
            self.assertNotIn(needle, self.log)
        self.assertIn("https://example.test/page?...", self.log)

    def test_aggregated_error_text_has_no_credentials(self):
        secret_url = "https://user:hunter2@example.test/page?token=SECRET123"
        self.requests_fails()
        self.engines(playwright=RuntimeError("p"), selenium=RuntimeError("s"), scrapy=RuntimeError("c"))
        with self.assertRaises(fetch_support.FetchFailedError) as ctx:
            fetcher.fetch_html_ex(secret_url, timeout=5)
        self.assertNotIn("hunter2", str(ctx.exception).split("requests[")[0])
        self.assertNotIn("SECRET123", str(ctx.exception).split("requests[")[0])

    def test_failure_reason_classification(self):
        c = fetch_support.classify_failure_reason
        self.assertEqual(c(requests.exceptions.ReadTimeout("x")), "timeout")
        self.assertEqual(c(requests.exceptions.SSLError("x")), "ssl_error")
        self.assertEqual(c(requests.exceptions.ConnectionError("Name or service not known")), "dns_error")
        self.assertEqual(c(requests.exceptions.ConnectionError("Connection reset by peer")), "connection_reset")
        self.assertEqual(c(RuntimeError("Playwright error: Page crashed")), "page_crash")
        self.assertEqual(c(RuntimeError("Playwright error: Executable doesn't exist at /x")), "browser_launch_error")
        self.assertEqual(c(scrapy_fallback.ScrapyFetchError("x", "ssl_error")), "ssl_error")

    def test_stats_snapshot_has_all_required_keys(self):
        keys = set(fetch_support.get_fetch_stats())
        for k in ("requests_success", "requests_failed", "playwright_success", "playwright_failed",
                  "selenium_success", "selenium_failed", "scrapy_success", "scrapy_failed",
                  "total_fallbacks", "final_failures"):
            self.assertIn(k, keys)


# ---------------------------------------------------------------------------
# Test 10: Selenium cleanup
# ---------------------------------------------------------------------------
class FakeDriver:
    def __init__(self, get_exc=None, quit_exc=None, source="<html><body>ok</body></html>"):
        self.get_exc, self.quit_exc, self.source = get_exc, quit_exc, source
        self.quit_calls = 0
        self.service = mock.Mock()
        self.current_url = URL
        self.page_source = source

    def set_page_load_timeout(self, t): pass
    error_page = None  # set to e.g. "ERR_CONNECTION_REFUSED" to simulate Chrome's internal error page

    def execute_script(self, script):
        if "readyState" in script:
            return "complete"
        if "main-frame-error" in script:
            return self.error_page is not None
        if "innerText" in script:
            return f"This site can't be reached\n{self.error_page}"
        return None

    def get(self, url):
        if self.get_exc:
            raise self.get_exc

    def quit(self):
        self.quit_calls += 1
        if self.quit_exc:
            raise self.quit_exc


@unittest.skipUnless(fetcher.SELENIUM_AVAILABLE, "selenium not installed")
class SeleniumSafetyTests(unittest.TestCase):

    def setUp(self):
        self.assertIsNotNone(fetcher.SELENIUM_SEMAPHORE)

    def _slots_free(self):
        """Both semaphore slots can be taken => nothing leaked."""
        got = [fetcher.SELENIUM_SEMAPHORE.acquire(blocking=False) for _ in range(2)]
        for g in got:
            if g:
                fetcher.SELENIUM_SEMAPHORE.release()
        return all(got)

    def test_10_driver_quit_and_slot_released_when_navigation_fails(self):
        from selenium.common.exceptions import WebDriverException
        driver = FakeDriver(get_exc=WebDriverException("unknown error: net::ERR_CONNECTION_REFUSED"))
        with mock.patch.object(fetcher.webdriver, "Chrome", return_value=driver):
            with self.assertRaises(RuntimeError):
                fetcher.fetch_html_selenium(URL, timeout=5)
        self.assertEqual(driver.quit_calls, 1)
        self.assertTrue(self._slots_free())

    def test_10_driver_quit_on_unexpected_non_webdriver_exception(self):
        driver = FakeDriver(get_exc=MemoryError("boom"))
        with mock.patch.object(fetcher.webdriver, "Chrome", return_value=driver):
            with self.assertRaises(MemoryError):
                fetcher.fetch_html_selenium(URL, timeout=5)
        self.assertEqual(driver.quit_calls, 1)
        self.assertTrue(self._slots_free())

    def test_10_failed_quit_falls_back_to_stopping_driver_service(self):
        driver = FakeDriver(quit_exc=OSError("already dead"))
        with mock.patch.object(fetcher.webdriver, "Chrome", return_value=driver):
            fetcher.fetch_html_selenium(URL, timeout=5)  # still succeeds
        driver.service.stop.assert_called_once()
        self.assertTrue(self._slots_free())

    def test_10_constructor_failure_releases_slot(self):
        from selenium.common.exceptions import SessionNotCreatedException
        with mock.patch.object(fetcher.webdriver, "Chrome", side_effect=SessionNotCreatedException("no chrome")):
            with self.assertRaises(RuntimeError):
                fetcher.fetch_html_selenium(URL, timeout=5)
        self.assertTrue(self._slots_free())

    def test_chrome_error_page_is_a_failure_not_a_success(self):
        # Real-browser finding: driver.get() returns normally for e.g. connection refused and
        # page_source is Chrome's own error page. It must never be returned as the site's HTML.
        driver = FakeDriver(source="<html><body class='neterror'>This site can't be reached</body></html>")
        driver.error_page = "ERR_CONNECTION_REFUSED"
        with mock.patch.object(fetcher.webdriver, "Chrome", return_value=driver):
            with self.assertRaises(RuntimeError) as ctx:
                fetcher.fetch_html_selenium(URL, timeout=5)
        self.assertIn("ERR_CONNECTION_REFUSED", str(ctx.exception))
        self.assertEqual(fetch_support.classify_failure_reason(ctx.exception), "connection_error")
        self.assertEqual(driver.quit_calls, 1)
        self.assertTrue(self._slots_free())

    def test_10_success_path_quits_driver(self):
        driver = FakeDriver()
        with mock.patch.object(fetcher.webdriver, "Chrome", return_value=driver):
            html, status, *_ = fetcher.fetch_html_selenium(URL, timeout=5)
        self.assertEqual(status, 200)
        self.assertEqual(driver.quit_calls, 1)

    def test_busy_semaphore_gives_up_within_acquire_timeout(self):
        held = [fetcher.SELENIUM_SEMAPHORE.acquire() for _ in range(2)]
        try:
            t0 = time.time()
            with mock.patch.object(fetcher.webdriver, "Chrome") as chrome:
                with self.assertRaises(RuntimeError) as ctx:
                    fetcher.fetch_html_selenium(URL, timeout=5, acquire_timeout=0.2)
            self.assertLess(time.time() - t0, 2)
            self.assertEqual(ctx.exception.fetch_reason, "engine_busy")
            chrome.assert_not_called()
        finally:
            for _ in held:
                fetcher.SELENIUM_SEMAPHORE.release()
        self.assertTrue(self._slots_free())  # the failed acquire must not have released an extra slot


# ---------------------------------------------------------------------------
# Test 9: concurrency limits hold under fan-out
# ---------------------------------------------------------------------------
class ConcurrencyTests(unittest.TestCase):

    THREADS = 12

    def setUp(self):
        fetch_support.reset_fetch_stats()
        self._real_sleep = time.sleep
        for p in (mock.patch.object(fetcher, "PLAYWRIGHT_AVAILABLE", True),
                  mock.patch.object(fetcher, "SELENIUM_AVAILABLE", True),
                  mock.patch.object(fetcher, "SCRAPY_AVAILABLE", True),
                  mock.patch.object(fetcher, "_is_js_cached", return_value=None),
                  mock.patch.object(fetcher, "_cache_js_domain"),
                  mock.patch.object(fetcher, "_download_html_streaming",
                                    side_effect=requests.exceptions.ConnectionError("refused")),
                  mock.patch.object(fetcher.time, "sleep", side_effect=lambda s: None)):
            p.start()
            self.addCleanup(p.stop)
        self._out = io.StringIO()
        redirect = contextlib.redirect_stdout(self._out)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    class Gauge:
        def __init__(self):
            self.lock, self.now, self.peak = threading.Lock(), 0, 0

        @contextlib.contextmanager
        def hold(self, seconds=0.05, sleep=time.sleep):
            with self.lock:
                self.now += 1
                self.peak = max(self.peak, self.now)
            try:
                sleep(seconds)
                yield
            finally:
                with self.lock:
                    self.now -= 1

    def _fan_out(self):
        errors = []

        def work(i):
            try:
                fetcher.fetch_html_ex(f"https://example.test/p{i}", timeout=5)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(self.THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        return errors

    def test_9_playwright_never_exceeds_its_semaphore(self):
        gauge = self.Gauge()

        class Pool:
            @contextlib.contextmanager
            def page(self, **kw):
                page = mock.Mock()
                page.goto.return_value = mock.Mock(status=200)
                page.content.return_value = RENDERED_HTML
                page.url = URL
                with gauge.hold(sleep=self_real_sleep):
                    yield page

        self_real_sleep = self._real_sleep
        with mock.patch("scraper.shared.browser_pool.get_browser_pool", return_value=Pool()):
            errors = self._fan_out()
        self.assertEqual(errors, [])
        self.assertLessEqual(gauge.peak, 3)  # PLAYWRIGHT_SEMAPHORE(3)
        self.assertGreaterEqual(gauge.peak, 2)  # and the test really did run in parallel
        self.assertEqual(fetch_support.get_fetch_stats()["playwright_success"], self.THREADS)

    @unittest.skipUnless(fetcher.SELENIUM_AVAILABLE, "selenium not installed")
    def test_9_selenium_never_exceeds_two_sessions_and_all_drivers_quit(self):
        gauge, drivers = self.Gauge(), []
        real_sleep = self._real_sleep

        class Driver(FakeDriver):
            def get(self, url):
                with gauge.hold(sleep=real_sleep):
                    pass

        def make_driver(options=None):
            d = Driver()
            drivers.append(d)
            return d

        with mock.patch.object(fetcher, "fetch_html_playwright", side_effect=RuntimeError("p")), \
             mock.patch.object(fetcher.webdriver, "Chrome", side_effect=make_driver):
            errors = self._fan_out()
        self.assertEqual(errors, [])
        self.assertLessEqual(gauge.peak, 2)
        self.assertEqual(len(drivers), self.THREADS)
        self.assertTrue(all(d.quit_calls == 1 for d in drivers))

    def test_9_scrapy_never_exceeds_its_concurrency_cap(self):
        gauge = self.Gauge()
        real_sleep = self._real_sleep

        def fake_fetch(url, timeout, user_agent, proxy_url=None):
            with gauge.hold(sleep=real_sleep):
                return {"ok": True, "status": 200, "html": STATIC_HTML, "headers": {}, "final_url": url, "elapsed_ms": 5}

        with mock.patch.object(fetcher, "fetch_html_playwright", side_effect=RuntimeError("p")), \
             mock.patch.object(fetcher, "fetch_html_selenium", side_effect=RuntimeError("s")), \
             mock.patch.object(scrapy_fallback._service, "fetch", side_effect=fake_fetch):
            errors = self._fan_out()
        self.assertEqual(errors, [])
        self.assertLessEqual(gauge.peak, scrapy_fallback.SCRAPY_MAX_CONCURRENCY)
        self.assertEqual(fetch_support.get_fetch_stats()["scrapy_success"], self.THREADS)


# ---------------------------------------------------------------------------
# Real Scrapy layer (local server, real worker subprocess)
# ---------------------------------------------------------------------------
class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):  # clients aborting (e.g. TLS verify failure) are expected
        pass


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/404":
            self.send_response(404)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><body>missing</body></html>")
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.end_headers()
        elif self.path == "/slow":
            time.sleep(6)
            self.send_response(200)
            self.end_headers()
        else:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("<!DOCTYPE html><html><head><title>Scrapy ok é</title></head><body>hello</body></html>".encode())


def _self_signed_cert(directory):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"),
                                                        x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = os.path.join(directory, "c.pem"), os.path.join(directory, "k.pem")
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                  serialization.NoEncryption()))
    return cert_path, key_path


@unittest.skipUnless(scrapy_fallback.SCRAPY_AVAILABLE, "scrapy not installed")
class RealScrapyFallbackTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.http = _QuietServer(("127.0.0.1", 0), _Handler)
        cls.tmp = tempfile.TemporaryDirectory()
        cert, key = _self_signed_cert(cls.tmp.name)
        cls.https = _QuietServer(("127.0.0.1", 0), _Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        cls.https.socket = ctx.wrap_socket(cls.https.socket, server_side=True)
        for srv in (cls.http, cls.https):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.http.server_address[1]}"
        cls.tls_base = f"https://127.0.0.1:{cls.https.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        scrapy_fallback.shutdown_scrapy_fallback()
        for srv in (cls.http, cls.https):
            srv.shutdown()
            srv.server_close()
        cls.tmp.cleanup()

    def test_fetches_html_and_reuses_one_worker_process(self):
        html, status, ms, headers, final_url = scrapy_fallback.fetch_html_scrapy(self.base + "/ok", timeout=10)
        self.assertEqual(status, 200)
        self.assertIn("Scrapy ok é", html)  # utf-8 survives the process boundary
        pid1 = scrapy_fallback._service._worker.proc.pid
        scrapy_fallback.fetch_html_scrapy(self.base + "/ok", timeout=10)
        scrapy_fallback.fetch_html_scrapy(self.base + "/ok", timeout=10)
        self.assertEqual(scrapy_fallback._service._worker.proc.pid, pid1)  # NOT a process per URL

    def test_404_is_returned_as_an_answer_and_redirects_resolve(self):
        _, status, *_ = scrapy_fallback.fetch_html_scrapy(self.base + "/404", timeout=10)
        self.assertEqual(status, 404)
        _, status, _, _, final_url = scrapy_fallback.fetch_html_scrapy(self.base + "/redirect", timeout=10)
        self.assertEqual((status, final_url), (200, self.base + "/ok"))

    def test_connection_refused_and_timeout_surface_as_scrapy_errors(self):
        with self.assertRaises(scrapy_fallback.ScrapyFetchError) as ctx:
            scrapy_fallback.fetch_html_scrapy("http://127.0.0.1:1/", timeout=5)
        self.assertEqual(ctx.exception.fetch_reason, "connection_error")
        with self.assertRaises(scrapy_fallback.ScrapyFetchError) as ctx:
            scrapy_fallback.fetch_html_scrapy(self.base + "/slow", timeout=2)
        self.assertEqual(ctx.exception.fetch_reason, "timeout")

    def test_non_http_schemes_are_rejected(self):
        for bad in ("file:///etc/passwd", "ftp://example.test/x", "data:text/html,hi", "s3://bucket/key"):
            with self.subTest(url=bad):
                with self.assertRaises(scrapy_fallback.ScrapyFetchError):
                    scrapy_fallback.fetch_html_scrapy(bad, timeout=5)

    def test_tls_certificates_are_verified(self):
        # Scrapy's own default is to NOT verify; the worker must override that.
        with self.assertRaises(scrapy_fallback.ScrapyFetchError) as ctx:
            scrapy_fallback.fetch_html_scrapy(self.tls_base + "/ok", timeout=5)
        self.assertEqual(ctx.exception.fetch_reason, "ssl_error")

    def test_worker_is_restarted_after_it_dies(self):
        scrapy_fallback.fetch_html_scrapy(self.base + "/ok", timeout=10)
        old = scrapy_fallback._service._worker
        old.stop()
        html, status, *_ = scrapy_fallback.fetch_html_scrapy(self.base + "/ok", timeout=10)
        self.assertEqual(status, 200)
        self.assertIsNot(scrapy_fallback._service._worker, old)

    def test_shutdown_leaves_no_worker_process(self):
        scrapy_fallback.fetch_html_scrapy(self.base + "/ok", timeout=10)
        proc = scrapy_fallback._service._worker.proc
        scrapy_fallback.shutdown_scrapy_fallback()
        self.assertIsNotNone(proc.poll())

    def test_end_to_end_through_fetch_html_when_other_engines_are_down(self):
        fetch_support.reset_fetch_stats()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), \
             mock.patch.object(fetcher, "_download_html_streaming",
                               side_effect=requests.exceptions.ConnectionError("simulated")), \
             mock.patch.object(fetcher.time, "sleep"), \
             mock.patch.object(fetcher, "fetch_html_playwright", side_effect=RuntimeError("Playwright error: down")), \
             mock.patch.object(fetcher, "fetch_html_selenium", side_effect=RuntimeError("chrome not reachable")), \
             mock.patch.object(fetcher, "_cache_js_domain"), mock.patch.object(fetcher, "_is_js_cached", return_value=None):
            result = fetcher.fetch_html_ex(self.base + "/ok", timeout=5)
        self.assertEqual(result.method, "scrapy")
        self.assertIn("hello", result.html)
        self.assertEqual(fetch_support.get_fetch_stats()["scrapy_success"], 1)


if __name__ == "__main__":
    unittest.main()
