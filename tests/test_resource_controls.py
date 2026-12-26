"""Persistent live selection, quota preservation, and bounded Vinted scaling."""

import itertools
import threading
import time
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

import test_ebay_dashboard
import test_search_controls
from test_ebay_monitor import EbayFixture, item
from werkzeug.datastructures import MultiDict

import db
import ebay_store
import resource_controls
import search_settings
import vinted_keywords
from web_ui_plugin.web_ui import create_app


class LiveSelectionTests(EbayFixture, unittest.TestCase):
    def test_ten_only_swap_persists_and_does_not_reset_budget(self):
        for i in range(1, 13):
            self.enable(i)
        self.assertEqual(
            [s["id"] for s in ebay_store.active_searches()], list(range(1, 11))
        )
        config = ebay_store.configuration()
        self.assertIsNone(ebay_store.reserve_call(config, 1000))
        with self.assertRaisesRegex(ValueError, "up to 10"):
            ebay_store.save_live_selection(range(1, 12))
        ebay_store.save_live_selection(range(3, 13))
        self.assertEqual(
            [s["id"] for s in ebay_store.active_searches()], list(range(3, 13))
        )
        self.assertGreater(ebay_store.reserve_call(config, 1001), 1001)
        self.assertEqual(len(search_settings.active_queries()), 44)
        ebay_store.save_live_selection([])
        self.assertEqual(ebay_store.active_searches(), [])

    def test_swap_rejects_inflight_old_results_and_silently_baselines_new_selection(
        self,
    ):
        first = self.enable(1)
        self.enable(2)
        ebay_store.save_live_selection([1])
        first = search_settings.get_search(1)
        self.snapshot(first, [], 1000)
        self.snapshot(first, [item(101)], 1020)
        ebay_store.save_live_selection([2])
        self.assertEqual(self.outbox()[0]["status"], "cancelled")
        self.assertEqual(self.snapshot(first, [item(102)], 1030), 0)
        second = search_settings.get_search(2)
        self.assertEqual(self.snapshot(second, [item(103)], 1040), 0)
        self.assertEqual(self.snapshot(second, [item(104, created=1041)], 1050), 1)
        ebay_store.save_live_selection([1])
        self.assertEqual(
            self.snapshot(search_settings.get_search(1), [item(105)], 1060), 0
        )

    def test_paused_selected_search_cannot_fill_an_extra_slot_on_resume(self):
        for i in range(1, 12):
            self.enable(i)
        ebay_store.save_live_selection(range(1, 11))
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE search_dashboard SET paused=1 WHERE query_id=1")
        self.assertEqual(len(ebay_store.active_searches()), 9)
        with self.assertRaises(ValueError):
            ebay_store.save_live_selection(range(1, 12))


class ControlsDashboardTests(EbayFixture, unittest.TestCase):
    login = test_ebay_dashboard.SharedDashboardTests.login

    def setUp(self):
        super().setUp()
        self.app = create_app({"TESTING": True, "SESSION_COOKIE_SECURE": False})
        self.client = self.app.test_client()

    def test_selection_and_workload_forms_require_auth_and_validate(self):
        for i in range(1, 12):
            self.enable(i)
        self.login()
        form = MultiDict(
            [("csrf", "test-csrf"), ("action", "live_searches")]
            + [("live_search", str(i)) for i in range(1, 12)]
        )
        self.assertIn(
            "Choose up to 10", self.client.post("/connections", data=form).text
        )
        form.setlist("live_search", ["11"])
        self.assertEqual(self.client.post("/connections", data=form).status_code, 302)
        self.assertEqual([s["id"] for s in ebay_store.active_searches()], [11])
        self.assertIn("Standby", self.client.get("/").text)
        for rate in ("-1", "61", "bad"):
            with self.assertRaises(ValueError):
                resource_controls.save_rate(rate)
        resource_controls.save_rate("5")
        self.assertEqual(resource_controls.request_rate(), 5)


