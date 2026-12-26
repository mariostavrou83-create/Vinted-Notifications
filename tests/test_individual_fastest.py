"""Bounded exact-search polling with full coverage and adaptive 429 recovery."""

import os
import unittest
from collections import defaultdict
from concurrent.futures import Future
from contextlib import closing
from queue import Queue
from unittest.mock import Mock, patch

import requests

import polling
import resource_controls
import search_settings
from test_search_controls import DatabaseFixture


class FastestIndividualTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, MSJ_INDIVIDUAL_SEARCHES="1"))
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("DELETE FROM queries WHERE id>40")
        resource_controls.save_rate("0", interval=1)
        self.budget = polling.RequestBudget()
        self.now = 100.0
        self.starts = []
        self.inflight = {}
        self.enterContext(patch.object(polling, "budget", self.budget))
        self.enterContext(patch.object(polling.time, "monotonic", lambda: self.now))
        self.enterContext(patch.object(polling.time, "time", lambda: 1700000000 + self.now))
        self.enterContext(patch.object(polling, "ThreadPoolExecutor", return_value=Mock(submit=self.submit)))
        self.worker = polling.Poller(Queue())

    def submit(self, fetch, query, count):
        self.assertEqual(self.budget.remaining(), 0)
        self.assertNotIn(query[0], self.inflight)
        self.assertLess(len(self.inflight), 2)
        self.starts.append((self.now, query[0]))
        future = Future()
        future.set_running_or_notify_cancel()
        self.inflight[query[0]] = (self.now, future)
        return future

    def tick(self, at):
        self.now = at
        for key, (started, future) in list(self.inflight.items()):
            if self.now - started >= .08:
                del self.inflight[key]
                self.budget.server_success(started)
                future.set_result(polling.FetchedPage([], started, self.now))
        self.worker.tick()

    def advance(self, duration):
        end = self.now + duration
        while self.now < end:
            self.tick(min(end, self.now + .05))

    def test_forty_searches_have_full_coverage_without_burst_or_extra_workers(self):
        self.tick(self.now)
        self.advance(65)
        by_key = defaultdict(list)
        for at, key in self.starts:
            by_key[key].append(at)
        self.assertEqual(set(by_key), set(range(1, 41)))
        self.assertEqual(self.worker.workers, 2)
        self.assertEqual(self.worker.coalesced, 0)
        for stamps in by_key.values():
            self.assertGreaterEqual(len(stamps), 3)
            self.assertTrue(all(20 <= b - a <= 22.1 for a, b in zip(stamps, stamps[1:])))
        self.assertTrue(all(b[0] - a[0] >= .5 - 1e-8 for a, b in zip(self.starts, self.starts[1:])))
        self.assertEqual(resource_controls.summary()["cycle"], 20)

    def test_429_honors_full_hold_then_keeps_reduced_capacity(self):
        self.tick(self.now)
        self.advance(4)
        while not self.inflight:
            self.tick(self.now + .05)
        key = self.starts[-1][1]
        _, future = self.inflight.pop(key)
        self.budget.pause(82, rate_limited=True)
        deadline = self.now + 82
        response = requests.Response()
        response.status_code = 429
        future.set_exception(requests.HTTPError(response=response))
        self.worker.tick()
        before = len(self.starts)
        # Multiple overlapping refusals reduce the rate only once.
        self.budget.pause(81, rate_limited=True)
        self.assertEqual(self.budget.rate_percent, 50)
        self.tick(deadline - .001)
        self.assertEqual(len(self.starts), before)
        self.tick(deadline)
        self.assertEqual(len(self.starts), before + 1)
        self.advance(45)
        resumed = self.starts[before:]
        self.assertEqual({key for _, key in resumed[:40]}, set(range(1, 41)))
        self.assertTrue(all(b[0] - a[0] >= 1 - 1e-8 for a, b in zip(resumed, resumed[1:])))
        self.assertEqual(self.budget.rate_percent, 50)

    def test_restart_preserves_exact_retry_after_and_reduced_capacity(self):
        self.budget.pause(149, rate_limited=True)
        polling._write_health([(1, 1, None, polling.time.time(), .2, None, "HTTP 429")])
        self.now += 20
        restarted = polling.RequestBudget()
        restarted.restore_auth_backoff()
        self.assertAlmostEqual(restarted.remaining(), 129)
        self.assertEqual(restarted.rate_percent, 50)
        self.assertEqual(restarted.dispatch_rate(2, self.now), 1)
        self.now += 129
        self.assertEqual(restarted.remaining(), 0)
        self.assertEqual(restarted.rate_percent, 50)

    def test_short_retry_after_is_not_replaced_by_a_minute_on_restart(self):
        self.budget.pause(7, rate_limited=True)
        polling._write_health([(1, 1, None, polling.time.time(), .2, None, "HTTP 429")])
        self.now += 2
        restarted = polling.RequestBudget()
        restarted.restore_auth_backoff()
        self.assertAlmostEqual(restarted.remaining(), 5)

    def test_upgrade_restores_unpersisted_legacy_429_wait(self):
        search_settings.record_health(1, polling.time.time() - 20, 3, None, "HTTP 429")
        restarted = polling.RequestBudget()
        restarted.restore_auth_backoff()
        self.assertAlmostEqual(restarted.remaining(), 43)
        self.assertEqual(restarted.dispatch_rate(2, self.now), 1)

    def test_zero_or_expired_directive_does_not_invent_a_minute_on_restart(self):
        for seconds in (0, 2):
            with self.subTest(seconds=seconds):
                wall_start = polling.time.time()
                self.budget.pause(seconds, rate_limited=True)
                self.now += 3
                polling._write_health([(1, 1, None, wall_start, .2, None, "HTTP 429")])
                restarted = polling.RequestBudget()
                restarted.restore_auth_backoff()
                self.assertEqual(restarted.remaining(), 0)

    def test_slow_scheduler_does_not_bank_catch_up_credits(self):
        self.tick(self.now)
        self.tick(self.now + 10)
        before = len(self.starts)
        self.tick(self.now)
        self.tick(self.now + .49)
        self.assertEqual(len(self.starts), before)
        self.tick(self.now + .01)
        self.assertEqual(len(self.starts), before + 1)

    def test_owner_ceiling_and_longer_interval_remain_effective(self):
        resource_controls.save_rate("1", interval=30)
        self.tick(self.now)
        self.advance(5)
        self.assertTrue(all(b[0] - a[0] >= 1 - 1e-8 for a, b in zip(self.starts, self.starts[1:])))
        self.assertEqual(resource_controls.summary()["cycle"], 40)
        self.assertEqual(resource_controls.individual_rate_ceiling(60, 40, 1), 2)
        self.assertEqual(resource_controls.individual_rate_ceiling(0, 1, 30), 1 / 30)
