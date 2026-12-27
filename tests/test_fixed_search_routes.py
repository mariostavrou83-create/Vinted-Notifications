"""Offline fixed-route coverage, cadence, refusal and lifecycle regressions."""

import json
import os
import sqlite3
import unittest
from collections import defaultdict
from concurrent.futures import Future
from contextlib import closing
from queue import Queue
from unittest.mock import Mock, patch

import requests
import httpx

import polling
import fixed_catalogue_requester as fixed
import resource_controls
import search_proxy_routes as routes
import search_settings
from test_search_controls import DatabaseFixture


def configuration(count=2, *, expanded=False):
    size = routes.ROUTE_SEARCHES.get(count, 20)
    return [{"name": f"route-{i + 1}", "proxy": f"http://private-user:private-password@proxy-{i + 1}.invalid:8080",
             "searches": [(-q if expanded else q) for q in range(i * size + 1, (i + 1) * size + 1)]}
            for i in range(count)]


class ConfigurationTests(unittest.TestCase):
    def test_exact_assignments_are_disjoint_and_secret_fields_are_not_represented(self):
        value = configuration()
        value[0]["searches"][0] = -100  # Expanded keyword IDs stay independent.
        parsed = routes.parse_routes(json.dumps(value))
        self.assertEqual(parsed[0].searches[0], -100)
        self.assertNotIn("private-password", repr(parsed))
        self.assertEqual(routes.parse_routes(None), ())

    def test_only_reviewed_route_geometries_are_permitted(self):
        for count, total in ((2, 40), (5, 100), (10, 100)):
            with self.subTest(count=count):
                parsed = routes.parse_routes(json.dumps(configuration(count, expanded=True)))
                self.assertEqual(len(parsed), count)
                self.assertEqual(len({q for route in parsed for q in route.searches}), total)
        for count in (0, 1, 3, 4, 6, 7, 9, 11, 15):
            with self.subTest(count=count), self.assertRaises(routes.RouteConfigurationError):
                routes.parse_routes(json.dumps(configuration(count)))

    def test_invalid_configuration_never_exposes_input_or_silently_falls_back(self):
        for change in (lambda v: v.pop(),
                       lambda v: v[0]["searches"].pop(),
                       lambda v: v[1]["searches"].__setitem__(0, 1),
                       lambda v: v[1].__setitem__("proxy", v[0]["proxy"]),
                       lambda v: v[0].__setitem__("proxy", "private-password"),
                       lambda v: v[0]["searches"].__setitem__(0, True)):
            value = configuration()
            change(value)
            with self.subTest(change=change), self.assertRaises(routes.RouteConfigurationError) as error:
                routes.parse_routes(json.dumps(value))
            self.assertNotIn("private-password", str(error.exception))

    def test_one_worker_per_route_and_close_closes_its_catalogue(self):
        factory = Mock(side_effect=lambda **kw: Mock())
        catalogues = Mock(side_effect=lambda **kw: Mock())
        manager = routes.SearchProxyRoutes(routes.parse_routes(json.dumps(configuration())),
                                          catalogue_factory=catalogues, executor_factory=factory)
        manager.submit(1, Mock(), (1, "url"), 96, 100)
        manager.submit(21, Mock(), (21, "url"), 96, 100.25)
        self.assertEqual([c.kwargs["max_workers"] for c in factory.call_args_list], [1, 1])
        self.assertIsNot(manager.catalogues[0], manager.catalogues[1])
        manager.close()
        for catalogue in manager.catalogues:
            catalogue.close.assert_called_once()
        for executor in manager.executors.values():
            executor.shutdown.assert_called_once_with(wait=True, cancel_futures=True)

    def test_proxy_failure_holds_only_assigned_route_without_exposing_secret(self):
        manager = routes.SearchProxyRoutes(routes.parse_routes(json.dumps(configuration())), catalogue_factory=Mock())
        with patch.object(routes.time, "monotonic", return_value=100):
            with self.assertRaises(routes.SearchProxyUnavailable) as error:
                manager._run(0, Mock(side_effect=requests.exceptions.ProxyError("private-password")), (), 96)
            self.assertEqual(manager.until, [160, 0])
            self.assertNotIn("private-password", str(error.exception))
            self.assertEqual(manager.select([(0, 0, 1), (0, 0, 21)], {}, 101), [])
            self.assertEqual(manager.select([(0, 0, 1), (0, 0, 21)], {}, 101.25), [(0, 0, 21)])


