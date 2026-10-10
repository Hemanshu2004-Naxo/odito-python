"""
Tests for the proxy layer's decision-making: assignment, stickiness, capacity,
health, rotation, concurrency, restart survival, secrets.

No network and no real MongoDB: state lives in ``mongomock``. Each collection
operation is wrapped in one lock so it is atomic (that is exactly MongoDB's
single-document guarantee) while threads still interleave BETWEEN operations,
so the concurrency tests exercise the real reserve -> claim race windows.

Run from python_workers/:
    python -m unittest scraper.shared.proxy.test_proxy_manager -v
"""

import io
import random
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from unittest import mock

try:
    import mongomock
except ImportError:  # pragma: no cover
    mongomock = None

from scraper.shared.proxy import config as pconfig
from scraper.shared.proxy.classify import classify_exception, classify_status, looks_like_block_interstitial
from scraper.shared.proxy.manager import ProxyManager, ProxyUnavailableError
from scraper.shared.proxy.models import Outcome, ProxyEndpoint, ProxyState
from scraper.shared.proxy.scope import current_project_id, map_in_scope, project_scope, submit_in_scope
from scraper.shared.proxy.store import MongoProxyStore


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 1, 1, 12, 0, 0)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class _LockedCollection:
    def __init__(self, col, lock):
        self._col, self._lock = col, lock

    def __getattr__(self, name):
        attr = getattr(self._col, name)
        if not callable(attr):
            return attr

        def locked(*a, **k):
            time.sleep(random.random() * 0.0008)  # jitter BETWEEN operations: forces real interleavings
            with self._lock:                      # ...while each single operation stays atomic (like MongoDB)
                return attr(*a, **k)
        return locked


class _LockedDb:
    def __init__(self, db):
        self._db, self._lock = db, threading.RLock()

    def __getitem__(self, name):
        return _LockedCollection(self._db[name], self._lock)


def pool(n, max_projects=2):
    return tuple(ProxyEndpoint(id=f"p{i}", scheme="http", host=f"10.0.0.{i}", port=8000 + i,
                               username=f"user{i}", password=f"secret-pass-{i}", max_projects=max_projects)
                 for i in range(1, n + 1))


def settings(n=3, max_projects=2, **kw):
    base = dict(enabled=True, pool=pool(n, max_projects), max_projects=max_projects, cache_ttl_seconds=0.0,
                failure_threshold=3, block_threshold=3, block_min_hosts=2, quarantine_seconds=600,
                project_rotation_cooldown_seconds=0, assignment_ttl_days=30)
    base.update(kw)
    return pconfig.ProxySettings(**base)


@unittest.skipIf(mongomock is None, "mongomock not installed (pip install mongomock)")
class ManagerTestBase(unittest.TestCase):
    def setUp(self):
        self.db = _LockedDb(mongomock.MongoClient().odito_test)
        self.clock = FakeClock()
        self._out = io.StringIO()
        r = redirect_stdout(self._out)
        r.__enter__()
        self.addCleanup(r.__exit__, None, None, None)

    def manager(self, **kw):
        s = kw.pop("settings", None) or settings(**kw)
        return ProxyManager(s, store=MongoProxyStore(self.db), clock=self.clock)

    def doc(self, proxy_id):
        return self.db["proxy_pool"].find_one({"_id": proxy_id})

    def load(self, proxy_id):
        return self.doc(proxy_id)["current_projects"]


