import asyncio
import os
import unittest
from unittest import mock

import httpx

from shared.worker_auth import HEADER_NAME, WorkerAuthMiddleware, worker_headers

SECRET = "s" * 40


async def _app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def status(path, headers=None, secret=SECRET):
    async def go():
        transport = httpx.ASGITransport(app=WorkerAuthMiddleware(_app))
        async with httpx.AsyncClient(transport=transport, base_url="http://worker") as client:
            return (await client.post(path, headers=headers or {})).status_code
    with mock.patch.dict(os.environ, {"WORKER_SHARED_SECRET": secret}):
        return asyncio.run(go())


class WorkerAuthTests(unittest.TestCase):
    def test_refuses_missing_and_wrong_secret(self):
        for path in ("/api/jobs/cancel", "/api/homepage-audit", "/docs", "/workers/claim"):
            self.assertEqual(status(path), 401)
            self.assertEqual(status(path, {HEADER_NAME: "wrong"}), 401)

    def test_accepts_right_secret(self):
        self.assertEqual(status("/api/jobs/cancel", {HEADER_NAME: SECRET}), 200)

    def test_fails_closed_without_usable_secret(self):
        for bad in ("", "short"):
            self.assertEqual(status("/api/jobs/cancel", {HEADER_NAME: bad}, secret=bad), 503)

    def test_health_stays_open(self):
        self.assertEqual(status("/api/health"), 200)

    def test_callback_header(self):
        with mock.patch.dict(os.environ, {"WORKER_SHARED_SECRET": SECRET}):
            self.assertEqual(worker_headers(), {HEADER_NAME: SECRET})


if __name__ == "__main__":
    unittest.main()
