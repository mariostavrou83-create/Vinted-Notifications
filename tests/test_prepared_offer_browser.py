"""One-use blank Chromium preparation; no marketplace or account actions."""
import json
import io
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

import requests
import vinted_offer_browser as bridge
from offer_browser_service import server


class BlankPreparationTests(TestCase):
    def test_no_context_or_proxy_until_fresh_payload_arrives(self):
        api = SimpleNamespace(sync_playwright=MagicMock())
        browser = api.sync_playwright.return_value.__enter__.return_value.chromium.launch.return_value
        pipe = Mock()
        job = {"item_id": "12", "recipient_id": "34", "account_id": "56", "cookies": ["fresh"]}
        pipe.recv_bytes.return_value = json.dumps(job).encode()
        def wait(timeout):
            self.assertEqual(timeout, server.PREPARED_TTL)
            browser.new_context.assert_not_called()
            browser.new_page.assert_not_called()
            self.assertEqual(json.loads(pipe.send_bytes.call_args.args[0]), [200, {"ready": True}])
            return True
        pipe.poll.side_effect = wait
        with patch.dict(sys.modules, {"playwright.sync_api": api}), patch.object(server.os, "setsid"), \
                patch.object(server, "validate", return_value=(["fresh"], {"server": "proxy"})) as validate, \
                patch.object(server, "inquiry_context") as context:
            server.prepared_child(pipe)
        validate.assert_called_once_with(job)
        launch = api.sync_playwright.return_value.__enter__.return_value.chromium.launch
        self.assertNotIn("proxy", launch.call_args.kwargs)
        self.assertNotIn("MSJ_BROWSER_TOKEN", launch.call_args.kwargs["env"])
        self.assertEqual(context.call_args.args[1:4], (job, ["fresh"], {"server": "proxy"}))
        self.assertTrue(context.call_args.kwargs["prepared"])
        browser.close.assert_called_once()
        pipe.close.assert_called_once()

    def test_unclaimed_preparation_expires_without_any_context(self):
        api = SimpleNamespace(sync_playwright=MagicMock())
        browser = api.sync_playwright.return_value.__enter__.return_value.chromium.launch.return_value
        pipe = Mock()
        pipe.poll.return_value = False
        with patch.dict(sys.modules, {"playwright.sync_api": api}), patch.object(server.os, "setsid"), \
                patch.object(server, "validate") as validate:
            server.prepared_child(pipe)
        validate.assert_not_called()
        pipe.recv_bytes.assert_not_called()
        browser.new_context.assert_not_called()
        browser.close.assert_called_once()