# ---------------------------------------------------------------------------
# 1-4, 10: assignment, stickiness, capacity, restart
# ---------------------------------------------------------------------------
class AssignmentTests(ManagerTestBase):

    def test_1_disabled_means_direct_and_touches_nothing(self):
        def boom():
            raise AssertionError("store must not be touched when proxies are disabled")
        m = ProxyManager(pconfig.ProxySettings(enabled=False), store_factory=boom)
        self.assertIsNone(m.get_proxy("proj-a"))
        with project_scope("proj-a"):
            self.assertIsNone(m.get_proxy())
        m.report_success("p1")
        m.report_failure("p1", Outcome.PROXY_FAULT)

    def test_2_project_gets_first_proxy(self):
        m = self.manager()
        proxy = m.get_proxy("proj-a")
        self.assertEqual(proxy.id, "p1")
        self.assertEqual(self.db["proxy_assignments"].find_one({"_id": "proj-a"})["proxy_id"], "p1")
        self.assertEqual(self.load("p1"), 1)

    def test_3_same_project_keeps_same_proxy(self):
        m = self.manager()
        first = m.get_proxy("proj-a")
        for _ in range(20):
            self.assertEqual(m.get_proxy("proj-a").id, first.id)
        self.assertEqual(self.load(first.id), 1)  # no double counting

    def test_4_full_proxy_is_skipped_pack_strategy(self):
        m = self.manager(n=3, max_projects=2)
        got = [m.get_proxy(f"proj-{i}").id for i in range(1, 6)]
        self.assertEqual(got, ["p1", "p1", "p2", "p2", "p3"])  # fill one, then the next
        self.assertEqual([self.load(p) for p in ("p1", "p2", "p3")], [2, 2, 1])

    def test_4b_spread_strategy_balances(self):
        m = self.manager(n=3, max_projects=5, strategy="spread")
        got = [m.get_proxy(f"proj-{i}").id for i in range(1, 7)]
        self.assertEqual(sorted(got), ["p1", "p1", "p2", "p2", "p3", "p3"])

    def test_capacity_is_configuration_not_a_constant(self):
        for cap in (1, 3, 30):
            with self.subTest(cap=cap):
                self.db = _LockedDb(mongomock.MongoClient().odito_cap)
                m = self.manager(n=2, max_projects=cap)
                ids = [m.get_proxy(f"p-{i}").id for i in range(cap + 1)]
                self.assertEqual(ids.count("p1"), cap)
                self.assertEqual(ids[-1], "p2")

    def test_per_proxy_capacity_override(self):
        p = (ProxyEndpoint("big", "http", "h", 1, max_projects=3), ProxyEndpoint("small", "http", "h", 2, max_projects=1))
        m = self.manager(settings=settings(max_projects=25, pool=p))
        got = [m.get_proxy(f"x{i}").id for i in range(4)]
        self.assertEqual(sorted(got), ["big", "big", "big", "small"])
        self.assertIsNone(m.get_proxy("x-extra"))  # 3 + 1 slots, all taken

    def test_10_assignment_survives_worker_restart(self):
        m1 = self.manager()
        before = {f"proj-{i}": m1.get_proxy(f"proj-{i}").id for i in range(1, 5)}
        m2 = self.manager()  # a brand-new process: empty caches, same MongoDB
        after = {p: m2.get_proxy(p).id for p in before}
        self.assertEqual(before, after)
        self.assertEqual([self.load(p) for p in ("p1", "p2", "p3")], [2, 2, 0])  # restart did not re-count

    def test_new_workers_see_each_others_capacity(self):
        a, b = self.manager(n=2, max_projects=2), self.manager(n=2, max_projects=2)
        got = [a.get_proxy("w1-a").id, b.get_proxy("w2-a").id, a.get_proxy("w1-b").id, b.get_proxy("w2-b").id]
        self.assertEqual(sorted(got), ["p1", "p1", "p2", "p2"])

    def test_release_frees_the_slot(self):
        m = self.manager(n=1, max_projects=1)
        self.assertEqual(m.get_proxy("a").id, "p1")
        self.assertTrue(m.release_proxy("a"))
        self.assertEqual(self.load("p1"), 0)
        self.assertEqual(m.get_proxy("b").id, "p1")

    def test_ambient_scope_is_used_when_no_project_given(self):
        m = self.manager()
        with project_scope("proj-scope"):
            self.assertEqual(m.get_proxy().id, "p1")
        self.assertEqual(self.db["proxy_assignments"].find_one({"_id": "proj-scope"})["proxy_id"], "p1")

    def test_no_project_means_direct_and_is_counted(self):
        m = self.manager()
        self.assertIsNone(m.get_proxy())
        self.assertEqual(m.stats["unscoped_requests"], 1)