class FixedSchedulerFixture(DatabaseFixture):
    route_count = 2
    expanded = False
    tick_step = .025

    def setUp(self):
        super().setUp()
        raw = json.dumps(configuration(self.route_count, expanded=self.expanded))
        self.enterContext(patch.dict(os.environ, MSJ_INDIVIDUAL_SEARCHES="1", MSJ_SEARCH_PROXY_ROUTES=raw))
        with closing(search_settings.connection()) as conn, conn:
            count = self.route_count * routes.ROUTE_SEARCHES[self.route_count]
            conn.execute("DELETE FROM queries WHERE id>?", (count,))
            conn.executemany("INSERT INTO queries(id,query,last_item,query_name) VALUES(?,?,100,?)",
                             [(q, f"https://www.vinted.co.uk/catalog?search_text=test{q}", f"Search {q}")
                              for q in range(45, count + 1)])
            if self.expanded:
                for q in range(1, count + 1):
                    url = f"https://www.vinted.co.uk/catalog?search_text=test{q}"
                    polling.vinted_keywords.save(conn, q, url, [f"test{q}"])
        resource_controls.save_rate("0", interval=1)
        self.now = 100.0
        self.starts = []
        self.inflight = {}
        self.latencies = {}
        self.budget = polling.RequestBudget()
        self.enterContext(patch.object(polling, "budget", self.budget))
        self.enterContext(patch.object(polling.time, "monotonic", lambda: self.now))
        self.enterContext(patch.object(polling.time, "time", lambda: 1700000000 + self.now))
        self.manager = routes.SearchProxyRoutes(routes.parse_routes(raw), catalogue_factory=Mock(),
                                                executor_factory=lambda **kw: Mock(submit=self.submit))
        self.enterContext(patch.object(routes.SearchProxyRoutes, "from_environment", return_value=self.manager))
        self.worker = polling.Poller(Queue())
        self.now += 10  # Steady-state tests begin after the restart safety floor.
        self.addCleanup(self.manager.close)

    def submit(self, run, index, fetch, query, count):
        query_id = -query[4] if len(query) > 4 else query[0]
        self.assertEqual(self.budget.remaining(), 0)
        self.assertNotIn(query_id, self.inflight)
        self.assertFalse(any(self.manager.assignments[q] == index for q in self.inflight))
        self.assertIs(fetch.keywords["catalogue"], self.manager.catalogues[index])
        self.starts.append((self.now, query_id, index))
        future = Future()
        future.set_running_or_notify_cancel()
        self.inflight[query_id] = (self.now, future)
        return future

    def tick(self, now):
        self.now = now
        for key, (started, future) in list(self.inflight.items()):
            if now - started >= self.latencies.get(key, .08):
                self.inflight.pop(key)
                self.budget.server_success(started)
                future.set_result(polling.FetchedPage([], started, now))
        self.worker.tick()

    def advance(self, seconds):
        end = self.now + seconds
        while self.now < end:
            self.tick(min(end, self.now + self.tick_step))


