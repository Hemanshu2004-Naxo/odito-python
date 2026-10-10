"""Scrapy as the LAST-RESORT layer of the fetch chain.

    Requests -> Playwright -> Selenium -> Scrapy -> final failure

Scrapy is deliberately *not* a crawler here - Odito's own pipeline still owns
jobs, URLs, concurrency, MongoDB and scoring. This module only answers one
question: "can Scrapy's HTTP stack fetch this single URL when the other
engines could not?"

Design (see ``_scrapy_worker.py``):
* ONE long-lived Scrapy worker subprocess, started lazily on first use and
  reused for every later fetch. A failed URL never starts a new process.
* The Twisted reactor lives in that subprocess, so it cannot interfere with
  uvicorn/asyncio or the worker threads in this process.
* Concurrency is bounded by ``SCRAPY_SEMAPHORE``
  (``SCRAPY_FALLBACK_CONCURRENCY``, default 2).
* Recycled after ``SCRAPY_WORKER_MAX_REQUESTS`` fetches (memory hygiene),
  restarted automatically if it dies or wedges, terminated at interpreter exit,
  and it exits by itself if this process disappears (stdin EOF).

Public API (mirrors ``fetch_html_playwright`` / ``fetch_html_selenium``):

    fetch_html_scrapy(url, timeout=20, user_agent=None, acquire_timeout=None)
        -> (html, status_code, response_time_ms, headers, final_url)

Raises ``ScrapyFetchError`` (a RuntimeError with ``fetch_reason``) on failure.
"""

from __future__ import annotations

import atexit
import importlib.util
import itertools
import json
import os
import re
import subprocess
import sys
import threading
import time
from typing import Optional

MAX_HTML_BYTES = 5 * 1024 * 1024  # same ceiling as fetcher.MAX_HTML_SIZE_MB

SCRAPY_MAX_CONCURRENCY = max(1, int(os.environ.get("SCRAPY_FALLBACK_CONCURRENCY", "2")))
SCRAPY_WORKER_MAX_REQUESTS = max(1, int(os.environ.get("SCRAPY_WORKER_MAX_REQUESTS", "200")))
_START_TIMEOUT_S = 30.0
_RESULT_GRACE_S = 10.0  # parent waits timeout + grace; worker's own watchdog fires at timeout + 5

# True when Scrapy is importable in this interpreter. find_spec() does NOT import it.
SCRAPY_AVAILABLE = importlib.util.find_spec("scrapy") is not None

SCRAPY_SEMAPHORE = threading.BoundedSemaphore(SCRAPY_MAX_CONCURRENCY)

_WORKER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_scrapy_worker.py")
# Never hand the child credentials it has no use for.
_SENSITIVE_ENV = re.compile(r"(SECRET|TOKEN|PASSW|API_?KEY|PRIVATE|CREDENTIAL|MONGO|DATABASE_URL|_DSN$)", re.I)


class ScrapyFetchError(RuntimeError):
    """Scrapy could not fetch the URL. ``fetch_reason`` is a short slug."""

    def __init__(self, message: str, fetch_reason: str = "scrapy_error"):
        super().__init__(message)
        self.fetch_reason = fetch_reason


class _Pending:
    __slots__ = ("event", "response")

    def __init__(self):
        self.event = threading.Event()
        self.response: Optional[dict] = None


class _Worker:
    """One running Scrapy worker subprocess and its reader thread."""

    def __init__(self):
        env = {k: v for k, v in os.environ.items() if not _SENSITIVE_ENV.search(k)}
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        self.proc = subprocess.Popen(
            [sys.executable, "-u", _WORKER_SCRIPT],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", bufsize=1, env=env, **kwargs,
        )
        self.ready = threading.Event()
        self.dead = False
        self.served = 0
        self.pending: dict[int, _Pending] = {}
        self.lock = threading.Lock()        # guards pending / served / dead
        self.write_lock = threading.Lock()  # serializes stdin writes
        self._reader = threading.Thread(target=self._read_loop, name="scrapy-worker-reader", daemon=True)
        self._reader.start()

    def _read_loop(self):
        try:
            for line in self.proc.stdout:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("type") == "ready":
                    self.ready.set()
                elif msg.get("type") == "result":
                    with self.lock:
                        pending = self.pending.get(msg.get("id"))
                    if pending is not None:
                        pending.response = msg
                        pending.event.set()
        except Exception:
            pass
        finally:
            # Worker exited: unblock every waiter so none hangs until its timeout.
            with self.lock:
                self.dead = True
                waiting = list(self.pending.values())
            for p in waiting:
                if p.response is None:
                    p.response = {"ok": False, "reason": "worker_exited", "error": "Scrapy worker exited"}
                p.event.set()
            self.ready.set()

    def send(self, payload: dict) -> None:
        with self.write_lock:
            self.proc.stdin.write(json.dumps(payload) + "\n")
            self.proc.stdin.flush()

    def stop(self) -> None:
        """Terminate the worker and everything it spawned. Idempotent."""
        with self.lock:
            self.dead = True
        try:
            self.proc.stdin.close()  # graceful: worker exits on EOF
        except Exception:
            pass
        try:
            self.proc.wait(timeout=2)
        except Exception:
            if sys.platform == "win32":
                # venv python.exe is a launcher stub; kill the whole tree.
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            try:
                self.proc.kill()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=5)
            except Exception:
                pass
        for stream in (self.proc.stdin, self.proc.stdout):
            try:
                stream.close()
            except Exception:
                pass