# ---------------------------------------------------------------------------
# 5-8: health, quarantine, rotation, classification
# ---------------------------------------------------------------------------
class HealthTests(ManagerTestBase):

    def test_5_failure_threshold_quarantines(self):
        m = self.manager(failure_threshold=3)
        p = m.get_proxy("proj-a")
        m.report_failure(p, Outcome.PROXY_FAULT)
        self.assertEqual(self.doc("p1")["state"], ProxyState.DEGRADED)
        m.report_failure(p, Outcome.PROXY_FAULT)
        self.assertEqual(self.doc("p1")["state"], ProxyState.DEGRADED)
        m.report_failure(p, Outcome.PROXY_FAULT)
        d = self.doc("p1")
        self.assertEqual(d["state"], ProxyState.QUARANTINED)
        self.assertEqual(d["quarantined_until"], self.clock.now + timedelta(seconds=600))

    def test_5b_success_in_between_resets_the_streak(self):
        m = self.manager(failure_threshold=3)
        p = m.get_proxy("proj-a")
        m.report_failure(p, Outcome.PROXY_FAULT)
        m.report_failure(p, Outcome.PROXY_FAULT)
        m.report_success(p)
        d = self.doc("p1")
        self.assertEqual((d["state"], d["consecutive_failures"]), (ProxyState.HEALTHY, 0))
        m.report_failure(p, Outcome.PROXY_FAULT)
        self.assertEqual(self.doc("p1")["state"], ProxyState.DEGRADED)  # not quarantined: streak restarted

    def test_6_project_on_quarantined_proxy_moves_to_healthy_one(self):
        m = self.manager(n=3, max_projects=5)
        self.assertEqual(m.get_proxy("proj-a").id, "p1")
        m.quarantine_proxy("p1")
        moved = m.get_proxy("proj-a")
        self.assertEqual(moved.id, "p2")
        self.assertEqual((self.load("p1"), self.load("p2")), (0, 1))
        self.assertEqual(m.get_proxy("proj-a").id, "p2")  # and stays there (sticky again)
        a = self.db["proxy_assignments"].find_one({"_id": "proj-a"})
        self.assertEqual((a["rotation_count"], a["history"][0]["proxy_id"]), (1, "p1"))

    def test_6b_quarantined_proxy_gets_no_new_projects(self):
        m = self.manager(n=2, max_projects=5)
        m.quarantine_proxy("p1")
        self.assertEqual(m.get_proxy("x").id, "p2")

    def test_6c_half_open_after_quarantine_expires(self):
        m = self.manager(n=1, max_projects=5, on_exhausted="direct")
        p = m.get_proxy("proj-a")
        m.quarantine_proxy("p1", seconds=60)
        self.assertIsNone(m.get_proxy("proj-a"))           # only proxy is quarantined -> direct (policy)
        self.clock.advance(61)
        m._no_proxy_until.clear()
        self.assertEqual(m.get_proxy("proj-a").id, "p1")   # same proxy again: assignment was never lost
        m.report_failure(p, Outcome.PROXY_FAULT)           # still has its failure streak -> one failure re-quarantines
        self.assertEqual(self.doc("p1")["state"], ProxyState.QUARANTINED)
        self.clock.advance(61)
        m.report_success(p)
        self.assertEqual(self.doc("p1")["state"], ProxyState.HEALTHY)

    def test_disabled_proxy_is_never_used_and_projects_move_off(self):
        m = self.manager(n=2, max_projects=5)
        m.get_proxy("a")
        self.db["proxy_pool"].update_one({"_id": "p1"}, {"$set": {"state": ProxyState.DISABLED}})
        self.assertEqual(m.get_proxy("a").id, "p2")
        self.assertEqual(m.get_proxy("b").id, "p2")

    def test_proxy_removed_from_env_pool_moves_projects(self):
        m1 = self.manager(n=2, max_projects=5)
        m1.get_proxy("a")
        m2 = self.manager(settings=settings(n=2, max_projects=5, pool=pool(2, 5)[1:]))  # p1 no longer configured
        self.assertEqual(m2.get_proxy("a").id, "p2")

    def test_7_target_404_410_do_not_hurt_the_proxy(self):
        m = self.manager()
        p = m.get_proxy("proj-a")
        for status in (404, 410, 401, 500, 301):
            outcome = classify_status(status)
            self.assertEqual(outcome, Outcome.SUCCESS, status)
            m.report_success(p)
            m.report_failure(p, outcome)  # even if a caller passed it through, SUCCESS is ignored
        d = self.doc("p1")
        self.assertEqual((d["state"], d["consecutive_failures"], d["failure_count"], d["block_count"]),
                         (ProxyState.HEALTHY, 0, 0, 0))

    def test_8_repeated_429_403_across_hosts_quarantine_the_proxy(self):
        m = self.manager(block_threshold=3, block_min_hosts=2)
        p = m.get_proxy("proj-a")
        m.report_failure(p, Outcome.BLOCK_SIGNAL, host="site-a.com")
        m.report_failure(p, Outcome.BLOCK_SIGNAL, host="site-b.com")
        self.assertEqual(self.doc("p1")["state"], ProxyState.HEALTHY)  # below threshold: only recorded
        m.report_failure(p, Outcome.BLOCK_SIGNAL, host="site-a.com")
        self.assertEqual(self.doc("p1")["state"], ProxyState.QUARANTINED)

    def test_8b_blocks_from_a_single_site_move_the_project_not_the_proxy(self):
        m = self.manager(n=2, max_projects=5, block_threshold=3, block_min_hosts=2)
        p = m.get_proxy("proj-a")
        for _ in range(3):
            m.report_failure(p, Outcome.BLOCK_SIGNAL, project_id="proj-a", host="hostile-waf.com")
        self.assertEqual(self.doc("p1")["state"], ProxyState.HEALTHY)       # others on p1 are unaffected
        self.assertEqual(m.get_proxy("proj-a").id, "p2")                    # but this project got a new IP
        self.assertEqual(self.doc("p1")["block_signals"], 0)

    def test_8c_success_resets_block_streak(self):
        m = self.manager(block_threshold=3, block_min_hosts=1)
        p = m.get_proxy("proj-a")
        m.report_failure(p, Outcome.BLOCK_SIGNAL, host="a.com")
        m.report_failure(p, Outcome.BLOCK_SIGNAL, host="a.com")
        m.report_success(p)
        m.report_failure(p, Outcome.BLOCK_SIGNAL, host="a.com")
        self.assertEqual(self.doc("p1")["state"], ProxyState.HEALTHY)

    def test_block_driven_rotation_respects_cooldown(self):
        m = self.manager(n=3, max_projects=5, block_threshold=1, block_min_hosts=2, project_rotation_cooldown_seconds=3600)
        p = m.get_proxy("proj-a")
        m.report_failure(p, Outcome.BLOCK_SIGNAL, project_id="proj-a", host="x.com")
        first = m.get_proxy("proj-a").id
        self.assertNotEqual(first, "p1")
        m.report_failure(first, Outcome.BLOCK_SIGNAL, project_id="proj-a", host="x.com")
        self.assertEqual(m.get_proxy("proj-a").id, first)  # within cooldown: no ping-pong
        self.clock.advance(3601)
        m.report_failure(first, Outcome.BLOCK_SIGNAL, project_id="proj-a", host="x.com")
        self.assertNotEqual(m.get_proxy("proj-a").id, first)

    def test_classification_is_conservative(self):
        import requests
        self.assertEqual(classify_status(200), Outcome.SUCCESS)
        self.assertEqual(classify_status(404), Outcome.SUCCESS)
        self.assertEqual(classify_status(429), Outcome.BLOCK_SIGNAL)
        self.assertEqual(classify_status(403), Outcome.BLOCK_SIGNAL)
        self.assertEqual(classify_status(407), Outcome.PROXY_FAULT)
        self.assertEqual(classify_status(502), Outcome.NEUTRAL)   # proxy gateway OR origin: no verdict
        self.assertEqual(classify_status(503), Outcome.NEUTRAL)
        self.assertEqual(classify_status(200, "<html><title>Just a moment...</title>challenge-platform</html>"),
                         Outcome.BLOCK_SIGNAL)
        big = "<html>" + "x" * 30000 + "checking your browser before accessing</html>"
        self.assertEqual(classify_status(200, big), Outcome.SUCCESS)  # real, large page that merely mentions it
        self.assertFalse(looks_like_block_interstitial("<html>contact us. protected by reCAPTCHA</html>", 200))
        E = requests.exceptions
        self.assertEqual(classify_exception(E.ProxyError("Unable to connect to proxy")), Outcome.PROXY_FAULT)
        self.assertEqual(classify_exception(E.ProxyError("Tunnel connection failed: 502 Bad Gateway")), Outcome.NEUTRAL)
        self.assertEqual(classify_exception(E.ConnectTimeout("connect timed out")), Outcome.PROXY_FAULT)
        self.assertEqual(classify_exception(E.ReadTimeout("read timed out")), Outcome.NEUTRAL)
        self.assertEqual(classify_exception(E.SSLError("bad cert")), Outcome.NEUTRAL)
        self.assertEqual(classify_exception(E.ConnectionError("getaddrinfo failed")), Outcome.NEUTRAL)
        self.assertEqual(classify_exception(RuntimeError("Playwright error: net::ERR_PROXY_CONNECTION_FAILED")),
                         Outcome.PROXY_FAULT)
        self.assertEqual(classify_exception(RuntimeError("Playwright error: net::ERR_NAME_NOT_RESOLVED")), Outcome.NEUTRAL)