class FixedSchedulerTests(FixedSchedulerFixture, unittest.TestCase):

    def test_all_forty_recheck_each_ten_seconds_on_fixed_disjoint_clients(self):
        self.tick(self.now)
        self.advance(36)
        by_key, by_route = defaultdict(list), defaultdict(list)
        for at, key, index in self.starts:
            by_key[key].append(at)
            by_route[index].append(at)
            self.assertEqual(index, 0 if key <= 20 else 1)
        self.assertEqual(set(by_key), set(range(1, 41)))
        self.assertEqual(set(self.worker.recent_reads), set(range(1, 41)))
        self.assertEqual(self.worker.coalesced, 0)
        for stamps in by_key.values():
            self.assertGreaterEqual(len(stamps), 3)
            self.assertTrue(all(10 <= b - a <= 11.1 for a, b in zip(stamps, stamps[1:])))
        for stamps in by_route.values():
            self.assertTrue(all(b - a >= .5 - 1e-8 for a, b in zip(stamps, stamps[1:])))
        self.assertTrue(all(b[0] - a[0] >= .25 - 1e-8 for a, b in zip(self.starts, self.starts[1:])))
        self.assertEqual(resource_controls.summary()["cycle"], 10)

    def test_slow_client_cannot_lend_slots_or_overlap_its_session(self):
        self.budget.server_success(self.now)  # Exercise steady operation after initial probe.
        self.latencies[1] = 3
        self.tick(self.now)
        self.advance(5)
        second = [at for at, _, index in self.starts if index == 1]
        self.assertGreaterEqual(len(second), 8)
        self.assertTrue(all(b - a >= .5 - 1e-8 for a, b in zip(second, second[1:])))
        self.assertEqual([key for at, key, index in self.starts if index == 0 and at < 113], [1])

    def test_shared_429_stops_both_routes_for_full_retry_after_then_reduces_rate(self):
        self.tick(self.now)
        self.advance(3)
        self.budget.pause(83, rate_limited=True)
        deadline, before = self.now + 83, len(self.starts)
        self.tick(deadline - .001)
        self.assertEqual(len(self.starts), before)
        self.tick(deadline)
        self.advance(45)
        resumed = self.starts[before:]
        self.assertEqual({key for _, key, _ in resumed[:40]}, set(range(1, 41)))
        self.assertTrue(all(b[0] - a[0] >= .5 - 1e-8 for a, b in zip(resumed, resumed[1:])))
        self.assertEqual(self.budget.rate_percent, 50)

    def test_late_ticks_do_not_create_catch_up_and_owner_limit_wins(self):
        resource_controls.save_rate("1", interval=30)
        self.tick(self.now)
        self.tick(self.now + 10)
        before = len(self.starts)
        self.tick(self.now)
        self.tick(self.now + .999)
        self.assertEqual(len(self.starts), before)
        self.tick(self.now + .001)
        self.assertLessEqual(len(self.starts), before + 1)
        self.assertEqual(resource_controls.summary()["cycle"], 40)

    def test_new_unassigned_search_fails_closed_before_dispatch(self):
        self.tick(self.now)
        before = len(self.starts)
        with patch.object(polling.vinted_keywords, "expand", return_value={999: (999, "https://www.vinted.co.uk/catalog")}):
            with self.assertRaises(routes.RouteConfigurationError):
                self.tick(self.now + 2)
        self.assertEqual(len(self.starts), before)

    def test_disabled_assignments_do_not_move_remaining_searches(self):
        selected = {q: row for q, row in polling.vinted_keywords.expand(search_settings.active_queries()).items() if q <= 20}
        with patch.object(polling.vinted_keywords, "expand", return_value=selected):
            self.tick(self.now)
            self.advance(22)
        self.assertTrue(all(index == 0 for _, _, index in self.starts))
        self.assertEqual(set(key for _, key, _ in self.starts), set(range(1, 21)))
        self.assertTrue(all(b[0] - a[0] >= .5 - 1e-8 for a, b in zip(self.starts, self.starts[1:])))

    def test_shutdown_does_not_create_unused_legacy_pool(self):
        self.worker.search_alerts_paused = True
        with patch.object(self.worker, "tick"), patch.object(polling, "ThreadPoolExecutor") as legacy:
            self.worker.run(stop_when_paused=True)
        legacy.assert_not_called()
        self.assertTrue(self.manager.closed)

    def test_restart_waits_ten_seconds_without_relying_on_staggered_health_writes(self):
        self.worker = polling.Poller(Queue())
        started = self.now
        self.tick(started)
        self.tick(started + 9.999)
        self.assertEqual(self.starts, [])
        self.tick(started + 10)
        self.assertEqual(len(self.starts), 1)

    def test_paused_assigned_id_keeps_its_minimum_interval_when_resumed(self):
        all_queries = polling.vinted_keywords.expand(search_settings.active_queries())
        selected = {1: all_queries[1]}
        with patch.object(polling.vinted_keywords, "expand", side_effect=lambda _: dict(selected)):
            self.tick(self.now)
            first = self.starts[0][0]
            self.advance(.2)
            selected.clear()
            self.advance(2)
            selected[1] = all_queries[1]
            self.advance(2)
            self.assertEqual(len(self.starts), 1)
            self.advance(3)
            self.assertGreaterEqual(self.starts[1][0] - first, 5)

    def test_empty_or_paused_queries_do_not_dispatch_or_divide_by_zero(self):
        with patch.object(polling.vinted_keywords, "expand", return_value={}):
            self.tick(self.now)
            self.advance(2)
        self.assertEqual(self.starts, [])
        self.assertEqual(self.manager.executors, {})
        with patch.object(polling.alert_controls, "state", return_value=Mock(paused=True)):
            self.tick(self.now + 2)
        self.assertTrue(self.worker.search_alerts_paused)
        self.assertEqual(self.starts, [])

    def test_proxy_retry_after_survives_restart_without_holding_the_other_route(self):
        response = requests.Response()
        response.status_code = 407
        response.headers["Retry-After"] = "137"
        with self.assertRaises(routes.SearchProxyUnavailable):
            self.manager._run(0, Mock(side_effect=requests.HTTPError(response=response)), (), 96)
        snapshot = self.manager.hold_snapshot()
        polling._write_health([], route_snapshot=snapshot)
        self.manager.mark_persisted(snapshot)
        self.assertIsNone(self.manager.hold_snapshot())
        self.now += 8
        restarted = routes.SearchProxyRoutes(routes.parse_routes(json.dumps(configuration())), catalogue_factory=Mock())
        restarted.validate_active(dict.fromkeys(range(1, 41)))
        self.assertAlmostEqual(restarted.until[0] - self.now, 129)
        self.assertEqual(self.budget.remaining(), 0)
        self.assertEqual(restarted.select([(0, 0, 1), (0, 0, 21)], {}, self.now), [])
        self.assertEqual(restarted.select([(0, 0, 1), (0, 0, 21)], {}, self.now + .25), [(0, 0, 21)])

    def test_shutdown_defers_for_purchase_and_busy_storage_then_commits_both_holds(self):
        self.manager._hold(0, 137)
        self.budget.pause(149, rate_limited=True)
        self.worker.search_alerts_paused = True
        real_write = polling._write_health
        attempts = []
        def write(*args, **kwargs):
            self.assertTrue(self.manager.closed)
            self.assertEqual(self.starts, [])
            attempts.append(True)
            if len(attempts) == 1:
                raise polling.HealthWriteDeferred()
            if len(attempts) == 2:
                raise sqlite3.OperationalError("database is locked")
            return real_write(*args, **kwargs)
        with patch.object(self.worker, "tick"), patch.object(polling, "_write_health", side_effect=write), patch.object(
                polling.time, "sleep") as sleep, patch.object(polling.logger, "warning") as warning:
            self.worker.run(stop_when_paused=True)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sleep.call_count, 2)
        warning.assert_called_once()
        self.assertIsNone(self.manager.hold_snapshot())
        self.now += 8
        restarted = routes.SearchProxyRoutes(routes.parse_routes(json.dumps(configuration())), catalogue_factory=Mock())
        restarted.validate_active(dict.fromkeys(range(1, 41)))
        self.assertAlmostEqual(restarted.until[0] - self.now, 129)
        budget = polling.RequestBudget()
        budget.restore_auth_backoff()
        self.assertAlmostEqual(budget.remaining(), 141)

    def test_unexpected_route_save_error_still_saves_shared_deadline(self):
        self.manager._hold(0, 137)
        self.budget.pause(149, rate_limited=True)
        self.worker.search_alerts_paused = True
        with patch.object(self.worker, "tick"), patch.object(polling, "_write_health", side_effect=sqlite3.OperationalError("unavailable schema")):
            with self.assertRaises(sqlite3.OperationalError):
                self.worker.run(stop_when_paused=True)
        restarted = polling.RequestBudget()
        restarted.restore_auth_backoff()
        self.assertAlmostEqual(restarted.remaining(), 149)


