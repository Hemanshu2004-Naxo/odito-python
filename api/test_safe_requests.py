import http.server
import threading
import unittest
from unittest import mock

import requests

from api import safe_requests
from api.safe_requests import safe_get


class _Server:
    """Local server on a random port; records whether any request ever reached it."""

    def __enter__(self):
        hits = self.hits = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("X-Test", "1")
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class SafeGetTests(unittest.TestCase):
    def test_blocks_internal_addresses_schemes_and_ports(self):
        for url in ("http://127.0.0.1/", "http://localhost/", "http://10.0.0.5/", "http://169.254.169.254/latest", "http://[::1]/",
                    "http://2130706433/", "http://user:pw@example.com/", "http://example.com:6379/", "http://metadata.google.internal/"):
            with self.subTest(url), self.assertRaises(requests.RequestException):
                safe_get(url, timeout=3)

    def test_blocks_public_name_that_resolves_to_an_internal_address(self):
        with mock.patch.object(safe_requests.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.5", 443))]):
            with self.assertRaises(requests.exceptions.InvalidURL):
                safe_get("http://example.com/", timeout=3)

    def test_rebinding_is_caught_before_any_request_is_sent(self):
        # The pre-check is told the host is public, but the socket really connects to 127.0.0.1.
        with _Server() as server, mock.patch.object(safe_requests._SafeAdapter, "send", requests.adapters.HTTPAdapter.send):
            with self.assertRaises(requests.RequestException):
                safe_get(server.url, timeout=3)
            self.assertEqual(server.hits, [])

    def test_redirect_to_internal_address_is_blocked(self):
        real = safe_requests.is_public_ip
        with _Server() as server, mock.patch.object(safe_requests, "is_public_ip", lambda ip: ip == "127.0.0.1" or real(ip)), \
                mock.patch("api.safe_fetch.ALLOWED_PORTS", (None, 80, 443, server.httpd.server_port)):
            ok = safe_get(server.url + "/", timeout=3)
            self.assertEqual((ok.status_code, ok.text, ok.headers["X-Test"]), (200, "ok", "1"))
            with self.assertRaises(requests.exceptions.InvalidURL):
                safe_get(server.url + "/redirect", timeout=3)


if __name__ == "__main__":
    unittest.main()
