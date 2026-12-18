"""SSRF-safe `requests.get` for user-supplied URLs, for synchronous callers (see safe_fetch.py for the async one).

Same rules as safe_fetch: http/https on 80/443 only, no credentials, no internal host names, and every resolved address
must be public. The adapter runs once per redirect hop, so redirects are covered. The socket's real peer address is
checked again right after connecting and before any byte is sent, which closes the DNS-rebinding gap.

Blocked URLs raise requests.exceptions.InvalidURL, so existing `except requests.RequestException` handling still applies.
"""

import socket

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from api.safe_fetch import BlockedUrlError, MAX_REDIRECTS, is_public_ip, validate_url_syntax

BLOCKED_MESSAGE = "This URL is not allowed for security reasons"


class _PeerCheck:
    def _new_conn(self):
        sock = super()._new_conn()
        if not is_public_ip(sock.getpeername()[0]):
            sock.close()
            raise requests.exceptions.InvalidURL(BLOCKED_MESSAGE)
        return sock


class _SafeHTTPConnection(_PeerCheck, HTTPConnection):
    pass


class _SafeHTTPSConnection(_PeerCheck, HTTPSConnection):
    pass


class _SafeHTTPPool(HTTPConnectionPool):
    ConnectionCls = _SafeHTTPConnection


class _SafeHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _SafeHTTPSConnection


class _SafeAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _SafeHTTPPool, "https": _SafeHTTPSPool}

    def send(self, request, **kwargs):
        try:
            parts = validate_url_syntax(request.url)
        except BlockedUrlError as error:
            raise requests.exceptions.InvalidURL(error.message) from error
        try:
            infos = socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
        except OSError as error:
            raise requests.exceptions.ConnectionError("Could not find this website. Please check the address.") from error
        if not infos or not all(is_public_ip(info[4][0]) for info in infos):
            raise requests.exceptions.InvalidURL(BLOCKED_MESSAGE)
        return super().send(request, **kwargs)


def safe_get(url: str, *, headers=None, timeout=30) -> requests.Response:
    with requests.Session() as session:
        session.trust_env = False  # a proxy from the environment would connect on our behalf, unchecked
        session.max_redirects = MAX_REDIRECTS
        adapter = _SafeAdapter()
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session.get(url, headers=headers, timeout=timeout, allow_redirects=True)