class FiveFixedSchedulerTests(FixedSchedulerFixture, unittest.TestCase):
    route_count = 5
    expanded = True
    tick_step = .005

    def test_hundred_expanded_searches_keep_twenty_per_route_and_ten_second_floor(self):
        self.tick(self.now)
        self.advance(36)
        by_query, by_route = defaultdict(list), defaultdict(list)
        for at, key, index in self.starts:
            self.assertEqual(index, (abs(key) - 1) // 20)
            by_query[key].append(at)
            by_route[index].append(at)
        self.assertEqual(set(by_query), set(range(-100, 0)))
        self.assertEqual(set(self.worker.recent_reads), set(range(-100, 0)))
        self.assertEqual(self.worker.workers, 5)
        self.assertEqual(self.worker.coalesced, 0)
        self.assertEqual(len(self.manager.executors), 5)
        for stamps in by_query.values():
            self.assertGreaterEqual(len(stamps), 3)
            self.assertTrue(all(10 <= b - a <= 10.6 for a, b in zip(stamps, stamps[1:])))
        for stamps in by_route.values():
            self.assertTrue(all(b - a >= .5 - 1e-8 for a, b in zip(stamps, stamps[1:])))
        self.assertTrue(all(b[0] - a[0] >= .1 - 1e-8 for a, b in zip(self.starts, self.starts[1:])))
        self.assertEqual(resource_controls.summary()["cycle"], 10)

    def check_quieter_routes(self, per_route, expected):
        all_queries = polling.vinted_keywords.expand(search_settings.active_queries())
        kept = {q: row for q, row in all_queries.items() if (abs(q) - 1) % 20 < per_route}
        with patch.object(polling.vinted_keywords, "expand", return_value=kept):
            self.tick(self.now)
            self.advance(36)
            self.assertEqual(resource_controls.summary()["cycle"], expected)
        by_query, by_route = defaultdict(list), defaultdict(list)
        for at, key, index in self.starts:
            by_query[key].append(at)
            by_route[index].append(at)
        self.assertEqual(set(by_query), set(kept))
        for stamps in by_query.values():
            gaps = [b - a for a, b in zip(stamps, stamps[1:])]
            self.assertTrue(gaps)
            self.assertTrue(all(expected <= gap <= expected + .8 for gap in gaps[1:]), gaps)
        # The per-proxy request rate must not rise when searches repeat sooner.
        for stamps in by_route.values():
            self.assertTrue(all(b - a >= .5 - 1e-8 for a, b in zip(stamps, stamps[1:])))

    def test_ten_active_searches_per_route_repeat_every_five_seconds(self):
        self.check_quieter_routes(10, 5)

    def test_fourteen_active_searches_per_route_repeat_every_seven_seconds(self):
        self.check_quieter_routes(14, 7)

    def test_very_small_routes_never_repeat_faster_than_five_seconds(self):
        self.check_quieter_routes(3, 5)

    def test_five_slow_clients_can_run_once_each_without_global_two_worker_bottleneck(self):
        self.budget.server_success(self.now)
        self.latencies = dict.fromkeys(range(-100, 0), .49)
        self.tick(self.now)
        self.advance(.45)
        self.assertEqual(len(self.worker.pending), 5)
        self.assertEqual({index for _, _, index in self.starts}, set(range(5)))
        self.advance(2)
        self.assertLessEqual(len(self.worker.pending), 5)
        for index in range(5):
            stamps = [at for at, _, route in self.starts if route == index]
            self.assertTrue(all(b - a >= .5 - 1e-8 for a, b in zip(stamps, stamps[1:])))

    def test_one_proxy_hold_never_moves_its_twenty_searches_to_other_clients(self):
        self.manager._hold(2, 137)
        self.tick(self.now)
        self.advance(24)
        self.assertEqual(self.budget.remaining(), 0)
        self.assertNotIn(2, {index for _, _, index in self.starts})
        seen = {key for _, key, _ in self.starts}
        self.assertEqual(seen, set(range(-100, 0)) - set(range(-60, -40)))
        for index in (0, 1, 3, 4):
            stamps = [at for at, _, route in self.starts if route == index]
            self.assertTrue(all(b - a >= .5 - 1e-8 for a, b in zip(stamps, stamps[1:])))
        snapshot = self.manager.hold_snapshot()
        polling._write_health([], route_snapshot=snapshot)
        restarted = routes.SearchProxyRoutes(
            routes.parse_routes(json.dumps(configuration(5, expanded=True))), catalogue_factory=Mock())
        restarted.validate_active(dict.fromkeys(range(-100, 0)))
        self.assertAlmostEqual(restarted.until[2] - self.now, 113)
        self.assertTrue(all(restarted.until[i] <= self.now for i in (0, 1, 3, 4)))

    def _exercise_transport_outage(self, errors):
        began = self.now
        assignments = dict(self.manager.assignments)
        requests_seen = []
        for index, error in enumerate(errors):
            def fail(request, error=error, index=index):
                requests_seen.append(index)
                raise error("private fixed route details")

            def client_factory(**kwargs):
                kwargs.pop("proxy")
                return httpx.Client(transport=httpx.MockTransport(fail), **kwargs)

            requester = fixed.FixedGuestRequester("http://mock.invalid:8080", client_factory=client_factory)
            self.addCleanup(requester.close)
            requester.session.cookies.set("access_token_web", "guest")
            with patch.object(fixed, "budget", self.budget), self.assertRaises(routes.SearchProxyUnavailable):
                self.manager._run(index, lambda *_: requester.get(fixed.CATALOGUE), (), 96)
            self.assertEqual(self.manager.until[index], began + 60)
        self.assertEqual(requests_seen, list(range(len(errors))))
        self.assertEqual(self.budget.remaining(), 0)
        self.assertEqual(self.budget.rate_percent, 100)
        self.tick(self.now)
        self.advance(24)
        affected = {q for q, index in assignments.items() if index < len(errors)}
        self.assertEqual({q for _, q, _ in self.starts}, set(range(-100, 0)) - affected)
        self.assertEqual(len({q for _, q, _ in self.starts}), 100 - 20 * len(errors))
        self.assertEqual(self.manager.assignments, assignments)
        self.assertEqual(self.budget.remaining(), 0)
        self.assertTrue(all(index >= len(errors) for _, _, index in self.starts))
        self.advance(40)
        self.assertTrue(all(assignments[q] == index for _, q, index in self.starts))
        self.assertTrue(any(q in affected for _, q, _ in self.starts))
        self.assertTrue(all(at >= began + 60 for at, q, _ in self.starts if q in affected))
        for index in range(5):
            stamps = [at for at, _, route in self.starts if route == index]
            self.assertTrue(all(b - a >= .5 - 1e-8 for a, b in zip(stamps, stamps[1:])))
        self.assertTrue(all(b[0] - a[0] >= .1 - 1e-8 for a, b in zip(self.starts, self.starts[1:])))

    def test_one_real_transport_timeout_holds_twenty_while_other_eighty_continue(self):
        self._exercise_transport_outage([httpx.ReadTimeout])

    def test_two_real_transport_failures_hold_forty_while_other_sixty_continue(self):
        self._exercise_transport_outage([httpx.ReadTimeout, httpx.ConnectError])

    def test_provider_retry_after_still_stops_all_five_routes_and_halves_total_rate(self):
        self.tick(self.now)
        self.advance(3)
        self.budget.pause(83, rate_limited=True)
        deadline, before = self.now + 83, len(self.starts)
        self.tick(deadline - .001)
        self.assertEqual(len(self.starts), before)
        self.tick(deadline)
        self.advance(24)
        resumed = self.starts[before:]
        self.assertEqual({key for _, key, _ in resumed[:100]}, set(range(-100, 0)))
        self.assertTrue(all(b[0] - a[0] >= .2 - 1e-8 for a, b in zip(resumed, resumed[1:])))
        self.assertEqual(self.budget.rate_percent, 50)

    def test_old_two_route_hold_map_is_not_silently_discarded_during_expansion(self):
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("INSERT INTO parameters(key,value) VALUES(?,?)",
                         (routes.HOLD_KEY, json.dumps({"route-1": 1700000400, "route-2": 1700000500})))
        with self.assertRaises(routes.RouteConfigurationError):
            self.tick(self.now)
        self.assertEqual(self.starts, [])
        self.assertFalse(self.manager.holds_loaded)

    def test_new_geometry_obeys_existing_capacity_recovery_instead_of_jumping_to_ten(self):
        self.budget.auth_rate = 4
        self.tick(self.now)
        self.advance(8)
        self.assertEqual(self.budget.auth_rate, 4)
        self.assertTrue(all(b[0] - a[0] >= .25 - 1e-8 for a, b in zip(self.starts, self.starts[1:])))
        self.assertLessEqual(len(self.starts), 33)

    def test_missing_committed_route_configuration_blocks_workers_and_capacity_without_fallback(self):
        for individual in ("0", "1"):
            with self.subTest(individual=individual), patch.dict(
                    os.environ, MSJ_SEARCH_COHORT_BLOCKED="1", MSJ_INDIVIDUAL_SEARCHES=individual,
                    MSJ_SEARCH_PROXY_ROUTES="invalid-old-private-configuration"), patch.object(
                    routes, "configured_routes") as configured, patch.object(
                    routes.SearchProxyRoutes, "from_environment") as factory:
                with self.assertRaises(routes.RouteConfigurationError) as error:
                    polling.Poller(Queue())
                self.assertNotIn("private", str(error.exception))
                status = resource_controls.summary()
                self.assertTrue(status["blocked"])
                self.assertEqual((status["active"], status["checks"]), (100, 100))
                self.assertEqual(status["effective_rate_ceiling"], 0)
                self.assertIsNone(status["measured_cycle"])
                self.assertEqual(status["options"], [])
                configured.assert_not_called()
                factory.assert_not_called()
        self.assertEqual(self.starts, [])


class DurableAssignmentTests(DatabaseFixture, unittest.TestCase):
    def auto_routes(self, count=2):
        value = configuration(count)
        for route in value:
            route["searches"] = "assign-once"
        return routes.parse_routes(json.dumps(value))

    def test_five_route_first_assignment_requires_one_hundred_and_persists_negative_ids(self):
        manager = routes.SearchProxyRoutes(self.auto_routes(5), catalogue_factory=Mock())
        for count in (40, 99, 140):
            with self.subTest(count=count), self.assertRaises(routes.RouteConfigurationError):
                manager.validate_active(dict.fromkeys(range(-count, 0)))
        manager.validate_active(dict.fromkeys(range(-100, 0)))
        self.assertEqual([len(route.searches) for route in manager.routes], [20] * 5)
        expected = dict(manager.assignments)
        restarted = routes.SearchProxyRoutes(self.auto_routes(5), catalogue_factory=Mock())
        restarted.validate_active(dict.fromkeys(range(-50, 0)))
        self.assertEqual(restarted.assignments, expected)

    def test_two_route_saved_assignment_requires_explicit_review_before_five_routes(self):
        routes.resolve_routes(self.auto_routes(), dict.fromkeys(range(1, 41)), persist=True)
        with self.assertRaises(routes.RouteConfigurationError):
            routes.resolve_routes(self.auto_routes(5), dict.fromkeys(range(-100, 0)), persist=True)
        original = routes.resolve_routes(self.auto_routes(), dict.fromkeys(range(1, 41)))
        self.assertEqual([route.searches for route in original],
                         [tuple(range(1, 21)), tuple(range(21, 41))])

    def test_first_assignment_is_sorted_persisted_and_not_rebalanced_after_restart(self):
        active = list(range(1, 40)) + [-101]
        manager = routes.SearchProxyRoutes(self.auto_routes(), catalogue_factory=Mock())
        manager.validate_active(dict.fromkeys(reversed(active)))
        self.assertEqual(manager.routes[0].searches, tuple(sorted(active)[:20]))
        expected = dict(manager.assignments)
        with closing(search_settings.connection()) as conn:
            stored = conn.execute("SELECT value FROM parameters WHERE key=?", (routes.ASSIGNMENT_KEY,)).fetchone()[0]
        self.assertNotIn("private-password", stored)
        restarted = routes.SearchProxyRoutes(self.auto_routes(), catalogue_factory=Mock())
        restarted.validate_active(dict.fromkeys(active[10:]))
        self.assertEqual(restarted.assignments, expected)
        restarted.validate_active(dict.fromkeys(active))
        self.assertEqual(restarted.assignments, expected)
        with self.assertRaises(routes.RouteConfigurationError):
            restarted.validate_active(dict.fromkeys(active + [999]))

    def test_ui_can_estimate_first_assignment_without_persisting_it(self):
        resolved = routes.resolve_routes(self.auto_routes(), dict.fromkeys(range(1, 41)))
        self.assertEqual(resolved[1].searches, tuple(range(21, 41)))
        with closing(search_settings.connection()) as conn:
            self.assertIsNone(conn.execute("SELECT value FROM parameters WHERE key=?", (routes.ASSIGNMENT_KEY,)).fetchone())

    def test_wrong_initial_count_and_corrupt_saved_mapping_fail_closed(self):
        manager = routes.SearchProxyRoutes(self.auto_routes(), catalogue_factory=Mock())
        with self.assertRaises(routes.RouteConfigurationError):
            manager.validate_active(dict.fromkeys(range(1, 40)))
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("INSERT INTO parameters(key,value) VALUES(?,?)", (routes.ASSIGNMENT_KEY, '{"wrong":[]}'))
        with self.assertRaises(routes.RouteConfigurationError):
            manager.validate_active(dict.fromkeys(range(1, 41)))
        self.assertEqual(manager.assignments, {})
