"""MongoDB persistence for proxy state. The ONLY place that touches the collections.

Collections
    proxy_pool         one doc per proxy:  _id=proxy_id, host, port, scheme, max_projects, in_pool,
                       state, current_projects, success_count, failure_count, block_count,
                       consecutive_failures, block_signals, block_hosts, last_success_at,
                       last_failure_at, quarantined_until, ...
                       NO username / password - credentials never reach MongoDB (they live in env).
    proxy_assignments  one doc per project:  _id=project_id, proxy_id, assigned_at, last_used_at,
                       rotation_count, rotated_at, rotation_reason, history[]

Concurrency model (multiple workers / processes share these collections)
    Only single-document atomic operations are used - that is what MongoDB guarantees:

      reserve    find_one_and_update({_id, state!=DISABLED, current_projects: {$lt: cap}},
                                     {$inc: {current_projects: 1}})        -> capacity can never be exceeded
      claim      insert_one({_id: project_id, ...})                          -> unique _id: one winner per project
      move       find_one_and_update({_id: project_id, proxy_id: old}, ...)  -> compare-and-swap

    ``current_projects`` is a denormalised counter; ``proxy_assignments`` is the truth. A process
    dying between "reserve" and "claim" can leak one slot, which ``reconcile_counts()`` repairs.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Iterable, Optional

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from .models import ProxyEndpoint, ProxyState

POOL_COLLECTION = "proxy_pool"
ASSIGNMENT_COLLECTION = "proxy_assignments"
_HISTORY_LIMIT = 10


def host_key(host: str) -> str:
    return hashlib.sha1((host or "").lower().encode()).hexdigest()[:10]


class MongoProxyStore:
    def __init__(self, database):
        self.pool = database[POOL_COLLECTION]
        self.assignments = database[ASSIGNMENT_COLLECTION]

    # -- setup -------------------------------------------------------------
    def ensure_indexes(self) -> None:
        self.assignments.create_index("proxy_id")
        self.assignments.create_index("last_used_at")

    def sync_pool(self, endpoints: Iterable[ProxyEndpoint], now: datetime) -> None:
        """Idempotent; safe to run concurrently from every worker. Never overwrites health or counters."""
        ids = []
        for e in endpoints:
            ids.append(e.id)
            self.pool.update_one(
                {"_id": e.id},
                {"$setOnInsert": {
                    "state": ProxyState.HEALTHY, "current_projects": 0, "success_count": 0, "failure_count": 0,
                    "block_count": 0, "consecutive_failures": 0, "block_signals": 0, "block_hosts": [],
                    "quarantine_count": 0, "quarantined_until": None, "last_success_at": None,
                    "last_failure_at": None, "created_at": now},
                 "$set": {"host": e.host, "port": e.port, "scheme": e.scheme, "max_projects": e.max_projects,
                          "in_pool": True, "updated_at": now}},
                upsert=True)
        self.pool.update_many({"_id": {"$nin": ids}}, {"$set": {"in_pool": False}})

    # -- reads -------------------------------------------------------------
    def get_proxy(self, proxy_id: str) -> Optional[dict]:
        return self.pool.find_one({"_id": proxy_id})

    def list_proxies(self) -> list:
        return list(self.pool.find({"in_pool": True}))

    def get_assignment(self, project_id: str) -> Optional[dict]:
        return self.assignments.find_one({"_id": project_id})

    # -- capacity (atomic) -------------------------------------------------
    def reserve_slot(self, proxy_id: str, cap: Optional[int]) -> bool:
        """Atomically take one project slot. ``cap=None`` ignores the cap (PROXY_ON_EXHAUSTED=overflow)."""
        flt = {"_id": proxy_id, "in_pool": True, "state": {"$ne": ProxyState.DISABLED}}
        if cap is not None:
            flt["current_projects"] = {"$lt": cap}
        return self.pool.find_one_and_update(flt, {"$inc": {"current_projects": 1}}) is not None

    def release_slot(self, proxy_id: str) -> None:
        self.pool.update_one({"_id": proxy_id, "current_projects": {"$gt": 0}}, {"$inc": {"current_projects": -1}})

    # -- assignments (atomic) ----------------------------------------------
    def insert_assignment(self, project_id: str, proxy_id: str, now: datetime) -> bool:
        try:
            self.assignments.insert_one({
                "_id": project_id, "proxy_id": proxy_id, "assigned_at": now, "last_used_at": now,
                "rotation_count": 0, "rotated_at": None, "rotation_reason": None, "history": []})
            return True
        except DuplicateKeyError:
            return False

    def move_assignment(self, project_id: str, old_proxy_id: str, new_proxy_id: str, reason: str,
                        now: datetime) -> bool:
        """Compare-and-swap: only succeeds if the project is still on ``old_proxy_id``."""
        return self.assignments.find_one_and_update(
            {"_id": project_id, "proxy_id": old_proxy_id},
            {"$set": {"proxy_id": new_proxy_id, "rotated_at": now, "rotation_reason": reason, "last_used_at": now},
             "$inc": {"rotation_count": 1},
             "$push": {"history": {"$each": [{"proxy_id": old_proxy_id, "until": now, "reason": reason}],
                                   "$slice": -_HISTORY_LIMIT}}}) is not None

    def touch_assignment(self, project_id: str, now: datetime) -> None:
        self.assignments.update_one({"_id": project_id}, {"$set": {"last_used_at": now}})

    def delete_assignment(self, project_id: str) -> Optional[dict]:
        return self.assignments.find_one_and_delete({"_id": project_id})

    def release_stale(self, cutoff: datetime) -> int:
        """Free assignments idle since before ``cutoff`` (returns capacity to the pool)."""
        released = 0
        for doc in list(self.assignments.find({"last_used_at": {"$lt": cutoff}}, {"_id": 1})):
            gone = self.assignments.find_one_and_delete({"_id": doc["_id"], "last_used_at": {"$lt": cutoff}})
            if gone:
                self.release_slot(gone["proxy_id"])
                released += 1
        return released

    def reconcile_counts(self) -> None:
        """Recompute ``current_projects`` from the assignments (repairs a slot leaked by a crashed worker)."""
        for doc in self.pool.find({}, {"_id": 1}):
            n = self.assignments.count_documents({"proxy_id": doc["_id"]})
            self.pool.update_one({"_id": doc["_id"]}, {"$set": {"current_projects": n}})

    # -- health ------------------------------------------------------------
    def add_successes(self, proxy_id: str, n: int, now: datetime) -> None:
        self.pool.update_one({"_id": proxy_id}, {"$inc": {"success_count": n}, "$set": {"last_success_at": now}})

    def reset_health(self, proxy_id: str) -> None:
        self.pool.update_one({"_id": proxy_id, "state": {"$in": [ProxyState.DEGRADED, ProxyState.QUARANTINED]}},
                             {"$set": {"state": ProxyState.HEALTHY, "quarantined_until": None}})
        self.pool.update_one({"_id": proxy_id},
                             {"$set": {"consecutive_failures": 0, "block_signals": 0, "block_hosts": []}})

    def record_fault(self, proxy_id: str, now: datetime) -> Optional[dict]:
        return self.pool.find_one_and_update(
            {"_id": proxy_id},
            {"$inc": {"failure_count": 1, "consecutive_failures": 1},
             "$set": {"last_failure_at": now, "last_failure_kind": "fault"}},
            return_document=ReturnDocument.AFTER)

    def record_block(self, proxy_id: str, host: str, now: datetime) -> Optional[dict]:
        return self.pool.find_one_and_update(
            {"_id": proxy_id},
            {"$inc": {"block_count": 1, "block_signals": 1},
             "$addToSet": {"block_hosts": host_key(host)},
             "$set": {"last_failure_at": now, "last_failure_kind": "block"}},
            return_document=ReturnDocument.AFTER)

    def clear_block_counters(self, proxy_id: str) -> None:
        self.pool.update_one({"_id": proxy_id}, {"$set": {"block_signals": 0, "block_hosts": []}})

    def mark_degraded(self, proxy_id: str) -> None:
        self.pool.update_one({"_id": proxy_id, "state": ProxyState.HEALTHY}, {"$set": {"state": ProxyState.DEGRADED}})

    def quarantine(self, proxy_id: str, until: datetime, now: datetime, reason: str) -> None:
        self.pool.update_one(
            {"_id": proxy_id, "state": {"$ne": ProxyState.DISABLED}},
            {"$set": {"state": ProxyState.QUARANTINED, "quarantined_until": until, "quarantined_at": now,
                      "quarantine_reason": reason},
             "$inc": {"quarantine_count": 1}})
