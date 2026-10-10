"""Local authenticating relay + CONNECT tunnel helper.

Why this exists
    Chrome/Selenium cannot take proxy credentials: ``--proxy-server=http://user:pass@host`` is
    ignored, the auth prompt cannot be answered in headless mode, and branded Chrome >= 137 no longer
    honours ``--load-extension`` (the usual workaround). So Selenium is pointed at a tiny relay on
    127.0.0.1 that forwards to the real proxy and adds ``Proxy-Authorization`` itself.

    Playwright (per-context ``proxy={server,username,password}``), Requests, httpx and Scrapy all
    authenticate natively and do NOT use this.

Properties
    * one relay per proxy id, started lazily, shared by every Selenium session using that proxy;
    * binds to 127.0.0.1 only, random port;
    * credentials stay in this process; they are never written to a command line (visible in the
      process list) the way ``--proxy-server=user:pass@...`` would be;
    * HTTPS is tunnelled with CONNECT (end-to-end TLS - the relay never sees page content);
      plain HTTP is forwarded one request per connection so the auth header is injected every time;
    * proxy faults it observes (upstream unreachable, 407) are reported through ``on_fault`` so the
      ProxyManager's health stays accurate even though Chrome only sees generic network errors.
"""

from __future__ import annotations

import base64
import socket
import threading
from typing import Callable, Optional

from .models import ProxyEndpoint

_HEAD_LIMIT = 64 * 1024
_UPSTREAM_CONNECT_TIMEOUT = 15
_MAX_CONNECTIONS = 128


def _read_head(sock: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data and len(data) < _HEAD_LIMIT:
        chunk = sock.recv(8192)
        if not chunk:
            break
        data += chunk
    return data


def _basic_auth(endpoint: ProxyEndpoint) -> bytes:
    if not endpoint.has_auth:
        return b""
    token = base64.b64encode(f"{endpoint.username}:{endpoint.password}".encode()).decode()
    return f"Proxy-Authorization: Basic {token}\r\n".encode()


def _status_of(head: bytes) -> int:
    try:
        return int(head.split(b" ", 2)[1])
    except (IndexError, ValueError):
        return 0


def _pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _bridge(a: socket.socket, b: socket.socket) -> None:
    t = threading.Thread(target=_pump, args=(b, a), daemon=True)
    t.start()
    _pump(a, b)
    t.join(10)


def open_tunnel(endpoint: ProxyEndpoint, host: str, port: int, timeout: float = 10) -> socket.socket:
    """Open a raw TCP tunnel to host:port through an HTTP proxy (CONNECT). Caller owns the socket.

    Used for protocols that cannot be sent as an HTTP request through the proxy (e.g. the SSL
    certificate check, which needs the target's own TLS handshake)."""
    try:
        sock = socket.create_connection((endpoint.host, endpoint.port), timeout=timeout)
    except OSError as exc:
        err = ConnectionError(f"cannot connect to proxy: {type(exc).__name__}")
        err.fetch_reason = "proxy_error"  # the proxy itself is unreachable - not the target's fault
        raise err from exc
    try:
        sock.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n".encode() + _basic_auth(endpoint) + b"\r\n")
        head = _read_head(sock)
        status = _status_of(head)
        if status != 200:
            err = ConnectionError(f"proxy refused CONNECT (status {status})")
            if status == 407:
                err.fetch_reason = "proxy_auth_failed"
            raise err
        return sock
    except BaseException:
        sock.close()
        raise


class LocalProxyRelay:
    def __init__(self, endpoint: ProxyEndpoint, on_fault: Optional[Callable[[], None]] = None):
        self.endpoint = endpoint
        self._on_fault = on_fault or (lambda: None)
        self._slots = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(128)
        self.port = self._srv.getsockname()[1]
        self._closed = False
        threading.Thread(target=self._serve, name=f"proxy-relay-{endpoint.id}", daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._closed = True
        try:
            self._srv.close()
        except OSError:
            pass

    def _serve(self) -> None:
        while not self._closed:
            try:
                client, _ = self._srv.accept()
            except OSError:
                return
            if not self._slots.acquire(blocking=False):
                client.close()  # shed load rather than spawn unbounded threads
                continue
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _fault(self) -> None:
        try:
            self._on_fault()
        except Exception:
            pass

    def _handle(self, client: socket.socket) -> None:
        upstream = None
        try:
            client.settimeout(60)
            head = _read_head(client)
            if not head:
                return
            first_line, _, rest = head.partition(b"\r\n")
            method = first_line.split(b" ", 1)[0].upper()
            try:
                upstream = socket.create_connection((self.endpoint.host, self.endpoint.port),
                                                    timeout=_UPSTREAM_CONNECT_TIMEOUT)
            except OSError:
                self._fault()
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            upstream.settimeout(60)
            auth = _basic_auth(self.endpoint)

            if method == b"CONNECT":
                target = first_line.split(b" ")[1]
                upstream.sendall(b"CONNECT " + target + b" HTTP/1.1\r\nHost: " + target + b"\r\n" + auth + b"\r\n")
                reply = _read_head(upstream)
                if _status_of(reply) == 407:
                    self._fault()
                client.sendall(reply)
                if 200 <= _status_of(reply) < 300:
                    _bridge(client, upstream)
                return

            # plain HTTP: strip hop-by-hop / existing proxy auth headers, add ours, one request per connection
            head_block, sep, body_start = head.partition(b"\r\n\r\n")
            lines = head_block.split(b"\r\n")
            kept = [l for l in lines[1:] if not l.lower().startswith((b"proxy-authorization:", b"proxy-connection:", b"connection:"))]
            upstream.sendall(lines[0] + b"\r\n" + b"\r\n".join(kept) + b"\r\n" + auth + b"Connection: close\r\n\r\n" + body_start)
            first = upstream.recv(65536)
            if not first:
                return
            if _status_of(first) == 407:
                self._fault()
            client.sendall(first)
            _bridge(client, upstream)
        except OSError:
            pass
        finally:
            self._slots.release()
            for s in (upstream, client):
                try:
                    if s:
                        s.close()
                except OSError:
                    pass


_relays: dict = {}
_relays_lock = threading.Lock()


def get_relay_url(endpoint: ProxyEndpoint, on_fault: Optional[Callable[[], None]] = None) -> str:
    """URL of the local relay for this proxy (created on first use)."""
    with _relays_lock:
        relay = _relays.get(endpoint.id)
        if relay is None or relay._closed:
            relay = _relays[endpoint.id] = LocalProxyRelay(endpoint, on_fault)
        return relay.url


def shutdown_relays() -> None:
    with _relays_lock:
        relays, _relays_clear = list(_relays.values()), _relays.clear()
    for r in relays:
        r.close()
