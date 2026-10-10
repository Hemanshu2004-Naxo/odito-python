"""ProxyManager - the ONE place that decides "which IP does this project use?".

The fetch-fallback chain decides *which scraping technology* to try next; this
decides *which proxy* a project uses. The two are independent: every engine
(Requests, Playwright, Selenium, Scrapy, httpx, ...) asks here and gets the same
answer for the same project, so a project keeps one stable outbound identity.

Lifecycle of an assignment
    get_proxy(project)   -> existing assignment (sticky), or a new one
    assignment unusable  -> moved to another proxy (health-driven, never per request)
    release_proxy        -> frees the slot (also automatic after PROXY_ASSIGNMENT_TTL_DAYS idle)

Capacity (PROXY_MAX_PROJECTS) is enforced by an atomic reserve in the store, so
concurrent workers can never exceed it. State is in MongoDB (see ``store.py``) so it
is shared by all workers and survives restarts; this class only keeps small
time-bounded caches so a normal request costs a dict lookup, not a database call.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional, Union

from .config import ProxyConfigError, ProxySettings, load_settings
from .models import Outcome, ProxyEndpoint, ProxyState
from .scope import current_project_id
from .store import MongoProxyStore

_SUCCESS_FLUSH_EVERY = 50
_SUCCESS_FLUSH_SECONDS = 15.0
_WARN_INTERVAL_SECONDS = 60.0


class ProxyUnavailableError(RuntimeError):
    """No proxy can take the project and PROXY_ON_EXHAUSTED=fail."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)  # naive UTC, as pymongo returns


def _pid(proxy: Union[str, ProxyEndpoint, None]) -> Optional[str]:
    return proxy.id if isinstance(proxy, ProxyEndpoint) else proxy