class PreparedLifecycleTests(TestCase):
    def prepared(self):
        p = object.__new__(server.PreparedBrowser)
        p.pipe = Mock()
        p.child = Mock()
        p.child.is_alive.return_value = True
        p.marker = "p" * 32
        p.ready_at = 100.0
        p.consumed = False
        return p

    def test_expires_before_data_and_cannot_be_reused_after_delivery(self):
        p = self.prepared()
        with patch.object(server.time, "monotonic", return_value=130):
            self.assertEqual(p.run({"cookies": "fresh"}), (503, {"error": "browser_not_started"}))
        p.pipe.send_bytes.assert_not_called()
        p.pipe.recv_bytes.return_value = b'[200,{"conversation_id":"999"}]'
        with patch.object(server.time, "monotonic", return_value=101):
            self.assertEqual(p.run({"cookies": "fresh"}), (200, {"conversation_id": "999"}))
            self.assertFalse(p.ready())
            self.assertEqual(p.run({"cookies": "other"}), (503, {"error": "browser_not_started"}))
        p.pipe.send_bytes.assert_called_once()

    def test_timeout_after_data_is_unknown_and_cannot_replay(self):
        p = self.prepared()
        p.pipe.poll.return_value = False
        with patch.object(server.time, "monotonic", return_value=101):
            with self.assertRaises(TimeoutError):
                p.run({"cookies": "fresh"})
            self.assertTrue(p.consumed)
            self.assertFalse(p.ready())

    def test_single_slot_does_not_launch_more_browsers_and_timer_cleans_it(self):
        p = Mock(marker="p" * 32)
        p.ready.return_value = True
        with patch.object(server, "PREPARED", p), patch.object(server, "PreparedBrowser") as create:
            self.assertEqual(server.prepare_browser()[1]["preparation_id"], p.marker)
            create.assert_not_called()
            server.expire_prepared(p)
            self.assertIsNone(server.PREPARED)
            p.close.assert_called_once()

    def test_reuse_keeps_original_deadline_without_another_browser_or_timer(self):
        p = self.prepared()
        p.close = Mock()
        with patch.object(server, "PREPARED", p), patch.object(server, "PreparedBrowser") as create, \
                patch.object(server.threading, "Timer") as timer, \
                patch.object(server.time, "monotonic", return_value=114):
            self.assertEqual(server.prepare_browser(), (200, {"ready": True, "preparation_id": p.marker}))
            self.assertEqual(p.ready_at, 100)
            create.assert_not_called()
            timer.assert_not_called()
            p.close.assert_not_called()
        with patch.object(server.time, "monotonic", return_value=130):
            self.assertEqual(p.run({"cookies": "fresh"}), (503, {"error": "browser_not_started"}))
        p.pipe.send_bytes.assert_not_called()

    def test_nearly_expired_reuse_replaces_blank_child_before_account_work(self):
        # Live incident: /prepare returned a 28.95-second-old token; the locked
        # checks took another 3.95 seconds and /inquiry then received safe 503.
        for age in (14.001, 28.95):
            with self.subTest(age=age):
                old, fresh = self.prepared(), self.prepared()
                now = [100 + age]
                fresh.marker = "f" * 32
                fresh.ready_at = now[0]
                fresh.pipe.recv_bytes.return_value = b'[200,{"conversation_id":"999"}]'
                events = []
                old.close = Mock(side_effect=lambda: events.append("old closed"))
                fresh.close = Mock()
                def create():
                    self.assertIsNone(server.PREPARED)
                    events.append("fresh launched")
                    return fresh
                with patch.object(server, "PREPARED", old), \
                        patch.object(server, "PreparedBrowser", side_effect=create) as launch, \
                        patch.object(server.threading, "Timer") as timer, \
                        patch.object(server.time, "monotonic", side_effect=lambda: now[0]):
                    code, response = server.prepare_browser()
                    self.assertEqual((code, response), (200, {"ready": True, "preparation_id": fresh.marker}))
                    self.assertEqual(events, ["old closed", "fresh launched"])
                    old.pipe.send_bytes.assert_not_called()
                    fresh.pipe.send_bytes.assert_not_called()
                    timer.assert_called_once_with(30, server.expire_prepared, args=(fresh,))
                    timer.return_value.start.assert_called_once()
                    self.assertEqual(server.run_prepared(old.marker, {"cookies": "stale"}),
                                     (503, {"error": "browser_not_started"}))
                    fresh.pipe.send_bytes.assert_not_called()
                    now[0] += 3.95
                    self.assertEqual(server.prepare_browser()[1]["preparation_id"], fresh.marker)
                    launch.assert_called_once()
                    timer.assert_called_once()
                    self.assertEqual(server.run_prepared(fresh.marker, {"cookies": "fresh"}),
                                     (200, {"conversation_id": "999"}))
                    self.assertIsNone(server.PREPARED)
                    fresh.pipe.send_bytes.assert_called_once()
                    fresh.close.assert_called_once()

    def test_late_timer_cannot_dispose_a_new_slot(self):
        old, current = Mock(), Mock()
        with patch.object(server, "PREPARED", current):
            server.expire_prepared(old)
            current.close.assert_not_called()
            self.assertIs(server.PREPARED, current)

    def test_run_always_cleans_and_consumes_slot_on_unknown_outcome(self):
        p = Mock(marker="p" * 32)
        p.run.side_effect = TimeoutError()
        with patch.object(server, "PREPARED", p):
            with self.assertRaises(TimeoutError):
                server.run_prepared(p.marker, {"cookies": "fresh"})
            self.assertIsNone(server.PREPARED)
            p.close.assert_called_once()


