"""Value types for the proxy layer. No I/O here.

``ProxyEndpoint`` is the only object that carries proxy credentials. It is
immutable, its ``repr``/``str`` are redacted, and it exposes the credentials
only through the engine-specific builders below (``requests_proxies()``,
``playwright_config()``, ``url_with_auth()``) so a stray ``print(proxy)`` or
``logger.info("%s", proxy)`` can never leak them. Everything that gets logged or
persisted uses ``proxy_id`` only.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from urllib.parse import quote


class ProxyState:
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"        # recent failures, still assignable (ranked after HEALTHY)
    QUARANTINED = "QUARANTINED"  # temporarily unusable until ``quarantined_until``
    DISABLED = "DISABLED"        # operator switched off; never assigned, projects moved away

    ALL = (HEALTHY, DEGRADED, QUARANTINED, DISABLED)


class Outcome(enum.Enum):
    """What one outbound request tells us about the PROXY (not about the target site)."""

    SUCCESS = "success"            # the proxy delivered a response (any target status except a block signal)
    PROXY_FAULT = "proxy_fault"    # the proxy itself failed: unreachable, refused, auth rejected (407)
    BLOCK_SIGNAL = "block_signal"  # 403 / 429 / interstitial: the target may be rejecting this IP
    NEUTRAL = "neutral"            # says nothing reliable about the proxy (target DNS/SSL/timeouts, 5xx...)


@dataclass(frozen=True)
class ProxyEndpoint:
    id: str
    scheme: str
    host: str
    port: int
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    max_projects: int = 25

    # -- redaction ---------------------------------------------------------
    def __repr__(self) -> str:
        return f"ProxyEndpoint(id={self.id!r})"

    __str__ = __repr__

    # -- credential-free view (safe to log / persist) ----------------------
    @property
    def server(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"

    @property
    def has_auth(self) -> bool:
        return bool(self.username)

    # -- engine builders (these DO contain credentials: never log the result) --
    def url_with_auth(self) -> str:
        if not self.has_auth:
            return self.server
        user = quote(self.username, safe="")
        pwd = quote(self.password, safe="")
        return f"{self.scheme}://{user}:{pwd}@{self.host}:{self.port}"

    def requests_proxies(self) -> dict:
        url = self.url_with_auth()
        return {"http": url, "https": url}

    def playwright_config(self) -> dict:
        cfg = {"server": self.server}
        if self.has_auth:
            cfg["username"] = self.username
            cfg["password"] = self.password
        return cfg

    def httpx_proxy(self) -> str:
        return self.url_with_auth()
