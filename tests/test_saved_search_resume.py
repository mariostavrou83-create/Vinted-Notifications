"""Offline saved-search session and fair restart regressions."""

import importlib
import unittest
from concurrent.futures import Future
from contextlib import closing
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from test_search_controls import DatabaseFixture

import alert_controls
import polling
import resource_controls
import search_settings


class SavedSearchResumeTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.now = 100.0
        self.enterContext(patch.object(polling.time, "monotonic", side_effect=lambda: self.now))
        self.enterContext(patch.object(polling.time, "time", side_effect=lambda: 1700000000 + self.now))
        self.budget = polling.RequestBudget()
        self.transport = importlib.import_module("pyVintedVN.requester")
        for module in (polling, self.transport):
            self.enterContext(patch.object(module, "budget", self.budget))
        self.enterContext(patch.object(self.transport.proxies, "configure_proxy", return_value=False))

    def client(self):
        client = self.transport.Requester(shared_config=True)
        self.addCleanup(client.session.close)
        client.set_locale("www.vinted.co.uk")
        client.session.get = Mock(side_effect=AssertionError("Unexpected catalogue request"))
        client.session.head = Mock(side_effect=AssertionError("Unexpected guest request"))
        return client

    def test_reuse_session_until_configuration_changes(self):
        options = (("one", "two"), (("Locale", "en-GB"),))
        with patch("catalogue_config.header_options", return_value=options) as headers:
            client = self.client()
            client.session.cookies.set("access_token_web", "offline")
            with patch.object(self.transport.random, "choice", side_effect=AssertionError):
                client.set_locale("www.vinted.co.uk")
            self.assertEqual(client.session.cookies.get("access_token_web"), "offline")
            headers.return_value = (("three",), ())
            client.set_locale("www.vinted.co.uk")
            self.assertNotIn("Locale", client.session.headers)
            self.assertFalse(client.session.cookies)

    def test_absent_session_never_sends_unauthenticated_request(self):
        client = self.client()
        client.session.head = Mock(return_value=Mock(status_code=200, headers={"Retry-After": "135"}))
        with self.assertRaises(self.transport.CatalogueSessionUnavailable):
            client.get("offline")
        self.assertEqual(self.budget.remaining(), 135)
        with self.assertRaises(polling.CoolingDown):
            client.get("offline")
        client.session.head.assert_called_once()
        client.session.get.assert_not_called()

    def test_failed_session_request_does_not_fall_through(self):
        client = self.client()
        client.session.head.side_effect = requests.Timeout
        with self.assertRaises(requests.Timeout):
            client.get("offline")
        client.session.get.assert_not_called()

    def test_failed_session_cannot_leave_a_cookie_for_the_next_check(self):
        client = self.client()

        def refused(*args, **kwargs):
            client.session.cookies.set("access_token_web", "offline")
            response = requests.Response()
            response.status_code = 403
            response.headers["Retry-After"] = "135"
            return response

        client.session.head.side_effect = refused
        with self.assertRaises(requests.HTTPError):
            client.get("offline")
        self.assertFalse(client.session.cookies)
        self.assertEqual(self.budget.remaining(), 135)
        client.session.get.assert_not_called()

    def test_forbidden_page_is_never_replayed(self):
        client = self.client()
        client.session.cookies.set("access_token_web", "offline")
        response = requests.Response()
        response.status_code = 403
        response._content = b""
        response._content_consumed = True
        response.headers["Retry-After"] = "420"
        client.session.get = Mock(return_value=response)
        self.assertIs(client.get("offline"), response)
        with self.assertRaises(polling.CoolingDown):
            client.get("offline")
        client.session.get.assert_called_once()
        client.session.head.assert_not_called()
        self.assertEqual(self.budget.remaining(), 420)

    def test_refusal_windows_grow_once_and_only_new_success_resets(self):
        for delay in (60, 120, 240, 300, 300):
            self.budget.pause_auth_refusal()
            self.budget.pause_auth_refusal()
            self.assertEqual(self.budget.remaining(), delay)
            self.budget.server_success(self.now - 1)
            self.now += delay
        self.budget.server_success(self.now)
        self.budget.pause_auth_refusal()
        self.assertEqual(self.budget.remaining(), 60)

    def test_large_cold_resume_does_not_fan_out_while_first_check_pending(self):
        resource_controls.save_rate("0")
        searches = [(i, "offline", None, None) for i in range(1, 532)]
        search_settings.record_health(1, 100, 1, None)
        worker = Mock()
        worker.submit.side_effect = lambda *_: Future()
        with patch.object(polling, "ThreadPoolExecutor", return_value=worker), patch.object(
            search_settings, "active_queries", return_value=searches
        ):
            poller = polling.Poller(Queue())
            poller.tick()
            self.assertEqual(list(poller.pending), [2])
            self.now += 4
            poller.tick()
            self.assertEqual(worker.submit.call_count, 1)
            poller.pending[2][0].set_result([])
            poller.tick()
            self.assertEqual(list(poller.pending), [3])

    def test_faster_recovery_keeps_one_session_even_when_a_page_runs_late(self):
        resource_controls.save_rate("0")
        searches = [(i, "offline", None, None) for i in range(1, 532)]
        with patch.object(polling, "ThreadPoolExecutor") as pool, patch.object(
            search_settings, "active_queries", return_value=searches
        ):
            submit = pool.return_value.submit
            submit.side_effect = lambda *_: Future()
            poller = polling.Poller(Queue())
            poller.tick()
            # Earn two starts per second using only completed reads.
            for _ in range(11):
                self.budget.server_success(self.now)
                next(iter(poller.pending.values()))[0].set_result([])
                self.now += 30
                poller.tick()
            self.assertEqual(self.budget.auth_rate, 2)
            starts = submit.call_count
            # A slow page must not trigger a second login or queue extra work.
            self.now += 1
            poller.tick()
            self.assertEqual(submit.call_count, starts)
            next(iter(poller.pending.values()))[0].set_result([])
            poller.tick()
            self.assertEqual(submit.call_count, starts + 1)
            next(iter(poller.pending.values()))[0].set_result([])
            self.now += 0.25
            poller.tick()
            self.assertEqual(submit.call_count, starts + 1)
            self.now += 0.25
            poller.tick()
            self.assertEqual(submit.call_count, starts + 2)
            pool.assert_called_once_with(max_workers=1)

    def test_keyword_positions_are_independent_on_restart(self):
        search_settings.record_health(1, 110, 1, None)
        search_settings.record_health(2, 90, 1, None)
        with closing(search_settings.connection()) as conn, conn:
            conn.executemany(
                "INSERT INTO vinted_keyword_variants(id,query_id,position,keyword,url,last_attempt) "
                "VALUES(?,1,?,?,'offline',?)",
                [(10, 1, "a", 110), (11, 2, "b", 80)],
            )
        jobs = dict.fromkeys([-10, 2, -11, 3])
        self.assertEqual(list(polling._resume_order(jobs)), [3, -11, 2, -10])

    def test_pause_persists_a_late_refusal_without_recording_cancelled_queries(self):
        alert_controls.set_paused("search", True)
        with patch.object(polling, "ThreadPoolExecutor") as factory:
            factory.return_value.shutdown.side_effect = lambda **kw: self.budget.pause_auth_refusal(700)
            polling.Poller(Queue()).run(stop_when_paused=True)
        self.now += 40
        restored = polling.RequestBudget()
        restored.restore_auth_backoff()
        self.assertEqual(restored.remaining(), 660)
        self.assertTrue(alert_controls.state("search").paused)

    def test_slow_rotation_uses_existing_slots_for_fresh_second_reads(self):
        starts = []

        def submit(fetch, query, count):
            starts.append((self.now, query[0]))
            future = Future()
            future.set_result([])
            return future

        with patch.object(polling, "ThreadPoolExecutor", return_value=Mock(submit=submit)), patch.object(
            polling, "_write_health"
        ):
            poller = polling.Poller(Queue())
            poller.config_checked = float("inf")
            poller.queries = {i: (i, "offline") for i in range(1, 532)}
            poller.next_due = dict.fromkeys(poller.queries, 0)
            poller.request_rate, poller.target = 0, 1
            self.budget.start_gradually()
            # Simulate one permitted successful slot per minute. Each next
            # cooldown starts only after completing the previous read.
            for _ in range(15):
                poller.tick()
                poller.tick()
                self.budget.server_success(self.now)
                self.budget.pause_auth_refusal()
                self.now += 59
                poller.tick()
                self.now += 1
        self.assertEqual([t for t, _ in starts], list(range(100, 1000, 60)))
        visited = set()
        followups = []
        for index, (_, key) in enumerate(starts):
            if key in visited:
                followups.append(index)
            visited.add(key)
        self.assertGreaterEqual(len(followups), 3)
        self.assertGreaterEqual(len(visited), 10)
        self.assertTrue(all(b - a >= 3 for a, b in zip(followups, followups[1:])))
        self.assertEqual(visited, set(range(1, len(visited) + 1)))
        self.assertEqual([starts[i][1] for i in followups], list(range(1, len(followups) + 1)))

    def test_followups_skip_refused_edited_expired_and_already_rechecked(self):
        poller = polling.Poller(Queue())
        self.addCleanup(poller.executor.shutdown)
        poller.queries = {i: (i, "offline") for i in range(1, 532)}
        self.budget.start_gradually()
        poller.backoff_target = 30
        poller.rotation_slots = 3
        poller.recent_reads = {
            1: (800, "offline", True), 2: (1100, "old", True),
            3: (1200, "offline", False), 4: (1300, "offline", True),
            5: (1400, "offline", True)
        }
        poller.failures[4] = 1
        eligible = [(0, 0, i) for i in range(1, 7)]
        poller._select_recheck(eligible, 2000)
        self.assertEqual(eligible[0][2], 5)

    def test_progress_fast_enough_for_a_full_rotation_preserves_fifo(self):
        poller = polling.Poller(Queue())
        self.addCleanup(poller.executor.shutdown)
        poller.queries = {i: (i, "offline") for i in range(1, 532)}
        self.budget.start_gradually()
        poller.backoff_target = 30
        poller.rotation_slots = 3
        poller.recent_reads = {i: (1800, "offline", True) for i in range(3, 136)}
        poller.recent_reads[2] = (1400, "offline", True)
        eligible = [(0, 0, 1), (0, 0, 2)]
        poller._select_recheck(eligible, 2000)
        self.assertEqual(eligible[0][2], 1)

    def test_stale_baseline_then_second_check_only_queues_new_match_once(self):
        search_settings.remember_listing_frontier(1, [500], 1000)
        with patch.object(self.core, "time", return_value=3000):
            self.assertEqual(self.batch(1, [610, 600]), [])
        with patch.object(self.core, "time", return_value=3300):
            self.assertEqual(len(self.batch(1, [611, 610, 600])), 1)
            self.assertEqual(self.batch(1, [611, 610, 600]), [])
        with closing(search_settings.connection()) as conn:
            self.assertEqual([r[0] for r in conn.execute("SELECT item_id FROM alert_outbox")], ["611"])

    def test_provisional_session_closed_and_next_permitted_page_cached(self):
        first = self.client()
        second = self.client()
        refused = requests.Response()
        refused.status_code = 403
        refused.headers["Retry-After"] = "420"
        first.session.head = Mock(return_value=refused)
        first.session.close = Mock(wraps=first.session.close)

        def start_session(*args, **kwargs):
            second.session.cookies.set("access_token_web", "offline")
            return Mock(status_code=200)

        def page(*args, **kwargs):
            result = requests.Response()
            result.status_code = 200
            result._content = b'{"items":[]}'
            result._content_consumed = True
            return result

        second.session.head.side_effect = start_session
        second.session.get.side_effect = page
        query = (1, "https://www.vinted.co.uk/catalog?search_text=offline")
        with patch.object(polling._local, "clients", {}, create=True) as clients, patch.object(
            self.transport, "Requester", side_effect=[first, second]
        ) as create:
            with self.assertRaises(requests.HTTPError):
                polling.fetch_query(query, 20)
            self.assertEqual(clients, {})
            first.session.close.assert_called_once()
            first.session.get.assert_not_called()
            self.now += 419
            with self.assertRaises(polling.CoolingDown):
                polling.fetch_query(query, 20)
            self.assertEqual(create.call_count, 1)
            self.now += 1
            self.assertEqual(polling.fetch_query(query, 20), [])
            self.assertIs(clients["www.vinted.co.uk"].requester, second)
            self.assertEqual(polling.fetch_query(query, 20), [])
            self.assertEqual(create.call_count, 2)
            second.session.head.assert_called_once()
            self.assertEqual(second.session.get.call_count, 2)

    def test_invalid_page_never_seeds_the_cache_or_counts_as_recovery(self):
        client = self.client()
        client.session.cookies.set("access_token_web", "offline")
        bad = requests.Response()
        bad.status_code = 200
        bad._content = b'{"items":null}'
        bad._content_consumed = True
        client.session.get = Mock(return_value=bad)
        client.session.close = Mock(wraps=client.session.close)
        with patch.object(polling._local, "clients", {}, create=True) as clients, patch.object(
            self.transport, "Requester", return_value=client
        ):
            with self.assertRaises(TypeError):
                polling.fetch_query((1, "https://www.vinted.co.uk/catalog"), 20)
            self.assertEqual(clients, {})
            self.assertEqual(self.budget.last_valid_start, float("-inf"))
            client.session.close.assert_called_once()
            client.session.get.assert_called_once()

    def test_duplicate_due_pages_are_fetched_once_with_independent_frontiers(self):
        url = "https://www.vinted.co.uk/catalog?search_text=fur&price_to=20"
        queue = Queue()
        worker = Mock()
        worker.submit.side_effect = lambda *_: Future()
        with patch.object(polling, "ThreadPoolExecutor", return_value=worker), patch.object(
            polling, "_write_health"
        ):
            poller = polling.Poller(queue, workers=1)
            self.budget.start_gradually()
            poller.config_checked = float("inf")
            poller.request_rate, poller.target = 0, 1
            poller.queries = {
                1: (1, url), -2: (2, url, None, None, 2),
                3: (3, url + "&brand_ids[]=1"), 4: (4, url),
            }
            poller.next_due = {1: 1, -2: 2, 3: 3, 4: self.now + 10}
            poller.processing_states = {
                key: {"primed": 1, "url": url, "max_item_id": maximum, "revision": 1}
                for key, maximum in [(1, 700), (-2, 500)]
            }
            poller.tick()
            self.assertEqual(worker.submit.call_count, 1)
            self.assertIsNone(worker.submit.call_args.args[0].keywords["frontier"])
            self.assertEqual(set(poller.pending), {1, -2})
            self.assertIs(poller.pending[1][0], poller.pending[-2][0])
            items = [SimpleNamespace(id=i, is_new_item=lambda: True) for i in (800, 600)]
            poller.pending[1][0].set_result(polling.FetchedPage(items, 100, 100))
            poller.tick()
            first, second = queue.get_nowait(), queue.get_nowait()
            self.assertEqual([i.id for i in first[0]], [800])
            self.assertEqual([i.id for i in second[0]], [800, 600])
            self.assertEqual(first[1:4], (1, url, None))
            self.assertEqual(second[1:4], (2, url, 2))
            self.assertEqual(set(poller.recent_reads), {1, -2})
            self.assertTrue(queue.empty())
            self.now += 1
            poller.tick()
            self.assertEqual(list(poller.pending), [3])
            self.assertEqual(worker.submit.call_count, 2)

    def test_large_fast_rotation_has_a_sustainable_ceiling_and_honours_rate_limits(self):
        self.budget.start_gradually()
        with patch.object(polling, "ThreadPoolExecutor") as pool, patch.object(
            polling, "_write_health"
        ):
            pool.return_value.submit.side_effect = lambda *_: Future()
            poller = polling.Poller(Queue(), workers=1)
            poller.config_checked = float("inf")
            poller.request_rate, poller.target = 0, 1
            poller.queries = {i: (i, "offline") for i in range(1, 532)}
            poller.next_due = dict.fromkeys(poller.queries, 0)
            for _ in range(31):
                self.budget.server_success(self.now)
                poller.tick()
                next(iter(poller.pending.values()))[0].set_result([])
                self.now += 30
            self.assertEqual(self.budget.auth_rate, 2)
            self.budget.pause(150, rate_limited=True)
            self.now += 149
            poller.tick()
            self.assertFalse(poller.pending)
            self.now += 1
            poller.tick()
            self.assertEqual(len(poller.pending), 1)
            self.assertEqual(poller.next_dispatch, self.now + 1)
