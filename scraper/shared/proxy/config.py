"""Proxy layer configuration (environment only - no secrets in source or in Mongo).

Everything is optional; with ``PROXY_ENABLED`` unset/0 the whole layer is inert
and Odito connects directly to target websites.

Switches
    PROXY_ENABLED=0                 master switch (1/true/yes/on to enable)

Pool (credentials live ONLY here, never in MongoDB or logs)
    PROXY_POOL                      JSON array of objects, or comma/newline separated proxy URLs
        JSON  : [{"id":"dc-1","host":"1.2.3.4","port":8000,"username":"u","password":"p",
                  "scheme":"http","max_projects":25}, ...]
                "password" may be an ``enc:v1:...`` value (see ``encrypt_credential``) which is
                decrypted with PROXY_CREDENTIAL_ENCRYPTION_KEY - same AES-256-GCM scheme the
                Node backend uses for Google/WordPress/Meta credentials.
        URLs  : http://user:pass@host:port,http://user:pass@host2:port   (plaintext only)
    PROXY_HOST / PROXY_PORT / PROXY_USERNAME / PROXY_PASSWORD / PROXY_SCHEME
                                    single-proxy shortcut, used when PROXY_POOL is empty
    PROXY_CREDENTIAL_ENCRYPTION_KEY 64 hex chars (32 bytes); only needed for ``enc:v1:`` passwords

Capacity / assignment
    PROXY_MAX_PROJECTS=25           projects per proxy (default; a pool entry may override)
    PROXY_STRATEGY=pack             pack  = fill the fullest non-full proxy first (few IPs used)
                                    spread= least-loaded first
    PROXY_ON_EXHAUSTED=direct       when no proxy can take a project: direct (VPS IP, logged),
                                    overflow (least-loaded, ignore cap) or fail (raise)
    PROXY_ASSIGNMENT_TTL_DAYS=30    assignments idle this long are released to free capacity (0=never)

Health
    PROXY_FAILURE_THRESHOLD=3       consecutive proxy faults before quarantine
    PROXY_BLOCK_THRESHOLD=5         consecutive 403/429/interstitial responses before action
    PROXY_BLOCK_MIN_HOSTS=2         ...proxy is quarantined only if blocks came from >= this many
                                    distinct target hosts; otherwise only the affected project moves
    PROXY_QUARANTINE_SECONDS=900    quarantine duration
    PROXY_PROJECT_ROTATION_COOLDOWN_SECONDS=3600  min time between block-driven moves of one project
    PROXY_CACHE_TTL_SECONDS=15      in-process cache of assignments / proxy health (hot-path cost)
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from typing import Mapping, Optional
from urllib.parse import unquote, urlsplit

from .models import ProxyEndpoint

ENCRYPTION_PREFIX = "enc:v1:"
_TRUE = ("1", "true", "yes", "on")


class ProxyConfigError(ValueError):
    """Invalid proxy configuration. Messages never contain credentials."""


# ---------------------------------------------------------------------------
# Credential encryption - byte-compatible with the Node backend's
# encryptCredential()/decryptCredential() (AES-256-GCM, "enc:v1:iv:tag:data" hex).
# ---------------------------------------------------------------------------
def _key(env: Mapping[str, str]) -> bytes:
    key_hex = env.get("PROXY_CREDENTIAL_ENCRYPTION_KEY", "")
    if len(key_hex) != 64:
        raise ProxyConfigError("PROXY_CREDENTIAL_ENCRYPTION_KEY must be a 64-character hex string (32 bytes)")
    try:
        return bytes.fromhex(key_hex)
    except ValueError as exc:
        raise ProxyConfigError("PROXY_CREDENTIAL_ENCRYPTION_KEY is not valid hex") from exc


def encrypt_credential(plain: str, env: Optional[Mapping[str, str]] = None) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not plain or plain.startswith(ENCRYPTION_PREFIX):
        return plain
    iv = os.urandom(12)
    blob = AESGCM(_key(env or os.environ)).encrypt(iv, plain.encode("utf-8"), None)  # data || 16-byte tag
    data, tag = blob[:-16], blob[-16:]
    return f"{ENCRYPTION_PREFIX}{iv.hex()}:{tag.hex()}:{data.hex()}"


def decrypt_credential(value: str, env: Optional[Mapping[str, str]] = None) -> str:
    if not isinstance(value, str) or not value.startswith(ENCRYPTION_PREFIX):
        return value
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        iv_hex, tag_hex, data_hex = value[len(ENCRYPTION_PREFIX):].split(":")
        blob = bytes.fromhex(data_hex) + bytes.fromhex(tag_hex)
        return AESGCM(_key(env or os.environ)).decrypt(bytes.fromhex(iv_hex), blob, None).decode("utf-8")
    except ProxyConfigError:
        raise
    except Exception as exc:  # never echo the ciphertext
        raise ProxyConfigError("could not decrypt a proxy credential (wrong key or corrupted value)") from exc


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ProxySettings:
    enabled: bool = False
    pool: tuple = ()                        # tuple[ProxyEndpoint]
    max_projects: int = 25
    strategy: str = "pack"
    on_exhausted: str = "direct"
    assignment_ttl_days: int = 30
    failure_threshold: int = 3
    block_threshold: int = 5
    block_min_hosts: int = 2
    quarantine_seconds: int = 900
    project_rotation_cooldown_seconds: int = 3600
    cache_ttl_seconds: float = 15.0


def _int(env, name, default, minimum=0) -> int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        return max(minimum, int(raw))
    except ValueError as exc:
        raise ProxyConfigError(f"{name} must be an integer") from exc


def endpoint_id(scheme: str, host: str, port: int, username: str) -> str:
    """Stable, non-reversible id (so reordering PROXY_POOL never remaps assignments)."""
    digest = hashlib.sha256(f"{scheme}|{host.lower()}|{port}|{username}".encode()).hexdigest()[:8]
    return f"proxy_{digest}"


def _build_endpoint(env, *, host, port, username="", password="", scheme="http", id=None, max_projects=None,
                    default_max) -> ProxyEndpoint:
    scheme = (scheme or "http").lower()
    if scheme not in ("http", "https"):
        raise ProxyConfigError("proxy scheme must be http or https")
    if not host or not port:
        raise ProxyConfigError("proxy entry needs a host and a port")
    username = username or ""
    password = decrypt_credential(password or "", env)
    return ProxyEndpoint(
        id=str(id) if id else endpoint_id(scheme, host, int(port), username),
        scheme=scheme, host=str(host), port=int(port), username=username, password=password,
        max_projects=int(max_projects) if max_projects else default_max,
    )


def _parse_url(env, raw: str, default_max: int) -> ProxyEndpoint:
    parts = urlsplit(raw.strip())
    try:
        port = parts.port
    except ValueError:
        port = None
    if not parts.hostname or not port:
        raise ProxyConfigError("a PROXY_POOL URL entry is missing host or port")  # (value omitted: may hold creds)
    return _build_endpoint(env, host=parts.hostname, port=port, username=unquote(parts.username or ""),
                           password=unquote(parts.password or ""), scheme=parts.scheme or "http",
                           default_max=default_max)


def parse_pool(env: Mapping[str, str], default_max: int) -> tuple:
    raw = (env.get("PROXY_POOL") or "").strip()
    endpoints = []
    if raw:
        if raw.startswith("["):
            try:
                items = json.loads(raw)
            except ValueError as exc:
                raise ProxyConfigError("PROXY_POOL is not valid JSON") from exc
            for item in items:
                if not isinstance(item, dict):
                    raise ProxyConfigError("PROXY_POOL JSON entries must be objects")
                endpoints.append(_build_endpoint(
                    env, host=item.get("host"), port=item.get("port"), username=item.get("username", ""),
                    password=item.get("password", ""), scheme=item.get("scheme", "http"), id=item.get("id"),
                    max_projects=item.get("max_projects"), default_max=default_max))
        else:
            for chunk in raw.replace("\n", ",").split(","):
                if chunk.strip():
                    endpoints.append(_parse_url(env, chunk, default_max))
    elif env.get("PROXY_HOST"):
        endpoints.append(_build_endpoint(
            env, host=env.get("PROXY_HOST"), port=env.get("PROXY_PORT"), username=env.get("PROXY_USERNAME", ""),
            password=env.get("PROXY_PASSWORD", ""), scheme=env.get("PROXY_SCHEME", "http"), default_max=default_max))

    ids = [e.id for e in endpoints]
    if len(set(ids)) != len(ids):
        raise ProxyConfigError("PROXY_POOL contains duplicate proxies / ids")
    return tuple(endpoints)


def load_settings(env: Optional[Mapping[str, str]] = None) -> ProxySettings:
    env = os.environ if env is None else env
    enabled = (env.get("PROXY_ENABLED", "0") or "0").strip().lower() in _TRUE
    if not enabled:
        return ProxySettings(enabled=False)

    default_max = _int(env, "PROXY_MAX_PROJECTS", 25, minimum=1)
    strategy = (env.get("PROXY_STRATEGY") or "pack").lower()
    on_exhausted = (env.get("PROXY_ON_EXHAUSTED") or "direct").lower()
    if strategy not in ("pack", "spread"):
        raise ProxyConfigError("PROXY_STRATEGY must be 'pack' or 'spread'")
    if on_exhausted not in ("direct", "overflow", "fail"):
        raise ProxyConfigError("PROXY_ON_EXHAUSTED must be 'direct', 'overflow' or 'fail'")

    pool = parse_pool(env, default_max)
    return ProxySettings(
        enabled=True, pool=pool, max_projects=default_max, strategy=strategy, on_exhausted=on_exhausted,
        assignment_ttl_days=_int(env, "PROXY_ASSIGNMENT_TTL_DAYS", 30),
        failure_threshold=_int(env, "PROXY_FAILURE_THRESHOLD", 3, minimum=1),
        block_threshold=_int(env, "PROXY_BLOCK_THRESHOLD", 5, minimum=1),
        block_min_hosts=_int(env, "PROXY_BLOCK_MIN_HOSTS", 2, minimum=1),
        quarantine_seconds=_int(env, "PROXY_QUARANTINE_SECONDS", 900, minimum=1),
        project_rotation_cooldown_seconds=_int(env, "PROXY_PROJECT_ROTATION_COOLDOWN_SECONDS", 3600),
        cache_ttl_seconds=float(_int(env, "PROXY_CACHE_TTL_SECONDS", 15)),
    )
