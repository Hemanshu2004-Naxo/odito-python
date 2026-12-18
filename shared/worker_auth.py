"""Shared-secret authentication between the Node backend and this worker.

WORKER_SHARED_SECRET holds the same value in odito_backend, python_workers and video.
  * worker_headers()      -> header for callbacks to the backend. Never use it for any other host.
  * WorkerAuthMiddleware  -> refuses every inbound request without the secret, except health checks.

There is no "allow when unset" fallback: without a usable secret the worker answers 503.
"""

import hmac
import json
import os

HEADER_NAME = "x-worker-secret"
MIN_SECRET_LENGTH = 32
OPEN_PATHS = frozenset({"/api/health", "/health"})


def get_worker_secret():
    """The configured secret, or None when it is missing or too short to be safe."""
    secret = (os.getenv("WORKER_SHARED_SECRET") or "").strip()
    return secret if len(secret) >= MIN_SECRET_LENGTH else None


def worker_headers() -> dict:
    secret = get_worker_secret()
    return {HEADER_NAME: secret} if secret else {}


class WorkerAuthMiddleware:
    """Pure ASGI middleware, so new routes (and /docs, /openapi.json) are covered by default."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan" or (scope["type"] == "http" and scope["path"] in OPEN_PATHS):
            return await self.app(scope, receive, send)
        if scope["type"] != "http":  # this worker serves no websockets
            return await send({"type": "websocket.close", "code": 1008})

        expected = get_worker_secret()
        if not expected:
            return await self._refuse(send, 503, "Worker authentication is not configured")
        presented = next((v for k, v in scope["headers"] if k.lower() == HEADER_NAME.encode()), b"")
        if not hmac.compare_digest(presented, expected.encode()):
            return await self._refuse(send, 401, "Worker authentication failed")
        return await self.app(scope, receive, send)

    @staticmethod
    async def _refuse(send, status, message):
        body = json.dumps({"success": False, "message": message}).encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})
