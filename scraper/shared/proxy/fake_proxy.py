"""A tiny local HTTP forward proxy for TESTS (not used by production code).

It lets the proxy tests prove, with the real engines, that traffic really goes
through the assigned proxy and never touches the network directly:

* Hostnames in ``host_map`` (e.g. ``target.odito.test``) do not resolve
  anywhere on the machine. They are only reachable *through* this proxy, which
  maps them to a local test server. A request that bypasses the proxy fails
  with a DNS error - so success == "went through the proxy".
* Enforces HTTP Basic proxy auth (407 otherwise), like a commercial proxy.
* Records every request (method, target host, authed?) in ``self.log``.
* Handles plain-HTTP absolute-URI requests and CONNECT tunnels.
"""

from __future__ import annotations

import base64
import socket
import threading
from urllib.parse import urlsplit

_HEAD_LIMIT = 64 * 1024


def _read_head(sock: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data and len(data) < _HEAD_LIMIT:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def _pipe(a: socket.socket, b: socket.socket) -> None:
    def pump(src, dst):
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

    t = threading.Thread(target=pump, args=(b, a), daemon=True)
    t.start()
    pump(a, b)
    t.join(5)


class FakeProxy:
    def __init__(self, username: str = "user", password: str = "pass", host_map: "dict | None" = None,
                 require_auth: bool = True):
        self.username, self.password = username, password
        self.host_map = dict(host_map or {})  # hostname -> (ip, port or None=keep requested port)
        self.require_auth = require_auth
        self.mode = "ok"  # "ok" | "deny" (always 403 from the target side) | "block429"
        self.log: list = []
        self._lock = threading.Lock()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(64)
        self.port = self._srv.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> "FakeProxy":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop = True
        try:
            self._srv.close()
        except OSError:
            pass

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    # -- introspection -----------------------------------------------------
    def hosts_seen(self, authed_only: bool = True) -> list:
        with self._lock:
            return [e["host"] for e in self.log if e["authed"] or not authed_only]

    def count(self, host: str) -> int:
        return self.hosts_seen().count(host)

    # -- internals ---------------------------------------------------------
    def _serve(self):
        while not self._stop:
            try:
                client, _ = self._srv.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _record(self, method, host, authed):
        with self._lock:
            self.log.append({"method": method, "host": host, "authed": authed})

    def _authed(self, head: bytes) -> bool:
        if not self.require_auth:
            return True
        expected = "Basic " + base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
        for line in head.split(b"\r\n")[1:]:
            if line.lower().startswith(b"proxy-authorization:"):
                return line.split(b":", 1)[1].strip().decode(errors="ignore") == expected
        return False

    def _upstream(self, host: str, port: int) -> socket.socket:
        ip, mapped_port = self.host_map[host]
        return socket.create_connection((ip, mapped_port or port), timeout=10)

    def _handle(self, client: socket.socket):
        try:
            client.settimeout(30)
            head = _read_head(client)
            if not head:
                return
            request_line = head.split(b"\r\n", 1)[0].decode("latin-1")
            method, target, _version = request_line.split(" ", 2)
            if method == "CONNECT":
                host, _, port = target.partition(":")
                port = int(port or 443)
            else:
                parts = urlsplit(target)
                host, port = parts.hostname or "", parts.port or 80
            authed = self._authed(head)
            self._record(method, host, authed)
            if not authed:
                client.sendall(b'HTTP/1.1 407 Proxy Authentication Required\r\n'
                               b'Proxy-Authenticate: Basic realm="fake"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                return
            if self.mode == "block429":
                client.sendall(b"HTTP/1.1 429 Too Many Requests\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            if host not in self.host_map:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            try:
                upstream = self._upstream(host, port)
            except OSError:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            with upstream:
                if method == "CONNECT":
                    client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    _pipe(client, upstream)
                    return
                # absolute-URI -> origin-form, one request per connection
                parts = urlsplit(target)
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                lines = head.split(b"\r\n\r\n", 1)[0].split(b"\r\n")[1:]
                kept = [l for l in lines if not l.lower().startswith((b"proxy-", b"connection:"))]
                upstream.sendall(f"{method} {path} HTTP/1.1\r\n".encode() + b"\r\n".join(kept)
                                 + b"\r\nConnection: close\r\n\r\n")
                _pipe(client, upstream)
        except Exception:
            pass
        finally:
            try:
                client.close()
            except OSError:
                pass