class PreparationProtocolTests(TestCase):
    @patch.dict("os.environ", {"MSJ_BROWSER_TOKEN": "x" * 40})
    def test_old_worker_compatibility_uses_health_without_retrying_post(self):
        with patch.object(bridge.requests, "Session") as factory:
            session = factory.return_value.__enter__.return_value
            session.get.return_value = Mock(status_code=200)
            session.get.return_value.json.return_value = {"ready": True}
            session.post.return_value = Mock(status_code=404)
            self.assertIsNone(bridge.prepare_worker().preparation_id)
            session.post.assert_called_once()

    @patch.dict("os.environ", {"MSJ_BROWSER_TOKEN": "x" * 40})
    def test_prepare_timeout_never_sends_cookies_or_retries_inquiry(self):
        with patch.object(bridge.requests, "Session") as factory:
            session = factory.return_value.__enter__.return_value
            session.get.return_value = Mock(status_code=200)
            session.get.return_value.json.return_value = {"ready": True}
            session.post.side_effect = requests.ReadTimeout()
            with self.assertRaises(bridge.WorkerUnavailable):
                bridge.prepare_worker()
            session.post.assert_called_once()
            self.assertNotIn("json", session.post.call_args.kwargs)

    @patch.dict("os.environ", {"MSJ_BROWSER_TOKEN": "x" * 40})
    def test_preparation_marker_is_only_forwarded_with_locked_inquiry(self):
        with patch.object(bridge.requests, "Session") as factory, \
                patch.object(bridge.time, "monotonic", return_value=100):
            session = factory.return_value.__enter__.return_value
            session.post.return_value = Mock(status_code=200, content=b"{}")
            session.post.return_value.json.return_value = {"conversation_id": "999"}
            bridge.call("/inquiry", {"cookies": ["fresh"]},
                        readiness=bridge.WorkerReadiness(100, "p" * 32))
            self.assertEqual(session.post.call_args.kwargs["headers"]["X-MSJ-Preparation"], "p" * 32)
            session.get.assert_not_called()


class HandlerBoundaryTests(TestCase):
    def handler(self, path, headers=None, body=b""):
        handler = object.__new__(server.Handler)
        handler.path = path
        handler.headers = {"Authorization": "Bearer " + "x" * 40, **(headers or {})}
        handler.rfile = io.BytesIO(body)
        handler.reply = Mock()
        return handler

    @patch.dict("os.environ", {"MSJ_BROWSER_TOKEN": "x" * 40})
    def test_prepare_rejects_payload_and_unauthenticated_calls_before_launch(self):
        with patch.object(server, "prepare_browser") as prepare:
            h = self.handler("/prepare", {"Content-Length": "2"}, b"{}")
            h.do_POST()
            h.reply.assert_called_once_with(400, {"error": "invalid_input"})
            h = self.handler("/prepare", {"Authorization": "wrong"})
            h.do_POST()
            h.reply.assert_called_once_with(401, {"error": "unauthorized"})
            prepare.assert_not_called()

    @patch.dict("os.environ", {"MSJ_BROWSER_TOKEN": "x" * 40})
    def test_preparation_failure_is_cookie_free_and_does_not_run_inquiry(self):
        with patch.object(server, "prepare_browser", side_effect=TimeoutError()), \
                patch.object(server, "run_browser") as run:
            h = self.handler("/prepare")
            h.do_POST()
            h.reply.assert_called_once_with(503, {"ready": False})
            run.assert_not_called()

    @patch.dict("os.environ", {"MSJ_BROWSER_TOKEN": "x" * 40})
    def test_unknown_prepared_result_is_never_reported_as_safe_startup(self):
        with patch.object(server, "run_prepared", side_effect=TimeoutError()), \
                patch.object(server, "run_browser") as run:
            h = self.handler("/inquiry", {"Content-Length": "2", "X-MSJ-Preparation": "p" * 32}, b"{}")
            h.do_POST()
            h.reply.assert_called_once_with(422, {"error": "browser_action_not_confirmed"})
            run.assert_not_called()

    @patch.dict("os.environ", {"MSJ_BROWSER_TOKEN": "x" * 40})
    def test_legacy_caller_discards_blank_process_before_old_disposable_path(self):
        events = []
        with patch.object(server, "discard_prepared", side_effect=lambda: events.append("discard")), \
                patch.object(server, "run_browser", side_effect=lambda *a: (events.append("run") or (200, {}))):
            h = self.handler("/inquiry", {"Content-Length": "2"}, b"{}")
            h.do_POST()
            self.assertEqual(events, ["discard", "run"])