# ---------------------------------------------------------------------------
# exhaustion policy / reclaim
# ---------------------------------------------------------------------------
class ExhaustionTests(ManagerTestBase):

    def test_direct_policy_when_everything_is_full(self):
        m = self.manager(n=1, max_projects=1, on_exhausted="direct")
        m.get_proxy("a")
        self.assertIsNone(m.get_proxy("b"))
        self.assertEqual(self.load("p1"), 1)  # capacity respected
        self.assertGreaterEqual(m.stats["exhausted"], 1)

    def test_fail_policy_raises(self):
        m = self.manager(n=1, max_projects=1, on_exhausted="fail")
        m.get_proxy("a")
        with self.assertRaises(ProxyUnavailableError):
            m.get_proxy("b")

    def test_overflow_policy_uses_least_loaded_ignoring_cap(self):
        m = self.manager(n=2, max_projects=1, on_exhausted="overflow")
        ids = [m.get_proxy(f"x{i}").id for i in range(4)]
        self.assertEqual(sorted(ids), ["p1", "p1", "p2", "p2"])

    def test_full_pool_is_not_requeried_on_every_request(self):
        m = self.manager(n=1, max_projects=1)
        m.get_proxy("a")
        m.settings = settings(n=1, max_projects=1, cache_ttl_seconds=30.0)
        m.get_proxy("b")
        with mock.patch.object(m._store, "list_proxies", side_effect=AssertionError("re-queried")):
            for _ in range(50):
                m.get_proxy("b")

    def test_stale_assignments_are_released_when_pool_is_full(self):
        m = self.manager(n=1, max_projects=1, assignment_ttl_days=30)
        m.get_proxy("old-project")
        self.clock.advance(31 * 86400)
        self.assertEqual(m.get_proxy("new-project").id, "p1")
        self.assertIsNone(self.db["proxy_assignments"].find_one({"_id": "old-project"}))
        self.assertEqual(self.load("p1"), 1)

    def test_leaked_slot_is_repaired_by_reconcile(self):
        m = self.manager(n=1, max_projects=1)
        self.db["proxy_pool"].update_one({"_id": "p1"}, {"$set": {"current_projects": 0}})  # ensure doc exists
        m.get_proxy("a")
        self.db["proxy_pool"].update_one({"_id": "p1"}, {"$inc": {"current_projects": 1}})  # simulate crash-leaked slot
        self.db["proxy_assignments"].delete_one({"_id": "a"})
        self.assertEqual(m.get_proxy("b").id, "p1")  # counter said 2/1; reconcile repaired it to 0 -> assigned


