"""Offline catalogue refusal, restart and staggered recovery checks."""

import unittest
from concurrent.futures import Future
from contextlib import closing
from queue import Queue
from unittest.mock import Mock, patch

from test_search_controls import DatabaseFixture

import polling
import search_settings


class RefusalBackoffTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.now = 100.0
        self.enterContext(patch.object(polling.time, "monotonic", side_effect=lambda: self.now))
        self.enterContext(patch.object(polling.time, "time", side_effect=lambda: 1700000000 + self.now))
        self.budget = polling.RequestBudget()
        self.enterContext(patch.object(polling, "budget", self.budget))
        self.starts = []

        def submit(fetch, query, count):
            self.starts.append((self.now, query[0]))
            future = Future()
            future.set_result([])
            return future

        self.enterContext(patch.object(polling, "ThreadPoolExecutor", return_value=Mock(submit=submit)))

    def rate(self, configured=0):
        return self.budget.dispatch_rate(configured, self.now)

    def healthy_window(self):
        start = self.now
        for offset in range(0, polling.AUTH_RECOVERY_SECONDS + 1, 30):
            self.now = start + offset
            self.budget.server_success(self.now)
        return self.rate()

    def test_531_overdue_queries_resume_one_at_a_time_without_burst_credits(self):
        poller = polling.Poller(Queue())
        poller.config_checked = float("inf")
        poller.target, poller.request_rate = 1, 0
        poller.queries = {i: (i, "offline") for i in range(1, 532)}
        poller.next_due = dict.fromkeys(poller.queries, 0)
        poller.shadow = comparison = Mock()
        self.budget.pause_auth_refusal()
        with patch.object(polling, "_write_health"):
            poller.tick()
            comparison.tick.assert_not_called()
            for step in range(32):
                self.now = 159.75 + step / 4
                poller.tick()
            self.assertEqual(self.starts, [(160 + i, 1 + i) for i in range(8)])
            self.budget.pause_auth_refusal(180)
            self.now += 179.99
            poller.tick()
            self.assertEqual(len(self.starts), 8)
            self.now += 10
            poller.tick()
            poller.tick()
            self.assertEqual(len(self.starts), 9)
            self.assertEqual(self.starts[-1], (self.now, 9))

    def test_waiting_for_storage_does_not_earn_a_second_immediate_start(self):
        poller = polling.Poller(Queue())
        poller.config_checked = float("inf")
        poller.target, poller.request_rate = 1, 0
        poller.queries = {i: (i, "offline") for i in range(1, 6)}
        poller.next_due = dict.fromkeys(poller.queries, 0)
        self.budget.pause_auth_refusal()
        self.now += 60
        poller.tick()
        self.now += 1

        def slow_once(updates):
            if self.now == 161:
                self.now += 1.5

        with patch.object(polling, "_write_health", side_effect=slow_once):
            poller.tick()
            poller.tick()
            self.assertEqual(self.starts, [(160, 1), (162.5, 2)])
            self.now += 1
            poller.tick()
            self.assertEqual(self.starts[-1], (163.5, 3))

    def test_only_sustained_validated_reads_raise_rate_and_new_refusal_resets_it(self):
        self.assertEqual(self.rate(), 0)
        self.budget.pause_auth_refusal()
        self.now = 1000
        self.budget.server_success(99)  # Late completion from before the refusal.
        self.assertEqual(self.rate(), 1)
        self.budget.server_success(self.now)
        self.now += 600  # Idle time does not earn a higher rate.
        self.budget.server_success(self.now)
        self.assertEqual(self.rate(), 1)
        self.assertEqual(self.healthy_window(), 2)
        self.assertEqual(self.rate(), 2)
        self.assertEqual(self.healthy_window(), 3)
        self.assertEqual(self.rate(1), 1)
        self.budget.pause_auth_refusal()
        self.assertEqual(self.rate(), 1)
        self.assertEqual(self.budget.remaining(), 60)

    def test_failed_reads_break_the_healthy_window_without_shortening_other_limits(self):
        self.budget.pause_auth_refusal(240)
        self.budget.pause(120, rate_limited=True)
        self.budget.pause_server_error()
        self.assertEqual(self.budget.remaining(), 240)
        self.assertEqual(self.rate(), 0.5)
        for self.now in range(340, 641, 30):
            if self.now == 580:
                self.budget.failed_fetch(self.now)
            else:
                self.budget.server_success(self.now)
        self.assertEqual(self.rate(), 0.5)
        self.budget.pause(600)
        self.budget.pause_auth_refusal()
        self.assertEqual(self.budget.remaining(), 600)

    def test_uncapped_recovery_stays_paced_after_many_healthy_windows(self):
        self.budget.pause_auth_refusal()
        self.now += 60
        for _ in range(15):
            self.healthy_window()
        self.assertEqual(self.rate(), polling.resource_controls.DEFAULT_REQUESTS_PER_SECOND)

    def test_startup_respects_refusal_completion_time_before_first_dispatch(self):
        wall = polling.time.time()
        search_settings.record_health(1, wall - 20, 3, None, "HTTP 403")
        poller = polling.Poller(Queue())
        poller.tick()
        self.assertFalse(self.starts)
        self.assertEqual(self.budget.remaining(), 43)
        self.now += 43
        poller.tick()
        self.assertEqual(len(self.starts), 1)
        self.assertEqual(self.rate(), 1)

    def test_variant_refusal_survives_newer_success_on_parent_search(self):
        wall = polling.time.time()
        search_settings.record_health(1, wall - 5, 1, None)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "INSERT INTO vinted_keyword_variants(query_id,position,keyword,url,last_attempt,error) "
                "VALUES(1,1,'test','offline',?,'HTTP 403')", (wall - 15,),
            )
        self.budget.restore_auth_backoff()
        self.assertEqual(self.budget.remaining(), 45)
        self.now += 100
        restarted = polling.RequestBudget()
        restarted.restore_auth_backoff()
        self.assertEqual(restarted.remaining(), 0)
        self.assertEqual(restarted.dispatch_rate(0, self.now), 1)

    def test_retry_after_survives_restart_even_if_another_result_replaces_error(self):
        wall = polling.time.time()
        self.budget.pause_auth_refusal(900)
        polling._write_health([(1, 1, None, wall, 2, None, "HTTP 403")])
        search_settings.record_health(1, wall + 1, 2, None)
        self.now += 200
        restarted = polling.RequestBudget()
        restarted.restore_auth_backoff()
        self.assertEqual(restarted.remaining(), 700)
        self.assertEqual(restarted.dispatch_rate(0, self.now), 1)

    def test_old_refusal_does_not_change_healthy_startup_defaults(self):
        search_settings.record_health(1, polling.time.time() - 86400, 2, None, "HTTP 403")
        self.budget.restore_auth_backoff()
        self.assertEqual(self.budget.remaining(), 0)
        self.assertEqual(self.rate(), 0)
        self.assertEqual(self.rate(3), 3)

    def test_persisted_auth_rate_keeps_worker_slots_integral_after_restart(self):
        self.budget.pause_auth_refusal(60)
        polling._write_health([(1, 1, None, polling.time.time(), .2, None, "HTTP 403")])
        self.now += 61
        restarted = polling.RequestBudget()
        restarted.restore_auth_backoff()
        self.enterContext(patch.object(polling, "budget", restarted))
        poller = polling.Poller(Queue())
        poller.tick()
        self.assertEqual(len(self.starts), 1)
        self.assertEqual(restarted.auth_rate, 1)

    def test_local_startup_ceiling_does_not_become_persisted_auth_refusal(self):
        self.budget.start_gradually()
        polling._write_health([(1, 1, None, polling.time.time(), .2, None, "")])
        restarted = polling.RequestBudget()
        restarted.restore_auth_backoff()
        self.assertEqual(restarted.auth_rate, 0)
        self.assertEqual(restarted.dispatch_rate(10, self.now), 10)