class ProxyManager:
    def __init__(self, settings: ProxySettings, store=None, store_factory: Optional[Callable] = None,
                 clock: Callable[[], datetime] = _utcnow):
        self.settings = settings
        self.enabled = settings.enabled
        self._endpoints = {e.id: e for e in settings.pool}
        self._store = store
        self._store_factory = store_factory
        self._clock = clock
        self._ready = False
        self._lock = threading.RLock()
        self._ready_lock = threading.Lock()
        self._assign_cache: dict = {}      # project_id -> (proxy_id, expires_monotonic)
        self._view_cache: dict = {}        # proxy_id -> (doc, expires_monotonic)
        self._pending_success: dict = {}   # proxy_id -> count not yet flushed
        self._last_flush = time.monotonic()
        self._touched: dict = {}           # project_id -> monotonic of last last_used_at write
        self._project_blocks: dict = {}    # project_id -> consecutive block signals seen by THIS process
        self._warned: dict = {}
        self._no_proxy_until: dict = {}    # project_id -> monotonic: "nothing available" memo (avoids hammering Mongo)
        self._last_reclaim = -1e9
        self.stats = {"assignments": 0, "rotations": 0, "quarantines": 0, "released": 0,
                      "exhausted": 0, "unscoped_requests": 0, "store_errors": 0}

    # ======================================================================
    # public API
    # ======================================================================
    def get_proxy(self, project_id: Optional[str] = None) -> Optional[ProxyEndpoint]:
        """The proxy this project must use, or None for a direct connection.

        ``project_id`` defaults to the ambient ``project_scope``. Stable: the same project gets the
        same proxy until health forces a move. Raises ProxyUnavailableError only with
        PROXY_ON_EXHAUSTED=fail.
        """
        if not self.enabled:
            return None
        project = str(project_id) if project_id else current_project_id()
        if not project:
            self._bump("unscoped_requests")
            self._warn("unscoped", "PROXY_UNSCOPED_REQUEST an outbound request has no project in scope -> direct "
                                   "connection (a code path is missing project_scope / submit_in_scope)")
            return None
        try:
            return self._resolve(project)
        except ProxyUnavailableError:
            raise
        except Exception as exc:  # store / Mongo trouble must not take scraping down by itself
            self._bump("store_errors")
            self._warn("store", f"PROXY_STORE_ERROR error={type(exc).__name__}")
            return self._on_unavailable(project, f"store_error:{type(exc).__name__}")

    def assign_proxy(self, project_id: str) -> Optional[ProxyEndpoint]:
        """Assign (or return the existing) proxy for a project. Idempotent."""
        if not self.enabled:
            return None
        self._ensure_ready()
        existing = self._store.get_assignment(str(project_id))
        if existing:
            return self.get_proxy(project_id)
        return self._assign_new(str(project_id))

    def release_proxy(self, project_id: str) -> bool:
        """Drop a project's assignment and free its slot (e.g. project deleted)."""
        if not self.enabled:
            return False
        self._ensure_ready()
        project = str(project_id)
        gone = self._store.delete_assignment(project)
        with self._lock:
            self._assign_cache.pop(project, None)
        if gone:
            self._store.release_slot(gone["proxy_id"])
            self._bump("released")
            self._log("PROXY_RELEASED", project=project, proxy_id=gone["proxy_id"])
        return bool(gone)

    def rotate_proxy(self, project_id: str, reason: str = "manual") -> Optional[ProxyEndpoint]:
        """Move a project to a different proxy now."""
        if not self.enabled:
            return None
        self._ensure_ready()
        project = str(project_id)
        current = self._store.get_assignment(project)
        if not current:
            return self._assign_new(project)
        return self._rotate(project, current["proxy_id"], reason)

    def report_success(self, proxy: Union[str, ProxyEndpoint, None], project_id: Optional[str] = None) -> None:
        """The proxy delivered a response (any target status that is not a block signal)."""
        proxy_id = _pid(proxy)
        if not self.enabled or not proxy_id:
            return
        project = project_id or current_project_id()
        flush = False
        with self._lock:
            self._pending_success[proxy_id] = self._pending_success.get(proxy_id, 0) + 1
            if project:
                self._project_blocks.pop(project, None)
            total = sum(self._pending_success.values())
            flush = total >= _SUCCESS_FLUSH_EVERY or (time.monotonic() - self._last_flush) >= _SUCCESS_FLUSH_SECONDS
        try:
            self._ensure_ready()
            view = self._view(proxy_id)
            if view and (view.get("consecutive_failures") or view.get("block_signals")
                         or view.get("state") != ProxyState.HEALTHY):
                self._store.reset_health(proxy_id)
                self._invalidate_view(proxy_id)
            if flush:
                self._flush_successes()
        except Exception as exc:
            self._bump("store_errors")
            self._warn("store", f"PROXY_STORE_ERROR error={type(exc).__name__}")

    def report_failure(self, proxy: Union[str, ProxyEndpoint, None], kind: Outcome = Outcome.PROXY_FAULT,
                       project_id: Optional[str] = None, host: Optional[str] = None) -> None:
        """Record a proxy fault or a block signal. May quarantine the proxy / move the project."""
        proxy_id = _pid(proxy)
        if not self.enabled or not proxy_id or kind not in (Outcome.PROXY_FAULT, Outcome.BLOCK_SIGNAL):
            return
        project = project_id or current_project_id()
        try:
            self._ensure_ready()
            now = self._clock()
            if kind is Outcome.PROXY_FAULT:
                doc = self._store.record_fault(proxy_id, now)
                if doc is None:
                    return
                if doc.get("consecutive_failures", 0) >= self.settings.failure_threshold:
                    self.quarantine_proxy(proxy_id, reason="consecutive_faults")
                else:
                    self._store.mark_degraded(proxy_id)
            else:
                doc = self._store.record_block(proxy_id, host or "", now)
                if doc is None:
                    return
                if doc.get("block_signals", 0) >= self.settings.block_threshold:
                    if len(doc.get("block_hosts", [])) >= self.settings.block_min_hosts:
                        self.quarantine_proxy(proxy_id, reason="block_signals")
                    else:
                        # Blocked on a single site: this IP is burned for THAT project, not for everyone.
                        self._store.clear_block_counters(proxy_id)
                        if project:
                            self._rotate_for_block(project, proxy_id)
            self._invalidate_view(proxy_id)
        except Exception as exc:
            self._bump("store_errors")
            self._warn("store", f"PROXY_STORE_ERROR error={type(exc).__name__}")

    def quarantine_proxy(self, proxy: Union[str, ProxyEndpoint], seconds: Optional[int] = None,
                         reason: str = "manual") -> None:
        """Take a proxy out of rotation for ``seconds`` (default PROXY_QUARANTINE_SECONDS).
        Its projects move to other proxies lazily, on their next request."""
        if not self.enabled:
            return
        proxy_id = _pid(proxy)
        self._ensure_ready()
        now = self._clock()
        until = now + timedelta(seconds=seconds or self.settings.quarantine_seconds)
        self._store.quarantine(proxy_id, until, now, reason)
        self._invalidate_view(proxy_id)
        self._bump("quarantines")
        self._log("PROXY_QUARANTINED", proxy_id=proxy_id, reason=reason, seconds=int((until - now).total_seconds()))

    def snapshot(self) -> dict:
        """Operational view (no credentials): manager counters + per-proxy state."""
        out = {"enabled": self.enabled, **self.stats, "proxies": []}
        if self.enabled:
            self._ensure_ready()
            for d in self._store.list_proxies():
                out["proxies"].append({k: d.get(k) for k in (
                    "_id", "state", "current_projects", "max_projects", "success_count", "failure_count",
                    "block_count", "consecutive_failures", "block_signals", "quarantined_until")})
        return out

    def flush(self) -> None:
        """Write buffered success counters (called at shutdown)."""
        if self.enabled and self._ready:
            try:
                self._flush_successes()
            except Exception:
                pass

    # ======================================================================
    # resolution / assignment
    # ======================================================================
    def _resolve(self, project: str) -> Optional[ProxyEndpoint]:
        self._ensure_ready()
        if self._memoized_unavailable(project):
            return self._on_unavailable(project, "memoized", memoized=True)
        proxy_id = self._cached_assignment(project)
        if proxy_id is None:
            doc = self._store.get_assignment(project)
            if doc is None:
                return self._assign_new(project)
            proxy_id = doc["proxy_id"]
            self._cache_assignment(project, proxy_id)

        view = self._view(proxy_id)
        if view is not None and proxy_id in self._endpoints and self._usable(view):
            self._touch(project)
            return self._endpoints[proxy_id]
        return self._rotate(project, proxy_id, "proxy_unusable")

    def _assign_new(self, project: str) -> Optional[ProxyEndpoint]:
        for attempt in (0, 1):
            endpoint = self._claim(project)
            if endpoint is not None:
                return endpoint
            if attempt == 0 and self._reclaim_capacity():
                continue
            break
        return self._on_unavailable(project, "no_capacity")

    def _rotate(self, project: str, old_id: str, reason: str) -> Optional[ProxyEndpoint]:
        endpoint = self._claim(project, exclude={old_id}, rotating_from=old_id, reason=reason)
        if endpoint is None and self._reclaim_capacity():
            endpoint = self._claim(project, exclude={old_id}, rotating_from=old_id, reason=reason)
        if endpoint is not None:
            return endpoint
        old_view = self._view(old_id)
        if old_view is not None and old_id in self._endpoints and self._usable(old_view):
            return self._endpoints[old_id]  # nothing better, and the current one is fine - stay put
        return self._on_unavailable(project, "no_replacement")

    def _claim(self, project: str, exclude=(), rotating_from: Optional[str] = None,
               reason: str = "") -> Optional[ProxyEndpoint]:
        """Pick a proxy and bind the project to it atomically (reserve slot -> claim/CAS -> undo on loss)."""
        now = self._clock()
        overflow = self.settings.on_exhausted == "overflow"
        for ignore_cap in ((False, True) if overflow else (False,)):
            for doc in self._ranked_candidates(now, exclude, ignore_cap):
                proxy_id = doc["_id"]
                cap = None if ignore_cap else self._cap(doc)
                if not self._store.reserve_slot(proxy_id, cap):
                    continue  # lost the race for the last slot
                if rotating_from is None:
                    if self._store.insert_assignment(project, proxy_id, now):
                        self._cache_assignment(project, proxy_id)
                        self._no_proxy_until.pop(project, None)
                        self._bump("assignments")
                        self._log("PROXY_ASSIGNED", project=project, proxy_id=proxy_id,
                                  load=f"{doc.get('current_projects', 0) + 1}/{self._cap(doc)}")
                        return self._endpoints[proxy_id]
                    self._store.release_slot(proxy_id)  # another worker assigned this project first
                    return self._current_endpoint(project)
                if self._store.move_assignment(project, rotating_from, proxy_id, reason, now):
                    self._store.release_slot(rotating_from)
                    self._cache_assignment(project, proxy_id)
                    self._bump("rotations")
                    self._log("PROXY_ROTATED", project=project, from_proxy=rotating_from, to_proxy=proxy_id,
                              reason=reason)
                    return self._endpoints[proxy_id]
                self._store.release_slot(proxy_id)  # someone else already moved this project
                return self._current_endpoint(project)
        return None

    def _current_endpoint(self, project: str) -> Optional[ProxyEndpoint]:
        doc = self._store.get_assignment(project)
        if not doc:
            return None
        self._cache_assignment(project, doc["proxy_id"])
        return self._endpoints.get(doc["proxy_id"])

    def _ranked_candidates(self, now: datetime, exclude, ignore_cap: bool) -> list:
        docs = []
        for d in self._store.list_proxies():
            pid = d["_id"]
            if pid in exclude or pid not in self._endpoints or not self._usable(d, now):
                continue
            if not ignore_cap and d.get("current_projects", 0) >= self._cap(d):
                continue
            docs.append(d)
        pack = self.settings.strategy == "pack" and not ignore_cap

        def key(d):
            healthy = 0 if (d.get("state") == ProxyState.HEALTHY) else 1
            load = d.get("current_projects", 0)
            return (healthy, -load if pack else load, d["_id"])
        return sorted(docs, key=key)

    def _rotate_for_block(self, project: str, proxy_id: str) -> None:
        a = self._store.get_assignment(project)
        if not a or a["proxy_id"] != proxy_id:
            return
        rotated_at = a.get("rotated_at")
        cooldown = self.settings.project_rotation_cooldown_seconds
        if rotated_at and (self._clock() - rotated_at).total_seconds() < cooldown:
            return
        self._rotate(project, proxy_id, "blocked_on_target")

    # ======================================================================
    # capacity reclamation / exhaustion policy
    # ======================================================================
    def _reclaim_capacity(self) -> bool:
        """When the pool looks full: release long-idle assignments, then repair leaked counters."""
        with self._lock:
            if time.monotonic() - self._last_reclaim < _WARN_INTERVAL_SECONDS:
                return False
            self._last_reclaim = time.monotonic()
        released = 0
        ttl = self.settings.assignment_ttl_days
        if ttl > 0:
            released = self._store.release_stale(self._clock() - timedelta(days=ttl))
            if released:
                self._bump("released", released)
                self._log("PROXY_STALE_RELEASED", count=released)
        before = sum(d.get("current_projects", 0) for d in self._store.list_proxies())
        self._store.reconcile_counts()
        after = sum(d.get("current_projects", 0) for d in self._store.list_proxies())
        return bool(released) or after < before

    def _on_unavailable(self, project: str, why: str, memoized: bool = False) -> Optional[ProxyEndpoint]:
        policy = self.settings.on_exhausted
        if not memoized:
            self._bump("exhausted")
            with self._lock:  # remember for a moment so a full pool is not re-queried on every request
                self._no_proxy_until[project] = time.monotonic() + max(self.settings.cache_ttl_seconds, 5.0)
            if policy != "fail":
                self._warn("exhausted", f"PROXY_UNAVAILABLE reason={why} policy={policy} -> direct connection")
        if policy == "fail":
            raise ProxyUnavailableError(f"no proxy available for project ({why})")
        return None

    def _memoized_unavailable(self, project: str) -> bool:
        with self._lock:
            until = self._no_proxy_until.get(project)
            if until is None:
                return False
            if until > time.monotonic():
                return True
            del self._no_proxy_until[project]
            return False

    # ======================================================================
    # caches / health view
    # ======================================================================
    def _cap(self, doc: dict) -> int:
        return int(doc.get("max_projects") or self.settings.max_projects)

    def _usable(self, doc: dict, now: Optional[datetime] = None) -> bool:
        if not doc or not doc.get("in_pool", True):
            return False
        state = doc.get("state")
        if state == ProxyState.DISABLED:
            return False
        if state == ProxyState.QUARANTINED:
            until = doc.get("quarantined_until")
            return bool(until) and until <= (now or self._clock())  # half-open after expiry
        return True

    def _cached_assignment(self, project: str) -> Optional[str]:
        with self._lock:
            hit = self._assign_cache.get(project)
            if hit and hit[1] > time.monotonic():
                return hit[0]
            self._assign_cache.pop(project, None)
        return None

    def _cache_assignment(self, project: str, proxy_id: str) -> None:
        with self._lock:
            self._assign_cache[project] = (proxy_id, time.monotonic() + self.settings.cache_ttl_seconds)

    def _view(self, proxy_id: str) -> Optional[dict]:
        with self._lock:
            hit = self._view_cache.get(proxy_id)
            if hit and hit[1] > time.monotonic():
                return hit[0]
        doc = self._store.get_proxy(proxy_id)
        with self._lock:
            self._view_cache[proxy_id] = (doc, time.monotonic() + self.settings.cache_ttl_seconds)
        return doc

    def _invalidate_view(self, proxy_id: str) -> None:
        with self._lock:
            self._view_cache.pop(proxy_id, None)
            for project, (pid, _) in list(self._assign_cache.items()):
                if pid == proxy_id:
                    del self._assign_cache[project]

    def _touch(self, project: str) -> None:
        """Keep last_used_at fresh (for stale release) without a write per request."""
        with self._lock:
            if time.monotonic() - self._touched.get(project, -1e9) < 3600:
                return
            self._touched[project] = time.monotonic()
        try:
            self._store.touch_assignment(project, self._clock())
        except Exception:
            pass

    def _flush_successes(self) -> None:
        with self._lock:
            pending, self._pending_success = self._pending_success, {}
            self._last_flush = time.monotonic()
        now = self._clock()
        for proxy_id, n in pending.items():
            self._store.add_successes(proxy_id, n, now)

    # ======================================================================
    # setup / logging
    # ======================================================================
    def _ensure_ready(self) -> None:
        if self._ready:
            return
        with self._ready_lock:
            if self._ready:
                return
            if self._store is None:
                if self._store_factory is None:
                    from db import db as _database  # lazy: needs MongoDB env; never imported when disabled
                    self._store = MongoProxyStore(_database)
                else:
                    self._store = self._store_factory()
            self._store.ensure_indexes()
            self._store.sync_pool(self.settings.pool, self._clock())
            self._ready = True
            self._log("PROXY_POOL_READY", proxies=len(self.settings.pool), max_projects=self.settings.max_projects,
                      strategy=self.settings.strategy, on_exhausted=self.settings.on_exhausted)

    def _bump(self, key: str, n: int = 1) -> None:
        with self._lock:
            self.stats[key] = self.stats.get(key, 0) + n

    def _log(self, event: str, **fields) -> None:
        print(event + "".join(f" {k}={v}" for k, v in fields.items()))  # ids + counters only, never credentials

    def _warn(self, key: str, message: str) -> None:
        now = time.monotonic()
        with self._lock:
            if now - self._warned.get(key, -1e9) < _WARN_INTERVAL_SECONDS:
                return
            self._warned[key] = now
        print(message)


# ---------------------------------------------------------------------------
# process-wide singleton
# ---------------------------------------------------------------------------
_manager: Optional[ProxyManager] = None
_manager_lock = threading.Lock()


def get_proxy_manager() -> ProxyManager:
    global _manager
    if _manager is None:
        with _manager_lock:
            if _manager is None:
                settings = load_settings()
                if settings.enabled and not settings.pool:
                    raise ProxyConfigError("PROXY_ENABLED=1 but no proxies are configured (PROXY_POOL / PROXY_HOST)")
                _manager = ProxyManager(settings)
    return _manager


def set_proxy_manager(manager: Optional[ProxyManager]) -> None:
    """Install (or clear, with None) the process-wide manager. Used at startup and by tests."""
    global _manager
    with _manager_lock:
        _manager = manager