class ScalingTests(test_search_controls.DatabaseFixture, unittest.TestCase):
    simulate = test_search_controls.SchedulerTests.simulate

    def test_deployment_persists_requested_targets_once_without_editing_searches(self):
        before = db.get_queries()
        with patch.dict(resource_controls.os.environ, {"FINDER_ALERT_TARGETS": "1:5"}):
            self.assertEqual(resource_controls.apply_deployment_targets(), (1, 5))
            self.assertEqual(db.get_parameter("home_poll_seconds"), "1")
            self.assertEqual(db.get_parameter("home_monitor_enabled"), "1")
            self.assertEqual(resource_controls.summary()["cycle"], 5)
            self.assertEqual(resource_controls.request_rate(), 0)
            resource_controls.save_rate("5", "7")
            self.assertIsNone(resource_controls.apply_deployment_targets())
            self.assertEqual(db.get_parameter("query_refresh_delay"), "7")
        self.assertEqual(db.get_queries(), before)

    def test_fractional_interval_persists_without_rate_limit_and_invalid_is_atomic(self):
        resource_controls.save_rate("0", "3.5")
        self.assertEqual(float(db.get_parameter("query_refresh_delay")), 3.5)
        self.assertEqual(resource_controls.summary()["cycle"], 3.5)
        starts, _ = self.simulate(workers=96, target=3.5, seconds=15)
        for query_id in range(1, 45):
            times = [t for q, t in starts if q == query_id]
            self.assertGreaterEqual(len(times), 4)
            self.assertTrue(all(3.499 <= b - a <= 3.6 for a, b in itertools.pairwise(times)))
        for invalid in ("nan", "inf", "", "0", "301"):
            with self.assertRaises(ValueError):
                resource_controls.save_rate("5", invalid)
            self.assertEqual(resource_controls.request_rate(), 0)
            self.assertEqual(float(db.get_parameter("query_refresh_delay")), 3.5)

    def test_fast_mode_restores_one_second_checks_without_overlap(self):
        resource_controls.save_rate("0")
        starts, pending = self.simulate(workers=12, target=1)
        self.assertEqual(resource_controls.summary()["rate"], 0)
        self.assertEqual(resource_controls.summary()["cycle"], 1)
        self.assertLessEqual(pending, 12)
        for query_id in range(1, 45):
            times = [t for q, t in starts if q == query_id]
            self.assertGreaterEqual(len(times), 10)
            self.assertTrue(
                all(0.999 <= b - a <= 1.1 for a, b in itertools.pairwise(times))
            )

    def test_200_searches_are_fair_and_do_not_multiply_request_rate(self):
        with closing(search_settings.connection()) as conn, conn:
            conn.executemany(
                "INSERT INTO queries(id,query,last_item,query_name) VALUES (?,?,100,?)",
                [
                    (
                        i,
                        f"https://www.vinted.co.uk/catalog?search_text=test{i}",
                        f"Search {i}",
                    )
                    for i in range(45, 201)
                ],
            )
        starts, pending = self.simulate(seconds=48, workers=12, target=1)
        self.assertEqual({q for q, t in starts}, set(range(1, 201)))
        self.assertLessEqual(len(starts), 480)
        self.assertLessEqual(pending, 12)
        self.assertTrue(
            all(b[1] - a[1] >= 0.0999 for a, b in itertools.pairwise(starts))
        )
        db.set_parameter("query_refresh_delay", "1")
        self.assertEqual(resource_controls.summary()["cycle"], 20)

    def test_measured_speed_uses_active_fresh_successful_keyword_intervals(self):
        now = time.time()
        with closing(search_settings.connection()) as conn, conn:
            vinted_keywords.save(
                conn, 1, search_settings.get_search(1)["query"], ["fur", "sherpa"]
            )
            conn.execute(
                "UPDATE vinted_keyword_variants SET actual_interval=13,last_success=?",
                (now,),
            )
            # The parent's last-variant summary must not be counted again.
            for query_id, interval, last_success, error in (
                (1, 100, now, ""),
                (2, 100, now - 200, ""),
                (3, 100, now, "HTTPError"),
                (4, 10, now, ""),
                (5, 100, now, ""),
            ):
                conn.execute(
                    "INSERT INTO search_health(query_id,actual_interval,last_success,error) VALUES (?,?,?,?)",
                    (query_id, interval, last_success, error),
                )
            conn.execute(
                "INSERT OR REPLACE INTO search_dashboard(query_id,paused) VALUES (5,1)"
            )
        resources = resource_controls.summary()
        self.assertEqual(resources["measured_checks"], 3)
        self.assertEqual(resources["measured_cycle"], 13)
        self.assertEqual(resources["measured_p95"], 13)
        self.assertEqual(resources["measured_max"], 13)
        self.assertEqual(resources["over_five_seconds"], 3)

    def test_connections_does_not_present_fast_target_as_observed_speed(self):
        resource_controls.save_rate("0")
        self.app = create_app({"TESTING": True, "SESSION_COOKIE_SECURE": False})
        self.client = self.app.test_client()
        test_ebay_dashboard.SharedDashboardTests.login(self)
        response = self.client.get("/connections")
        self.assertIn("Waiting for fresh repeat-interval measurements", response.text)
        self.assertIn("Fast · quickest available checks", response.text)
        self.assertNotIn("approximately <b>1.0 seconds per search", response.text)
        search_settings.record_health(1, time.time(), 0.3, 12.5)
        response = self.client.get("/connections")
        self.assertIn("12.5 seconds typical", response.text)
        self.assertIn("12.5 seconds</b>", response.text)
        self.assertIn("1 of 1 measured intervals exceeded five seconds", response.text)


