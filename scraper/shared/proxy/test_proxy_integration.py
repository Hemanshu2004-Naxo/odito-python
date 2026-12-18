"""
End-to-end proxy tests with the REAL engines against local servers only.

``target.odito.test`` does not resolve anywhere. It is reachable solely THROUGH a FakeProxy
(see fake_proxy.py), which maps it to a local test server. So a fetch only succeeds if its
traffic really went through the project's assigned proxy, and each FakeProxy's log shows exactly
which proxy carried it. No external network is touched.

Run from python_workers/:
    python -m unittest scraper.shared.proxy.test_proxy_integration -v
"""

import contextlib
import datetime
import io
import ipaddress
import os
import socket
import ssl
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import requests

try:
    import mongomock
except ImportError:  # pragma: no cover
    mongomock = None

from scraper.shared import fetch_support, fetcher, scrapy_fallback
from scraper.shared.proxy import (Outcome, ProxyEndpoint, ProxyManager, ProxyState, project_scope,
                                  set_proxy_manager, submit_in_scope)
from scraper.shared.proxy import config as pconfig
from scraper.shared.proxy import requests_support as proxy_http
from scraper.shared.proxy.fake_proxy import FakeProxy
from scraper.shared.proxy.httpx_support import httpx_client_kwargs
from scraper.shared.proxy.relay import get_relay_url, open_tunnel, shutdown_relays
from scraper.shared.proxy.store import MongoProxyStore
from scraper.shared.proxy.test_proxy_manager import FakeClock, _LockedDb

HOST = "target.odito.test"

PAGE = ("<!DOCTYPE html><html lang='en'><head><title>Proxied page</title></head><body><h1>Proxied page</h1>"
        + "".join(f"<p>Paragraph {i} of plain server-rendered content, long enough to be trusted without a "
                  f"browser render at all. Lorem ipsum dolor sit amet consectetur.</p>" for i in range(14))
        + "</body></html>")


