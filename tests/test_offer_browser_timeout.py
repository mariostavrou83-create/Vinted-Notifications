"""Exercise the worker's startup boundary without a browser or marketplace."""
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from offer_browser_service import server


class BrowserTimeout(Exception):
    pass


class StartupTests(unittest.TestCase):
    def setUp(self):
        api = SimpleNamespace(sync_playwright=MagicMock(), TimeoutError=BrowserTimeout)
        self.enterContext(patch.dict(sys.modules, {"playwright.sync_api": api}))
        self.enterContext(patch.object(server, "validate", return_value=([], {})))
        self.output = self.enterContext(patch("builtins.print"))
        self.launch = api.sync_playwright.return_value.__enter__.return_value.chromium.launch
        self.browser = self.launch.return_value
        self.context = self.browser.new_context.return_value
        self.page = self.context.new_page.return_value
        self.page.goto.return_value.status = 200
        self.job = {"item_id": "12", "recipient_id": "34", "account_id": "56"}
        self.report = Mock()

    def test_launch_timeout_is_transient_and_never_opens_a_page(self):
        self.launch.side_effect = BrowserTimeout("private-detail")
        server.inquiry(self.job, self.report)
        self.report.assert_called_once_with(503, {"error": "browser_not_started"})
        self.launch.assert_called_once()
        self.browser.new_context.assert_not_called()
        self.assertNotIn("private-detail", str(self.output.call_args_list))

    def test_homepage_timeout_without_write_is_transient(self):
        self.page.goto.side_effect = BrowserTimeout("private-detail")
        server.inquiry(self.job, self.report)
        self.report.assert_called_once_with(503, {"error": "browser_not_started"})
        self.page.goto.assert_called_once()
        self.page.expect_response.assert_not_called()
        self.browser.close.assert_called_once()
        self.assertNotIn("private-detail", str(self.output.call_args_list))

    def test_homepage_refusal_before_dom_timeout_still_refuses(self):
        def refuse(*args, **kwargs):
            response = Mock(status=403)
            response.request.is_navigation_request.return_value = True
            for registration in self.page.on.call_args_list:
                if registration.args[0] == "response":
                    registration.args[1](response)
            raise BrowserTimeout()

        self.page.goto.side_effect = refuse
        server.inquiry(self.job, self.report)
        self.report.assert_called_once_with(403, {"error": "vinted_refused"})
        self.page.expect_response.assert_not_called()

    def test_http_rate_limit_before_dom_timeout_does_not_retry(self):
        def limited(*args, **kwargs):
            response = Mock(status=429)
            response.request.is_navigation_request.return_value = True
            for registration in self.page.on.call_args_list:
                if registration.args[0] == "response":
                    registration.args[1](response)
            raise BrowserTimeout()

        self.page.goto.side_effect = limited
        with self.assertRaises(BrowserTimeout):
            server.inquiry(self.job, self.report)
        self.report.assert_not_called()
        self.page.expect_response.assert_not_called()

    def test_refresh_before_homepage_timeout_has_unknown_outcome(self):
        def refresh(*args, **kwargs):
            handle = self.context.route.call_args.args[1]
            route = Mock(request=Mock(method="POST", post_data=None,
                                      url="https://www.vinted.co.uk/web/api/auth/refresh"))
            handle(route)
            route.continue_.assert_called_once()
            raise BrowserTimeout()

        self.page.goto.side_effect = refresh
        with self.assertRaises(BrowserTimeout):
            server.inquiry(self.job, self.report)
        self.report.assert_not_called()
        self.page.expect_response.assert_not_called()

    def test_other_errors_do_not_trigger_startup_retry(self):
        for failure in (TimeoutError(), RuntimeError()):
            with self.subTest(error=type(failure)):
                self.page.goto.side_effect = failure
                with self.assertRaises(type(failure)):
                    server.inquiry(self.job, self.report)
                self.report.assert_not_called()

    def test_conversation_timeout_is_never_classified_as_startup(self):
        self.page.goto.side_effect = [Mock(status=200), BrowserTimeout()]
        server.inquiry(self.job, self.report)
        self.page.expect_response.assert_called_once()
        self.report.assert_called_once_with(408, {"error": "conversation_timeout"})
        self.browser.close.assert_called_once()

    def test_timeout_after_confirmed_post_started_never_retries(self):
        def open_chat(*args, **kwargs):
            handle = self.context.route.call_args.args[1]
            route = Mock(request=Mock(method="POST", url=server.INQUIRY_URL,
                                      post_data='{"item_ids":["12"],"receiver_id":"34"}'))
            handle(route)
            route.continue_.assert_called_once()
            raise BrowserTimeout()

        def navigate(url, **kwargs):
            return open_chat() if "/inbox/" in url else Mock(status=200)

        self.page.goto.side_effect = navigate
        server.inquiry(self.job, self.report)
        self.page.expect_response.assert_called_once()
        self.report.assert_called_once_with(408, {"error": "conversation_timeout"})
        self.assertEqual(self.page.goto.call_count, 2)

    def test_chat_loaded_but_no_inquiry_response_reports_skip_without_payload(self):
        self.page.expect_response.return_value.__exit__.side_effect = BrowserTimeout("private detail")
        server.inquiry(self.job, self.report)
        self.report.assert_called_once_with(408, {"error": "conversation_timeout"})
        self.assertEqual(self.page.goto.call_count, 2)
        self.assertNotIn("private detail", str(self.output.call_args_list))

    def test_conversation_timeout_with_provider_wait_or_refusal_keeps_hold(self):
        for status, headers in (
            (429, {}), (403, {}), (401, {}), (200, {"retry-after": "100"}),
            (200, {"cf-mitigated": "challenge"}), (503, {}),
        ):
            with self.subTest(status=status, headers=headers):
                self.page.reset_mock()

                def navigate(url, **kwargs):
                    if "/inbox/" not in url:
                        return Mock(status=200)
                    response = Mock(status=status, headers=headers, url=url)
                    response.request.is_navigation_request.return_value = True
                    for registration in self.page.on.call_args_list:
                        if registration.args[0] == "response":
                            registration.args[1](response)
                    raise BrowserTimeout()

                self.page.goto.side_effect = navigate
                with self.assertRaises(BrowserTimeout):
                    server.inquiry(self.job, self.report)
                self.report.assert_not_called()

    def test_chat_timeout_after_session_write_is_ambiguous(self):
        def navigate(url, **kwargs):
            if "/inbox/" not in url:
                return Mock(status=200)
            route = Mock(request=Mock(method="POST", post_data=None,
                                      url="https://www.vinted.co.uk/web/api/auth/refresh"))
            self.context.route.call_args.args[1](route)
            route.continue_.assert_called_once()
            raise BrowserTimeout()

        self.page.goto.side_effect = navigate
        with self.assertRaises(BrowserTimeout):
            server.inquiry(self.job, self.report)
        self.report.assert_not_called()

    def test_slow_read_after_terminal_response_is_not_a_missing_chat(self):
        def navigate(url, **kwargs):
            if "/inbox/" in url:
                listener = self.page.expect_response.call_args.args[0]
                listener(Mock(url=server.INQUIRY_URL, status=403, request=Mock(method="POST")))
                raise BrowserTimeout()
            return Mock(status=200)

        self.page.goto.side_effect = navigate
        with self.assertRaises(BrowserTimeout):
            server.inquiry(self.job, self.report)
        self.report.assert_not_called()