# ---------------------------------------------------------------------------
# 9: concurrency
# ---------------------------------------------------------------------------
class ConcurrencyTests(ManagerTestBase):

    def _run(self, fn, threads):
        errors = []

        def wrap(i):
            try:
                fn(i)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        ts = [threading.Thread(target=wrap, args=(i,)) for i in range(threads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(60)
        self.assertEqual(errors, [])

    def test_9_capacity_never_exceeded_under_contention(self):
        managers = [self.manager(n=10, max_projects=5, on_exhausted="direct") for _ in range(4)]  # 4 "workers", 50 slots for 40 projects
        results = {}

        def work(i):
            m = managers[i % 4]
            for j in range(30):
                project = f"proj-{(i * 7 + j) % 40}"  # 40 projects hammered by 16 threads, heavy overlap
                p = m.get_proxy(project)
                results.setdefault(project, set()).add(p.id if p else None)

        self._run(work, 16)
        counts = {d["_id"]: d["current_projects"] for d in self.db["proxy_pool"].find()}
        assignments = list(self.db["proxy_assignments"].find())
        self.assertEqual(len(assignments), 40)
        for pid, n in counts.items():
            self.assertLessEqual(n, 5, f"{pid} exceeded capacity: {n}")
            self.assertEqual(n, sum(1 for a in assignments if a["proxy_id"] == pid))  # counters == truth
        self.assertTrue(all(len(v) == 1 for v in results.values()), "a project saw more than one proxy")

    def test_9b_last_slot_race_has_exactly_one_winner(self):
        for round_ in range(20):
            self.db = _LockedDb(mongomock.MongoClient().odito_race)
            ms = [self.manager(n=1, max_projects=1, on_exhausted="direct") for _ in range(8)]
            winners = []

            def work(i):
                p = ms[i].get_proxy(f"racer-{i}")
                if p:
                    winners.append(i)
            self._run(work, 8)
            self.assertEqual(len(winners), 1, f"round {round_}: {winners}")
            self.assertEqual(self.load("p1"), 1)

    def test_9c_concurrent_rotation_of_one_project_moves_it_once(self):
        m_a, m_b = self.manager(n=4, max_projects=10), self.manager(n=4, max_projects=10)
        m_a.get_proxy("proj")
        m_a.quarantine_proxy("p1")
        seen = set()

        def work(i):
            seen.add((m_a if i % 2 else m_b).get_proxy("proj").id)
        self._run(work, 12)
        assignments = list(self.db["proxy_assignments"].find({"_id": "proj"}))
        self.assertEqual(len(assignments), 1)
        final = assignments[0]["proxy_id"]
        self.assertNotEqual(final, "p1")
        total = sum(d["current_projects"] for d in self.db["proxy_pool"].find())
        self.assertEqual(total, 1)  # exactly one slot held across the whole pool: no leaks, no double counting


# ---------------------------------------------------------------------------
# scope propagation
# ---------------------------------------------------------------------------
class ScopeTests(unittest.TestCase):

    def test_scope_is_isolated_and_reset(self):
        self.assertIsNone(current_project_id())
        with project_scope("A"):
            self.assertEqual(current_project_id(), "A")
            with project_scope("B"):
                self.assertEqual(current_project_id(), "B")
            self.assertEqual(current_project_id(), "A")
        self.assertIsNone(current_project_id())

    def test_pool_threads_need_submit_in_scope(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(2) as ex:
            with project_scope("A"):
                plain = ex.submit(current_project_id).result()
                scoped = submit_in_scope(ex, current_project_id).result()
                mapped = list(map_in_scope(ex, lambda _: current_project_id(), range(4)))
            after = ex.submit(current_project_id).result()
        self.assertIsNone(plain)            # not inherited: an omission shows up as "direct", not "wrong project"
        self.assertEqual(scoped, "A")
        self.assertEqual(mapped, ["A"] * 4)
        self.assertIsNone(after)            # a pool thread does not keep the previous job's project

    def test_concurrent_projects_do_not_bleed(self):
        from concurrent.futures import ThreadPoolExecutor
        seen = {}

        def job(name):
            with project_scope(name):
                with ThreadPoolExecutor(3) as ex:
                    seen[name] = {submit_in_scope(ex, current_project_id).result() for _ in range(20)}
        ts = [threading.Thread(target=job, args=(f"P{i}",)) for i in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(seen, {f"P{i}": {f"P{i}"} for i in range(6)})


# ---------------------------------------------------------------------------
# config + secrets
# ---------------------------------------------------------------------------
class ConfigAndSecretsTests(unittest.TestCase):
    KEY = "ab" * 32

    def test_disabled_by_default(self):
        self.assertFalse(pconfig.load_settings({}).enabled)
        self.assertFalse(pconfig.load_settings({"PROXY_ENABLED": "0", "PROXY_POOL": "http://u:p@h:1"}).enabled)

    def test_url_pool_json_pool_and_single_proxy_forms(self):
        s = pconfig.load_settings({"PROXY_ENABLED": "1", "PROXY_MAX_PROJECTS": "30",
                                   "PROXY_POOL": "http://u1:p%40ss@h1.example:8080,\nhttp://u2:p2@h2.example:8081"})
        self.assertEqual([(e.host, e.port, e.username, e.password, e.max_projects) for e in s.pool],
                         [("h1.example", 8080, "u1", "p@ss", 30), ("h2.example", 8081, "u2", "p2", 30)])
        j = pconfig.load_settings({"PROXY_ENABLED": "1", "PROXY_POOL":
                                   '[{"id":"dc-1","host":"h","port":1,"username":"u","password":"p","max_projects":7}]'})
        self.assertEqual((j.pool[0].id, j.pool[0].max_projects), ("dc-1", 7))
        one = pconfig.load_settings({"PROXY_ENABLED": "1", "PROXY_HOST": "h", "PROXY_PORT": "9", "PROXY_USERNAME": "u",
                                     "PROXY_PASSWORD": "p"})
        self.assertEqual(len(one.pool), 1)

    def test_ids_are_stable_across_reordering(self):
        a = pconfig.load_settings({"PROXY_ENABLED": "1", "PROXY_POOL": "http://u:p@h1:1,http://u:p@h2:2"}).pool
        b = pconfig.load_settings({"PROXY_ENABLED": "1", "PROXY_POOL": "http://u:p@h2:2,http://u:p@h1:1"}).pool
        self.assertEqual({e.id for e in a}, {e.id for e in b})

    def test_invalid_config_fails_loudly_without_echoing_secrets(self):
        for bad in ({"PROXY_ENABLED": "1", "PROXY_POOL": "http://user:SECRETPW@hostonly"},
                    {"PROXY_ENABLED": "1", "PROXY_POOL": "[not json SECRETPW"},
                    {"PROXY_ENABLED": "1", "PROXY_STRATEGY": "bogus"},
                    {"PROXY_ENABLED": "1", "PROXY_POOL": "http://u:p@h:1,http://u:p@h:1"}):
            with self.subTest(bad=bad):
                with self.assertRaises(pconfig.ProxyConfigError) as ctx:
                    pconfig.load_settings(bad)
                self.assertNotIn("SECRETPW", str(ctx.exception))

    def test_encrypted_password_roundtrip_and_node_format(self):
        env = {"PROXY_CREDENTIAL_ENCRYPTION_KEY": self.KEY}
        enc = pconfig.encrypt_credential("s3cret!", env)
        self.assertTrue(enc.startswith("enc:v1:"))
        self.assertEqual(len(enc.split(":")), 5)  # enc:v1:iv:tag:data - same layout as the Node backend
        self.assertNotIn("s3cret", enc)
        self.assertEqual(pconfig.decrypt_credential(enc, env), "s3cret!")
        s = pconfig.load_settings({**env, "PROXY_ENABLED": "1",
                                   "PROXY_POOL": '[{"host":"h","port":1,"username":"u","password":"%s"}]' % enc})
        self.assertEqual(s.pool[0].password, "s3cret!")
        with self.assertRaises(pconfig.ProxyConfigError) as ctx:
            pconfig.decrypt_credential(enc, {"PROXY_CREDENTIAL_ENCRYPTION_KEY": "cd" * 32})
        self.assertNotIn(enc, str(ctx.exception))

    def test_endpoint_never_reveals_credentials_in_repr_or_str(self):
        e = ProxyEndpoint("proxy_1", "http", "h", 8080, "theuser", "thepassword")
        for text in (repr(e), str(e), f"{e}", "%s" % e, repr([e]), repr({"p": e})):
            self.assertNotIn("thepassword", text)
            self.assertNotIn("theuser", text)
        self.assertIn("proxy_1", repr(e))
        self.assertNotIn("thepassword", e.server)
        self.assertIn("thepassword", e.url_with_auth())  # only the explicit builder exposes it

    @unittest.skipIf(mongomock is None, "mongomock not installed")
    def test_nothing_secret_is_written_to_mongodb_or_logs(self):
        db = _LockedDb(mongomock.MongoClient().odito_secrets)
        out = io.StringIO()
        with redirect_stdout(out):
            m = ProxyManager(settings(), store=MongoProxyStore(db), clock=FakeClock())
            p = m.get_proxy("proj-a")
            m.report_failure(p, Outcome.PROXY_FAULT)
            m.quarantine_proxy(p)
            m.snapshot()
        dump = repr(list(db["proxy_pool"].find())) + repr(list(db["proxy_assignments"].find())) + out.getvalue()
        for secret in ("secret-pass-1", "user1"):
            self.assertNotIn(secret, dump)
        self.assertIn("proxy_id=p1", out.getvalue())


if __name__ == "__main__":
    unittest.main()
