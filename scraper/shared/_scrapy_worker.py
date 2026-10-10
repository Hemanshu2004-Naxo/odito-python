"""Long-lived Scrapy worker process (child of ``scrapy_fallback``).

Not imported by Odito. It is started once with ``python _scrapy_worker.py`` and
serves many fetches, so the cost of importing Scrapy / starting a Twisted
reactor is paid once, not per URL. Running it as a separate process keeps the
Twisted reactor out of the main app (uvicorn/asyncio + worker threads).

Protocol - one JSON object per line.
  stdin  <- {"id": 1, "url": "...", "timeout": 20, "user_agent": "...", "max_bytes": 5242880}
  stdout -> {"type": "ready"}
         -> {"type": "result", "id": 1, "ok": true, "status": 200, "html": "...",
             "headers": {...}, "final_url": "...", "elapsed_ms": 123}
         -> {"type": "result", "id": 1, "ok": false, "reason": "timeout", "error": "..."}
Exits when stdin closes (parent gone), so it cannot be orphaned.

Security: the only inputs are url/timeout/user_agent/max_bytes. Every Scrapy
setting is fixed here - nothing in a request can change settings or load code.
Only http/https are served (file://, ftp://, s3://, data: handlers are
disabled), TLS certificates ARE verified (Scrapy's own default is not to), no
cookies, no retries (the caller owns retry policy), robots.txt is not obeyed
(same as the other engines in the chain).
"""

import io
import json
import os
import sys
import threading
import time

# stdout is the protocol channel; anything else that prints goes to stderr.
_proto = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n", write_through=True)
sys.stdout = sys.stderr

_ALLOWED_SCHEMES = ("http://", "https://")
_MAX_TIMEOUT = 120
_WATCHDOG_GRACE = 5

_BASE_SETTINGS = {
    "LOG_ENABLED": bool(os.environ.get("ODITO_SCRAPY_WORKER_DEBUG")),  # logs go to stderr
    "TELNETCONSOLE_ENABLED": False,
    "ROBOTSTXT_OBEY": False,
    "COOKIES_ENABLED": False,
    "RETRY_ENABLED": False,
    "HTTPERROR_ALLOW_ALL": True,          # 404/403/... are answers, not errors
    "REDIRECT_MAX_TIMES": 10,
    "DOWNLOAD_VERIFY_CERTIFICATES": True,  # Scrapy defaults to False
    "DOWNLOAD_WARNSIZE": 0,
    "CONCURRENT_REQUESTS": 4,
    "DOWNLOAD_HANDLERS": {"file": None, "ftp": None, "s3": None, "data": None},
    "EXTENSIONS": {
        "scrapy.extensions.telnet.TelnetConsole": None,
        "scrapy.extensions.corestats.CoreStats": None,
        "scrapy.extensions.memusage.MemoryUsage": None,
        "scrapy.extensions.logstats.LogStats": None,
        "scrapy.extensions.throttle.AutoThrottle": None,
    },
}


def _send(obj):
    _proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
    _proto.flush()


def _reason_for_failure(failure):
    """Map a Twisted/Scrapy failure to the chain's reason slugs."""
    name = type(failure.value).__name__
    text = f"{name} {failure.value}".lower()
    if "timeout" in text or name in ("TimeoutError", "TCPTimedOutError", "ResponseNeverReceived"):
        return "timeout"
    if "dnslookup" in text or "name or service not known" in text or "getaddrinfo" in text:
        return "dns_error"
    if "ssl" in text or "certificate" in text or "tls" in text:
        return "ssl_error"
    if "refused" in text or "connectionlost" in text or "connectionreset" in text or "connectiondone" in text:
        return "connection_error"
    if "notsupported" in text or "unsupported url scheme" in text:
        return "unsupported_scheme"
    return "scrapy_error"