def setUpModule():
    """These tests crawl a server on this machine, which crawl_guard blocks (its own tests cover that)."""
    from unittest import mock
    from scraper.shared import crawl_guard
    patcher = mock.patch.object(crawl_guard, "_host_is_public", lambda host: True)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class _Target(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, status, body, ctype="text/html; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_HEAD(self):
        self.send_response(404 if self.path.startswith("/404") else 200)
        self.end_headers()

    def do_GET(self):
        if self.path == "/404":
            self._send(404, "<html><body>not here</body></html>")
        elif self.path == "/robots.txt":
            self._send(200, f"User-agent: *\nSitemap: http://{HOST}/sitemap.xml\n", "text/plain")
        else:
            self._send(200, PAGE)


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@unittest.skipIf(mongomock is None, "mongomock not installed")
class ProxyIntegrationBase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.target = _QuietServer(("127.0.0.1", 0), _Target)
        threading.Thread(target=cls.target.serve_forever, daemon=True).start()
        cls.tport = cls.target.server_address[1]
        cls.hmap = {HOST: ("127.0.0.1", None)}
        cls.url = f"http://{HOST}:{cls.tport}/ok"
        cls.base = f"http://{HOST}:{cls.tport}"

    @classmethod
    def tearDownClass(cls):
        cls.target.shutdown()
        cls.target.server_close()
        shutdown_relays()
        scrapy_fallback.shutdown_scrapy_fallback()

    def setUp(self):
        self.pa = FakeProxy("ua", "pa", self.hmap).start()
        self.pb = FakeProxy("ub", "pb", self.hmap).start()
        self.addCleanup(self.pa.stop)
        self.addCleanup(self.pb.stop)
        self.db = _LockedDb(mongomock.MongoClient().integration)
        self.clock = FakeClock()
        self._out = io.StringIO()
        r = contextlib.redirect_stdout(self._out)
        r.__enter__()
        self.addCleanup(r.__exit__, None, None, None)
        fetch_support.reset_fetch_stats()
        self.addCleanup(set_proxy_manager, None)
        self._clear_render_cache()                    # the fetcher remembers "this URL needs JS" per process
        self.addCleanup(self._clear_render_cache)

    @staticmethod
    def _clear_render_cache():
        with fetcher._render_decision_cache_lock:
            fetcher._render_decision_cache.clear()

    # -- helpers -----------------------------------------------------------
    def endpoint(self, proxy_id, fake: FakeProxy, password=None, port=None, cap=5):
        return ProxyEndpoint(proxy_id, "http", "127.0.0.1", port or fake.port, fake.username,
                             password or fake.password, cap)

    def install(self, *endpoints, **settings_kw):
        kw = dict(enabled=True, pool=tuple(endpoints), max_projects=5, cache_ttl_seconds=0.0,
                  failure_threshold=3, block_threshold=3, block_min_hosts=1, quarantine_seconds=600,
                  project_rotation_cooldown_seconds=0)
        kw.update(settings_kw)
        manager = ProxyManager(pconfig.ProxySettings(**kw), store=MongoProxyStore(self.db), clock=self.clock)
        set_proxy_manager(manager)
        return manager

    def doc(self, proxy_id):
        return self.db["proxy_pool"].find_one({"_id": proxy_id})

    @property
    def log(self):
        return self._out.getvalue()

    def requests_fails(self):
        p = mock.patch.object(fetcher, "_download_html_streaming",
                              side_effect=requests.exceptions.ConnectionError("simulated requests failure"))
        p.start()
        self.addCleanup(p.stop)
        p2 = mock.patch.object(fetcher.time, "sleep")
        p2.start()
        self.addCleanup(p2.stop)

    def engine_fails(self, name, message="boom"):
        p = mock.patch.object(fetcher, name, side_effect=RuntimeError(message))
        m = p.start()
        self.addCleanup(p.stop)
        return m


# ---------------------------------------------------------------------------
# Requests, and the harness itself
# ---------------------------------------------------------------------------
class RequestsProxyTests(ProxyIntegrationBase):

    def test_harness_target_is_unreachable_without_a_proxy(self):
        set_proxy_manager(ProxyManager(pconfig.ProxySettings(enabled=False)))
        with self.assertRaises(Exception):
            fetcher.fetch_html_ex(self.url, timeout=3, project_id="proj-1")  # DNS failure: proves the harness is meaningful

    def test_disabled_proxy_means_direct_connection(self):
        set_proxy_manager(ProxyManager(pconfig.ProxySettings(enabled=False)))
        with mock.patch.object(fetcher, "_session") as sess:
            sess.get.side_effect = requests.exceptions.ConnectionError("x")
            self.engines_off()
            with self.assertRaises(Exception):
                fetcher.fetch_html_ex(self.url, timeout=3, project_id="proj-1")
        self.assertIsNone(sess.get.call_args.kwargs["proxies"])  # nothing proxy-related was injected

    def engines_off(self):
        for name in ("fetch_html_playwright", "fetch_html_selenium", "fetch_html_scrapy"):
            p = mock.patch.object(fetcher, name, side_effect=RuntimeError("off"))
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(fetcher.time, "sleep")
        p.start()
        self.addCleanup(p.stop)

    def test_requests_goes_through_the_assigned_proxy_only(self):
        m = self.install(self.endpoint("px-a", self.pa), self.endpoint("px-b", self.pb))
        result = fetcher.fetch_html_ex(self.url, timeout=5, project_id="proj-1")
        self.assertEqual((result.method, result.status_code), ("requests", 200))
        self.assertIn("Proxied page", result.html)
        self.assertGreaterEqual(self.pa.count(HOST), 1)
        self.assertEqual(self.pb.count(HOST), 0)
        self.assertIn("proxy=px-a", self.log)

    def test_same_project_keeps_its_ip_and_other_project_can_share_it(self):
        self.install(self.endpoint("px-a", self.pa), self.endpoint("px-b", self.pb))
        for _ in range(3):
            fetcher.fetch_html_ex(self.url, timeout=5, project_id="proj-1")
        fetcher.fetch_html_ex(self.url, timeout=5, project_id="proj-2")
        self.assertEqual(self.pb.count(HOST), 0)           # both projects fit on proxy A (cap 5)
        self.assertEqual(self.pa.count(HOST), 4)

    def test_ambient_project_scope_is_used(self):
        self.install(self.endpoint("px-a", self.pa))
        with project_scope("proj-scope"):
            fetcher.fetch_html_ex(self.url, timeout=5)
        self.assertGreaterEqual(self.pa.count(HOST), 1)
        self.assertEqual(self.db["proxy_assignments"].find_one({"_id": "proj-scope"})["proxy_id"], "px-a")

    def test_no_project_means_direct_and_target_unreachable(self):
        m = self.install(self.endpoint("px-a", self.pa))
        self.engines_off()
        with self.assertRaises(Exception):
            fetcher.fetch_html_ex(self.url, timeout=3)  # no project: never borrows another project's proxy
        self.assertEqual(self.pa.count(HOST), 0)
        self.assertGreaterEqual(m.stats["unscoped_requests"], 1)

    def test_target_404_through_proxy_leaves_proxy_healthy(self):
        m = self.install(self.endpoint("px-a", self.pa))
        for _ in range(6):
            r = fetcher.fetch_html_ex(f"{self.base}/404", timeout=5, project_id="proj-1")
            self.assertEqual(r.status_code, 404)
            self.assertEqual(r.method, "requests")  # answered by the target; nothing escalated
        d = self.doc("px-a")
        self.assertEqual((d["state"], d["failure_count"], d["block_count"], d["consecutive_failures"]),
                         (ProxyState.HEALTHY, 0, 0, 0))

    def test_8_repeated_429_from_the_ip_quarantines_it_and_project_moves(self):
        m = self.install(self.endpoint("px-a", self.pa), self.endpoint("px-b", self.pb), block_threshold=3)
        self.pa.mode = "block429"
        for _ in range(3):
            r = fetcher.fetch_html_ex(self.url, timeout=5, project_id="proj-1")
            self.assertEqual(r.status_code, 429)
        self.assertEqual(self.doc("px-a")["state"], ProxyState.QUARANTINED)
        r = fetcher.fetch_html_ex(self.url, timeout=5, project_id="proj-1")   # same project, new IP
        self.assertEqual(r.status_code, 200)
        self.assertGreaterEqual(self.pb.count(HOST), 1)
        self.assertEqual(self.db["proxy_assignments"].find_one({"_id": "proj-1"})["proxy_id"], "px-b")

    def test_dead_proxy_is_quarantined_and_project_recovers_on_another(self):
        dead = self.endpoint("px-a", self.pa, port=_free_port())   # nothing listens there
        m = self.install(dead, self.endpoint("px-b", self.pb), failure_threshold=2)
        self.engines_off()
        with self.assertRaises(fetch_support.FetchFailedError):
            fetcher.fetch_html_ex(self.url, timeout=3, project_id="proj-1")   # 2 Requests attempts = 2 faults
        self.assertEqual(self.doc("px-a")["state"], ProxyState.QUARANTINED)
        r = fetcher.fetch_html_ex(self.url, timeout=5, project_id="proj-1")
        self.assertEqual((r.method, r.status_code), ("requests", 200))
        self.assertGreaterEqual(self.pb.count(HOST), 1)

    def test_proxy_failure_does_not_mark_the_url_as_needing_javascript(self):
        # fetcher remembers "this URL needs a browser" after a Requests failure; a dead PROXY must not
        # trigger that, or the URL would go Playwright-first forever, even after the proxy is replaced.
        dead = self.endpoint("px-a", self.pa, port=_free_port())
        self.install(dead, self.endpoint("px-b", self.pb), failure_threshold=2)
        self.engines_off()
        with self.assertRaises(fetch_support.FetchFailedError):
            fetcher.fetch_html_ex(self.url, timeout=3, project_id="proj-1")
        self.assertIsNone(fetcher._is_js_cached(self.url))
        # ...whereas a failure that is NOT the proxy's (site unreachable even directly) still does
        set_proxy_manager(ProxyManager(pconfig.ProxySettings(enabled=False)))
        self.engines_off()
        with self.assertRaises(fetch_support.FetchFailedError):
            fetcher.fetch_html_ex(self.url, timeout=3, project_id="proj-1")
        self.assertTrue(fetcher._is_js_cached(self.url))

    def test_wrong_proxy_credentials_are_a_proxy_fault_not_a_site_answer(self):
        m = self.install(self.endpoint("px-a", self.pa, password="WRONG"), self.endpoint("px-b", self.pb),
                         failure_threshold=2)
        self.engines_off()
        with self.assertRaises(fetch_support.FetchFailedError):
            fetcher.fetch_html_ex(self.url, timeout=3, project_id="proj-1")   # 407 is NOT returned as the page's 4xx
        self.assertEqual(self.doc("px-a")["state"], ProxyState.QUARANTINED)
        self.assertNotIn("WRONG", self.log)

    def test_credentials_never_appear_in_logs_or_errors(self):
        self.install(self.endpoint("px-a", self.pa, password="hunter2-secret"))
        self.engines_off()
        with self.assertRaises(Exception) as ctx:
            fetcher.fetch_html_ex(self.url, timeout=3, project_id="proj-1")
        for text in (self.log, str(ctx.exception), repr(ctx.exception)):
            self.assertNotIn("hunter2-secret", text)
            self.assertNotIn("ua:", text)


# ---------------------------------------------------------------------------
# Tests 11-14: the fallback chain keeps ONE identity
# ---------------------------------------------------------------------------
class FallbackChainSameProxyTests(ProxyIntegrationBase):

    def test_every_engine_in_the_chain_receives_the_same_proxy(self):
        """Spy on all four engines: Requests -> Playwright -> Selenium -> Scrapy."""
        self.install(self.endpoint("px-a", self.pa), self.endpoint("px-b", self.pb))
        seen = {}

        def requests_spy(url, headers, timeout, max_bytes, proxy=None):
            seen.setdefault("requests", set()).add(proxy.id if proxy else None)
            raise requests.exceptions.ConnectionError("simulated")

        def spy(name):
            def f(*a, **k):
                seen.setdefault(name, set()).add(k["proxy"].id if k.get("proxy") else None)
                raise RuntimeError(f"{name} simulated failure")
            return f
        with mock.patch.object(fetcher, "_download_html_streaming", side_effect=requests_spy), \
             mock.patch.object(fetcher.time, "sleep"), \
             mock.patch.object(fetcher, "fetch_html_playwright", side_effect=spy("playwright")), \
             mock.patch.object(fetcher, "fetch_html_selenium", side_effect=spy("selenium")), \
             mock.patch.object(fetcher, "fetch_html_scrapy", side_effect=spy("scrapy")):
            with self.assertRaises(fetch_support.FetchFailedError):
                fetcher.fetch_html_ex(self.url, timeout=3, project_id="proj-1")
        self.assertEqual(seen, {"requests": {"px-a"}, "playwright": {"px-a"}, "selenium": {"px-a"}, "scrapy": {"px-a"}})

    def test_11_requests_fails_then_real_playwright_uses_the_same_proxy(self):
        self.install(self.endpoint("px-a", self.pa), self.endpoint("px-b", self.pb))
        self.requests_fails()
        result = fetcher.fetch_html_ex(self.url, timeout=8, project_id="proj-1")
        self.assertEqual(result.method, "playwright")
        self.assertIn("Proxied page", result.html)
        self.assertGreaterEqual(self.pa.count(HOST), 1)
        self.assertEqual(self.pb.count(HOST), 0)
        self.assertTrue(any(e["authed"] for e in self.pa.log))  # Playwright authenticated with the project's credentials

    @unittest.skipUnless(fetcher.SELENIUM_AVAILABLE, "selenium not installed")
    def test_12_playwright_fails_then_real_selenium_uses_the_same_proxy_via_relay(self):
        self.install(self.endpoint("px-a", self.pa), self.endpoint("px-b", self.pb))
        self.requests_fails()
        self.engine_fails("fetch_html_playwright", "Playwright error: simulated")
        result = fetcher.fetch_html_ex(self.url, timeout=8, project_id="proj-1")
        self.assertEqual(result.method, "selenium")
        self.assertIn("Proxied page", result.html)
        self.assertGreaterEqual(self.pa.count(HOST), 1)       # credentials were added by the relay, not by Chrome
        self.assertEqual(self.pb.count(HOST), 0)

    def test_13_selenium_fails_then_real_scrapy_uses_the_same_proxy(self):
        self.install(self.endpoint("px-a", self.pa), self.endpoint("px-b", self.pb))
        self.requests_fails()
        self.engine_fails("fetch_html_playwright", "Playwright error: simulated")
        self.engine_fails("fetch_html_selenium", "chrome not reachable")
        result = fetcher.fetch_html_ex(self.url, timeout=8, project_id="proj-1")
        self.assertEqual(result.method, "scrapy")
        self.assertIn("Proxied page", result.html)
        self.assertGreaterEqual(self.pa.count(HOST), 1)
        self.assertEqual(self.pb.count(HOST), 0)

    def test_14_scrapy_follows_the_project_when_its_proxy_changes(self):
        m = self.install(self.endpoint("px-a", self.pa), self.endpoint("px-b", self.pb))
        self.requests_fails()
        self.engine_fails("fetch_html_playwright", "p")
        self.engine_fails("fetch_html_selenium", "s")
        fetcher.fetch_html_ex(self.url, timeout=8, project_id="proj-1")
        self.assertGreaterEqual(self.pa.count(HOST), 1)
        before_b = self.pb.count(HOST)
        m.quarantine_proxy("px-a")                         # health decision, not a per-request coin flip
        result = fetcher.fetch_html_ex(self.url, timeout=8, project_id="proj-1")
        self.assertEqual(result.method, "scrapy")
        self.assertGreater(self.pb.count(HOST), before_b)  # now carried by B
        self.assertEqual(self.db["proxy_assignments"].find_one({"_id": "proj-1"})["proxy_id"], "px-b")

    def test_proxy_fault_midchain_moves_later_engines_to_the_replacement(self):
        """Requests burns proxy A (quarantine); Playwright must not keep using the dead IP."""
        dead = self.endpoint("px-a", self.pa, port=_free_port())
        self.install(dead, self.endpoint("px-b", self.pb), failure_threshold=2)
        with mock.patch.object(fetcher.time, "sleep"):
            result = fetcher.fetch_html_ex(self.url, timeout=8, project_id="proj-1")
        self.assertEqual(result.method, "playwright")       # Requests failed twice on the dead proxy...
        self.assertGreaterEqual(self.pb.count(HOST), 1)     # ...and Playwright used the replacement
        self.assertEqual(self.pa.count(HOST), 0)


# ---------------------------------------------------------------------------
# Browser lifecycle, Selenium relay, tunnel
# ---------------------------------------------------------------------------
class BrowserAndRelayTests(ProxyIntegrationBase):

    def test_one_shared_browser_serves_projects_with_different_proxies(self):
        from scraper.shared.browser_pool import get_browser_pool
        ea, eb = self.endpoint("px-a", self.pa), self.endpoint("px-b", self.pb)
        pool = get_browser_pool()
        seen_browsers = []
        for ep_ in (ea, eb, ea):
            with pool.page(timeout_ms=8000, block_resources=False, proxy=ep_) as page:
                seen_browsers.append(id(pool._local.tb))
                page.goto(self.url, wait_until="domcontentloaded")
                self.assertIn("Proxied page", page.content())
        self.assertEqual(len(set(seen_browsers)), 1)        # no proxy-specific browsers: contexts carry the proxy
        self.assertEqual((self.pa.count(HOST) >= 2, self.pb.count(HOST) >= 1), (True, True))

    def test_playwright_407_is_reported_as_a_proxy_auth_failure(self):
        bad = self.endpoint("px-a", self.pa, password="WRONG")
        with self.assertRaises(RuntimeError) as ctx:
            fetcher.fetch_html_playwright(self.url, 8, proxy=bad)
        self.assertEqual(ctx.exception.fetch_reason, "proxy_auth_failed")
        self.assertEqual(fetch_support.classify_failure_reason(ctx.exception), "proxy_auth_failed")

    def test_relay_adds_credentials_and_hides_them_from_the_browser_command_line(self):
        ep_ = self.endpoint("px-a", self.pa)
        url = get_relay_url(ep_)
        self.assertTrue(url.startswith("http://127.0.0.1:"))
        self.assertNotIn("pa", url.replace("127.0.0.1", ""))   # no credentials in what is handed to Chrome
        r = requests.get(self.url, proxies={"http": url}, timeout=8)    # a client that knows nothing about the proxy login
        self.assertEqual(r.status_code, 200)
        self.assertTrue(all(e["authed"] for e in self.pa.log))
        self.assertEqual(get_relay_url(ep_), url)                       # one relay per proxy, reused

    def test_relay_reports_proxy_faults_it_sees(self):
        faults = []
        bad = self.endpoint("px-a", self.pa, password="WRONG")
        from scraper.shared.proxy.relay import LocalProxyRelay
        relay = LocalProxyRelay(bad, on_fault=lambda: faults.append(1))
        self.addCleanup(relay.close)
        requests.get(self.url, proxies={"http": relay.url}, timeout=8)
        self.assertEqual(len(faults), 1)                                # 407 from upstream
        dead = LocalProxyRelay(self.endpoint("px-d", self.pa, port=_free_port()), on_fault=lambda: faults.append(2))
        self.addCleanup(dead.close)
        self.assertEqual(requests.get(self.url, proxies={"http": dead.url}, timeout=8).status_code, 502)
        self.assertEqual(faults, [1, 2])                                # upstream unreachable

    def test_connect_tunnel_helper(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def echo():
            c, _ = srv.accept()
            c.sendall(b"hello-from-target")
            c.close()
        threading.Thread(target=echo, daemon=True).start()
        self.addCleanup(srv.close)
        with open_tunnel(self.endpoint("px-a", self.pa), HOST, port, timeout=5) as sock:
            # FakeProxy maps HOST to 127.0.0.1 keeping the requested port
            self.assertEqual(sock.recv(64), b"hello-from-target")
        with self.assertRaises(ConnectionError) as ctx:
            open_tunnel(self.endpoint("px-a", self.pa, password="WRONG"), HOST, port, timeout=5)
        self.assertEqual(ctx.exception.fetch_reason, "proxy_auth_failed")
        with self.assertRaises(ConnectionError) as ctx:
            open_tunnel(self.endpoint("px-a", self.pa, port=_free_port()), HOST, port, timeout=5)
        self.assertEqual(ctx.exception.fetch_reason, "proxy_error")


# ---------------------------------------------------------------------------
# Call sites: link discovery helpers, broken links, URL qualification, SSL, threads
# ---------------------------------------------------------------------------
class CallSiteTests(ProxyIntegrationBase):

    def test_robots_and_sitemap_helpers_use_the_project_proxy(self):
        from scraper.shared.links import extract_sitemaps_from_robots
        self.install(self.endpoint("px-a", self.pa))
        with project_scope("proj-1"):
            sitemaps = extract_sitemaps_from_robots(self.base)
        self.assertEqual(sitemaps, [f"http://{HOST}/sitemap.xml"])
        self.assertGreaterEqual(self.pa.count(HOST), 1)

    def test_recursive_sitemap_discovery_threads_keep_the_project_proxy(self):
        from scraper.shared.recursive_sitemap import RecursiveSitemapDiscovery
        self.install(self.endpoint("px-a", self.pa))
        discovery = RecursiveSitemapDiscovery(self.base, max_concurrency=4)
        with project_scope("proj-1"):
            discovery.discover_initial_sitemaps()     # probes many candidate paths from a ThreadPoolExecutor
        self.assertGreaterEqual(self.pa.count(HOST), 4)
        self.assertEqual(self.db["proxy_pool"].find_one({"_id": "px-a"})["state"], ProxyState.HEALTHY)  # 404s are fine

    def test_pool_thread_without_scope_is_direct_and_visible(self):
        from concurrent.futures import ThreadPoolExecutor
        m = self.install(self.endpoint("px-a", self.pa))
        with ThreadPoolExecutor(2) as ex, project_scope("proj-1"):
            scoped = ex.submit(lambda: proxy_http.get(self.url, timeout=5)).result  # NOT carried (plain submit)
            with self.assertRaises(requests.exceptions.ConnectionError):
                scoped()
            ok = submit_in_scope(ex, lambda: proxy_http.get(self.url, timeout=5)).result()
        self.assertEqual(ok.status_code, 200)
        self.assertGreaterEqual(m.stats["unscoped_requests"], 1)

    def test_broken_link_checker_threads_use_the_project_proxy_and_ignore_third_party_blocks(self):
        import sys
        try:
            with mock.patch.dict(sys.modules, {"db": mock.MagicMock()}):   # never open a real MongoDB connection
                from scraper.workers.seo.page_scraping.page_scraping import check_link_status_batch
        except BaseException as exc:  # needs the rest of the worker environment to import
            self.skipTest(f"page_scraping not importable here: {type(exc).__name__}: {exc}")
        m = self.install(self.endpoint("px-a", self.pa), block_threshold=2)
        links = [f"{self.base}/ok", f"{self.base}/404", f"{self.base}/ok?x=1", f"{self.base}/404?y=2"]
        with project_scope("proj-1"):
            result = check_link_status_batch(links, self.base, timeout=5)
        self.assertEqual(result["broken_links_count"], 2)
        self.assertGreaterEqual(self.pa.count(HOST), 4)
        self.pa.mode = "block429"       # third-party hosts answering 429 must not quarantine the audit's proxy
        with project_scope("proj-1"):
            check_link_status_batch(links * 3, self.base, timeout=5)
        self.assertEqual(self.doc("px-a")["state"], ProxyState.HEALTHY)

    def test_url_qualification_httpx_client_uses_the_project_proxy(self):
        import asyncio
        import httpx
        self.install(self.endpoint("px-a", self.pa), self.endpoint("px-b", self.pb))

        async def run():
            async with httpx.AsyncClient(timeout=8, **httpx_client_kwargs("proj-1")) as client:
                head = await client.head(self.url)
                get = await client.get(f"{self.base}/404")
                return head.status_code, get.status_code
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(1) as ex, project_scope("proj-1"):   # own thread: this one holds Playwright's loop
            codes = submit_in_scope(ex, lambda: asyncio.run(run())).result()
        self.assertEqual(codes, (200, 404))
        self.assertGreaterEqual(self.pa.count(HOST), 2)
        self.assertEqual(self.pb.count(HOST), 0)
        self.assertEqual(self.doc("px-a")["failure_count"], 0)

    def test_httpx_is_a_plain_direct_client_when_disabled(self):
        set_proxy_manager(ProxyManager(pconfig.ProxySettings(enabled=False)))
        self.assertEqual(httpx_client_kwargs("proj-1"), {})

    def test_ssl_check_tunnels_through_the_proxy(self):
        from scraper.workers.seo.technical_domain import ssl_checker
        with tempfile.TemporaryDirectory() as d:
            cert, key = _self_signed(d)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cert, key)
            tls = socket.socket()
            tls.bind(("127.0.0.1", 0))
            tls.listen(4)
            port = tls.getsockname()[1]

            def serve():
                while True:
                    try:
                        c, _ = tls.accept()
                        with ctx.wrap_socket(c, server_side=True):
                            pass
                    except (OSError, ssl.SSLError):
                        if tls.fileno() == -1:
                            return
            threading.Thread(target=serve, daemon=True).start()
            self.addCleanup(tls.close)
            self.install(self.endpoint("px-a", self.pa))
            with project_scope("proj-1"):
                result = ssl_checker.check_ssl_certificate(HOST, port)
        connects = [e for e in self.pa.log if e["method"] == "CONNECT" and e["host"] == HOST]
        self.assertTrue(connects and all(e["authed"] for e in connects))
        # the handshake with the TARGET's own (self-signed) certificate happened end-to-end through the tunnel
        self.assertFalse(result["ssl_valid"])
        self.assertNotEqual(result["ssl_status"], ssl_checker.STATUS_UNKNOWN)


class JobEntryPointScopeTests(unittest.TestCase):
    def test_process_claimed_job_runs_the_job_inside_its_project_scope(self):
        import asyncio
        import sys
        from scraper.shared.proxy import current_project_id
        try:
            with mock.patch.dict(sys.modules, {"db": mock.MagicMock()}), contextlib.redirect_stdout(io.StringIO()):
                import main as worker_main    # (main prints emoji; capture so a cp1252 console cannot break the import)
        except BaseException as exc:  # needs the worker env (FastAPI, .env) to import
            self.skipTest(f"main not importable here: {type(exc).__name__}")
        seen = []

        async def fake_inner(job):
            seen.append(current_project_id())
        from concurrent.futures import ThreadPoolExecutor

        def run(job):  # own thread/loop: the main thread may hold sync-Playwright's event loop from earlier tests
            with ThreadPoolExecutor(1) as ex:
                ex.submit(lambda: asyncio.run(worker_main.process_claimed_job(job))).result()
        with mock.patch.object(worker_main, "_process_claimed_job", fake_inner):
            run({"_id": "j1", "jobType": "PAGE_SCRAPING", "project_id": "proj-42"})
            run({"_id": "j2", "jobType": "PAGE_SCRAPING", "projectId": "proj-43"})
        self.assertEqual(seen, ["proj-42", "proj-43"])
        self.assertIsNone(current_project_id())          # reset afterwards: nothing leaks into the next job


def _self_signed(directory):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), False).sign(key, hashes.SHA256()))
    c, k = os.path.join(directory, "c.pem"), os.path.join(directory, "k.pem")
    open(c, "wb").write(cert.public_bytes(serialization.Encoding.PEM))
    open(k, "wb").write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                          serialization.NoEncryption()))
    return c, k


if __name__ == "__main__":
    unittest.main()