class StartupPreparationCheckTests(TestCase):
    @patch.dict("os.environ", {"MSJ_BROWSER_PREPARE_CHECK_ON_START": "0"})
    def test_normal_start_does_not_launch_or_pay_for_browser(self):
        with patch.object(server, "prepare_browser") as prepare:
            self.assertFalse(server.check_preparation_on_start())
            prepare.assert_not_called()

    @patch.dict("os.environ", {"MSJ_BROWSER_PREPARE_CHECK_ON_START": "1"})
    def test_opt_in_checks_marker_and_disposes_without_supplying_job(self):
        prepared = Mock(marker="private-marker", closed_exitcode=None)
        prepared.ready.return_value = True
        def dispose():
            prepared.child = None
            prepared.closed_exitcode = -9
        prepared.close.side_effect = dispose
        with patch.object(server, "PREPARED", prepared), \
                patch.object(server, "prepare_browser", return_value=(200, {"ready": True, "preparation_id": prepared.marker})) as prepare, \
                patch("builtins.print") as output:
            self.assertTrue(server.check_preparation_on_start())
            self.assertIsNone(server.PREPARED)
            prepare.assert_called_once_with()
            prepared.close.assert_called_once()
            prepared.run.assert_not_called()
        self.assertIn("child_exited=True", str(output.call_args_list))
        self.assertNotIn("private-marker", str(output.call_args_list))

    @patch.dict("os.environ", {"MSJ_BROWSER_PREPARE_CHECK_ON_START": "1"})
    def test_failure_cleans_preparation_and_stops_startup(self):
        for result in ((503, {"ready": False}), (200, {"ready": True, "preparation_id": "wrong"})):
            with self.subTest(result=result):
                prepared = Mock(marker="expected-marker")
                with patch.object(server, "PREPARED", prepared), \
                        patch.object(server, "prepare_browser", return_value=result), \
                        patch("builtins.print") as output:
                    with self.assertRaises(RuntimeError):
                        server.check_preparation_on_start()
                    self.assertIsNone(server.PREPARED)
                    prepared.close.assert_called_once()
                    output.assert_not_called()

    @patch.dict("os.environ", {"MSJ_BROWSER_PREPARE_CHECK_ON_START": "1"})
    def test_launch_failure_propagates_and_clears_slot(self):
        with patch.object(server, "PREPARED", None), \
                patch.object(server, "prepare_browser", side_effect=TimeoutError("browser_prepare_deadline")):
            with self.assertRaises(TimeoutError):
                server.check_preparation_on_start()
            self.assertIsNone(server.PREPARED)

    @patch.dict("os.environ", {"MSJ_BROWSER_PREPARE_CHECK_ON_START": "1"})
    def test_unconfirmed_child_exit_fails_even_when_slot_was_cleared(self):
        prepared = Mock(marker="marker", child=None, closed_exitcode=None)
        prepared.ready.return_value = True
        with patch.object(server, "PREPARED", prepared), \
                patch.object(server, "prepare_browser", return_value=(200, {"ready": True, "preparation_id": prepared.marker})):
            with self.assertRaisesRegex(RuntimeError, "not_disposed"):
                server.check_preparation_on_start()
            self.assertIsNone(server.PREPARED)