class AlertWorkerPauseTests(test_search_controls.DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        with patch.object(db, "create_or_update_sqlite_db"):
            import vinted_notifications

        self.service = vinted_notifications

    def test_saved_search_pipeline_drains_in_order_and_restarts_on_resume(self):
        import alert_controls

        service = self.service

        extractor_stop, dispatcher_stop = threading.Event(), threading.Event()
        stop_events = extractor_stop, dispatcher_stop
        processes = {}

        def start(previous, target, args, *, name):
            process = Mock()
            process.is_alive.return_value = True
            processes[name] = process
            return process

        with patch.multiple(service, scrape_process=None, item_extractor_process=None, dispatcher_process=None), \
             patch("process_watchdog.ensure_running", side_effect=start) as ensure_running:
            alert_controls.set_paused("search", True)
            service.monitor_search_workers(None, None, None, stop_events)
            ensure_running.assert_not_called()

            alert_controls.set_paused("search", False)
            service.monitor_search_workers(None, None, None, stop_events)
            self.assertEqual(list(processes), ["dispatcher", "item-extractor", "vinted-poller"])

            alert_controls.set_paused("search", True)
            service.monitor_search_workers(None, None, None, stop_events)
            self.assertFalse(extractor_stop.is_set())
            self.assertFalse(dispatcher_stop.is_set())

            processes["vinted-poller"].is_alive.return_value = False
            service.monitor_search_workers(None, None, None, stop_events)
            self.assertTrue(extractor_stop.is_set())
            self.assertFalse(dispatcher_stop.is_set())

            processes["item-extractor"].is_alive.return_value = False
            service.monitor_search_workers(None, None, None, stop_events)
            self.assertTrue(dispatcher_stop.is_set())

            alert_controls.set_paused("search", False)
            service.monitor_search_workers(None, None, None, stop_events)
            self.assertEqual(ensure_running.call_count, 3)
            processes["dispatcher"].is_alive.return_value = False
            service.monitor_search_workers(None, None, None, stop_events)
            self.assertEqual(ensure_running.call_count, 6)
            self.assertFalse(extractor_stop.is_set())
            self.assertFalse(dispatcher_stop.is_set())

    def test_alert_pause_keeps_account_workers_running_and_resumes_both_home_feeds(self):
        import alert_controls

        service = self.service

        with patch.object(service, "monitor_search_workers"), \
             patch.object(service, "ebay_worker_process", Mock()), \
             patch.object(service.db, "get_parameter", return_value=None), \
             patch("vinted_home_comparison.needs_worker", return_value=False), \
             patch("vinted_home_controls.source_selected", return_value=True), \
             patch("process_watchdog.ensure_running") as ensure_running:
            alert_controls.set_paused("all", True)
            service._monitor_processes(None, None, None, Mock(), None)
            names = [call.kwargs["name"] for call in ensure_running.call_args_list]
            self.assertIn("dashboard", names)
            self.assertIn("vinted-offers", names)
            self.assertIn("vinted-order-messages", names)
            self.assertNotIn("vinted-home-monitor", names)
            self.assertNotIn("vinted-buying-home-monitor", names)

            alert_controls.set_paused("all", False)
            ensure_running.reset_mock()
            service._monitor_processes(None, None, None, Mock(), None)
            names = [call.kwargs["name"] for call in ensure_running.call_args_list]
            self.assertIn("vinted-home-monitor", names)
            self.assertIn("vinted-buying-home-monitor", names)

    def test_paused_worker_closes_its_resources(self):
        import polling
        import vinted_home_monitor

        poller = Mock(search_alerts_paused=True, shadow=None, routes=None, executor=Mock())
        polling.Poller.run(poller, stop_when_paused=True)
        poller.tick.assert_called_once()
        poller.executor.shutdown.assert_called_once_with(wait=True, cancel_futures=True)

        with patch.object(vinted_home_monitor, "Monitor") as constructor:
            monitor = constructor.return_value
            monitor.started = False
            vinted_home_monitor.run(stop_when_paused=True)
        monitor.tick.assert_called_once()
        monitor.reader.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