def main():
    from scrapy.utils.reactor import install_reactor
    install_reactor("twisted.internet.asyncioreactor.AsyncioSelectorReactor")
    from twisted.internet import reactor

    import scrapy
    from scrapy import Request
    from scrapy.crawler import CrawlerRunner
    from scrapy.http import TextResponse
    from scrapy.settings import Settings

    class FetchSpider(scrapy.Spider):
        name = "odito_fetch_fallback"

        def __init__(self, url, sink, proxy=None, **kwargs):
            super().__init__(**kwargs)
            self._url = url
            self._sink = sink
            self._proxy = proxy

        async def start(self):
            meta = {"proxy": self._proxy} if self._proxy else {}
            yield Request(self._url, callback=self.on_response, errback=self.on_error, dont_filter=True, meta=meta)

        def on_response(self, response):
            if self._proxy and response.status == 407:
                self._sink.update(ok=False, reason="proxy_auth_failed", error="proxy rejected the credentials (407)")
                return
            if not isinstance(response, TextResponse):
                self._sink.update(ok=False, reason="non_text_response",
                                  error=f"content is not text (status {response.status})")
                return
            try:
                headers = {str(k): str(v) for k, v in response.headers.to_unicode_dict().items()}
            except Exception:
                headers = {}
            self._sink.update(ok=True, status=response.status, html=response.text,
                              headers=headers, final_url=response.url)

        def on_error(self, failure):
            reason = _reason_for_failure(failure)
            if self._proxy and reason == "connection_error":
                reason = "proxy_error"  # Scrapy only connects to the proxy, so a refusal/loss is the proxy's
            self._sink.update(ok=False, reason=reason,
                              error=f"{type(failure.value).__name__}: {str(failure.value)[:200]}")

    def handle(req):
        rid = req.get("id")
        started = time.time()
        sink = {}
        done = {"v": False}
        try:
            url = req["url"]
            if not isinstance(url, str) or not url.lower().startswith(_ALLOWED_SCHEMES):
                raise ValueError("only http/https URLs are allowed")
            timeout = max(1, min(int(req.get("timeout") or 20), _MAX_TIMEOUT))
            settings = Settings(_BASE_SETTINGS)
            settings.set("DOWNLOAD_TIMEOUT", timeout)
            settings.set("DOWNLOAD_MAXSIZE", int(req.get("max_bytes") or 5 * 1024 * 1024))
            ua = req.get("user_agent")
            if isinstance(ua, str) and ua:
                settings.set("USER_AGENT", ua[:512])
            runner = CrawlerRunner(settings)
            crawler = runner.create_crawler(FetchSpider)
            proxy = req.get("proxy")
            if proxy is not None and (not isinstance(proxy, str) or not proxy.lower().startswith(_ALLOWED_SCHEMES)):
                raise ValueError("invalid proxy")
            d = runner.crawl(crawler, url=url, sink=sink, proxy=proxy)
        except Exception as exc:
            _send({"type": "result", "id": rid, "ok": False, "reason": "scrapy_error",
                   "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
            return

        def finish(_=None):
            if done["v"]:
                return
            done["v"] = True
            if watchdog.active():
                watchdog.cancel()
            out = {"type": "result", "id": rid, "elapsed_ms": int((time.time() - started) * 1000)}
            if sink.get("ok"):
                out.update(sink)
            else:
                out.update(ok=False, reason=sink.get("reason", "scrapy_error"),
                           error=sink.get("error", "crawl finished without a response"))
            try:
                _send(out)
            except Exception as exc:  # never leave the parent waiting on a result
                import traceback
                traceback.print_exc()
                _send({"type": "result", "id": rid, "ok": False, "reason": "scrapy_error",
                       "error": f"result encoding failed: {type(exc).__name__}"})

        def on_timeout():
            if not sink:
                sink.update(ok=False, reason="timeout", error="worker watchdog expired")
            try:
                crawler.stop()
            except Exception:
                pass
            finish()

        watchdog = reactor.callLater(timeout + _WATCHDOG_GRACE, on_timeout)
        d.addBoth(finish)

    def stdin_loop():
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except ValueError:
                continue
            reactor.callFromThread(handle, req)
        reactor.callFromThread(reactor.stop)  # parent closed stdin

    threading.Thread(target=stdin_loop, name="stdin-reader", daemon=True).start()
    reactor.callWhenRunning(_send, {"type": "ready"})
    reactor.run()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    os._exit(0)