class _ScrapyService:
    def __init__(self):
        self._lock = threading.Lock()
        self._worker: Optional[_Worker] = None
        self._ids = itertools.count(1)

    def _acquire_worker(self) -> _Worker:
        """Return a live worker, starting/recycling one if needed."""
        with self._lock:
            w = self._worker
            if w is not None:
                with w.lock:
                    recycle = w.dead or w.proc.poll() is not None or (
                        w.served >= SCRAPY_WORKER_MAX_REQUESTS and not w.pending)
                if recycle:
                    w.stop()
                    w = self._worker = None
            if w is None:
                try:
                    w = _Worker()
                except Exception as exc:
                    raise ScrapyFetchError(f"cannot start Scrapy worker: {exc}", "worker_start_failed") from exc
                if not w.ready.wait(_START_TIMEOUT_S) or w.dead:
                    w.stop()
                    raise ScrapyFetchError("Scrapy worker did not become ready", "worker_start_failed")
                self._worker = w
            with w.lock:
                w.served += 1
            return w

    def fetch(self, url: str, timeout: int, user_agent: Optional[str], proxy_url: Optional[str] = None) -> dict:
        w = self._acquire_worker()
        rid = next(self._ids)
        pending = _Pending()
        with w.lock:
            w.pending[rid] = pending
        try:
            try:
                w.send({"id": rid, "url": url, "timeout": timeout, "user_agent": user_agent,
                        "max_bytes": MAX_HTML_BYTES, "proxy": proxy_url})
            except (OSError, ValueError) as exc:
                raise ScrapyFetchError(f"Scrapy worker unavailable: {exc}", "worker_exited")
            if not pending.event.wait(timeout + _RESULT_GRACE_S):
                # Worker's own watchdog should have answered; if not, it is wedged.
                self._discard(w)
                raise ScrapyFetchError("Scrapy worker did not answer in time", "timeout")
            return pending.response or {}
        finally:
            with w.lock:
                w.pending.pop(rid, None)

    def _discard(self, worker: _Worker) -> None:
        with self._lock:
            if self._worker is worker:
                self._worker = None
        worker.stop()

    def shutdown(self) -> None:
        with self._lock:
            w, self._worker = self._worker, None
        if w is not None:
            w.stop()


_service = _ScrapyService()
atexit.register(_service.shutdown)


def shutdown_scrapy_fallback() -> None:
    """Terminate the Scrapy worker process (called on service shutdown). Safe to call repeatedly."""
    _service.shutdown()


def fetch_html_scrapy(url: str, timeout: int = 20, user_agent: Optional[str] = None,
                      acquire_timeout: Optional[float] = None, proxy=None) -> "tuple[str, int, int, dict, str]":
    """Fetch ``url`` with Scrapy's HTTP stack. Returns the fetcher's standard 5-tuple.

    Only http(s) URLs are accepted. ``acquire_timeout`` bounds the wait for a
    free Scrapy slot (None = wait indefinitely). ``proxy`` is the project's ProxyEndpoint
    (chosen by the ProxyManager, never here); None = direct. The one shared worker process serves
    many projects, so the proxy travels with each request.
    """
    if not SCRAPY_AVAILABLE:
        raise ScrapyFetchError("Scrapy not installed", "engine_unavailable")
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        raise ScrapyFetchError("Scrapy fallback only fetches http/https URLs", "unsupported_scheme")

    if not SCRAPY_SEMAPHORE.acquire(timeout=acquire_timeout):
        raise ScrapyFetchError("no free Scrapy slot within the time budget", "engine_busy")
    try:
        started = time.time()
        resp = _service.fetch(url, max(1, int(timeout)), user_agent,
                              proxy.url_with_auth() if proxy is not None else None)
        if not resp.get("ok"):
            raise ScrapyFetchError(resp.get("error") or "Scrapy fetch failed", resp.get("reason") or "scrapy_error")
        html = resp.get("html") or ""
        if len(html.encode("utf-8", "ignore")) > MAX_HTML_BYTES:
            raise ScrapyFetchError("HTML too large", "response_too_large")
        elapsed_ms = int(resp.get("elapsed_ms") or (time.time() - started) * 1000)
        return html, int(resp.get("status") or 0), elapsed_ms, resp.get("headers") or {}, resp.get("final_url") or url
    finally:
        SCRAPY_SEMAPHORE.release()
