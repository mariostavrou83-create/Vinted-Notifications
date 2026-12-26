import os
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch, Mock
from offer_browser_service.server import (
    INQUIRY_URL, NativeInquiry, VintedRefused, allowed_request, open_page,
    request_allowed, run_browser, validate,
)
from vinted_offer_browser import returned_records, call, WorkerUnavailable, VintedRefused as CloudRefused
import requests

JOB = {"item_id": "1001", "recipient_id": "222", "account_id": "111"}
BODY = '{"item_ids":["1001"],"receiver_id":"222"}'


def simulated_browser(mode, report):
    if "MSJ_BROWSER_TOKEN" in os.environ:
        raise AssertionError("Broker credentials reached the browser")
    if mode == "stuck":
        time.sleep(30)
    report(403, {"error": "vinted_refused"})
    if mode == "slow_cleanup":
        time.sleep(30)


class InquiryResponseTests(unittest.TestCase):
    def response(self, method, status, cid="7001", url=INQUIRY_URL, body=BODY):
        request = Mock(method=method, url=url, post_data=body)
        response = Mock(request=request, status=status, url=url)
        response.headers = {"content-type": "application/json; private-header"}
        response.json.return_value = {"conversation_id": cid}
        response.text.return_value = "private-response"
        return response

    def page(self, action, responses, send=True):
        page = Mock()

        @contextmanager
        def wait(predicate, timeout):
            self.assertEqual(timeout, 25000)
            page.goto.assert_not_called()
            result = Mock()
            yield result
            for response in responses:
                if response.request.method == "POST" and send:
                    action.route(Mock(request=response.request))
                if predicate(response):
                    result.value = response
                    return
            raise TimeoutError()

        page.expect_response.side_effect = wait
        page.goto.return_value.status = 200
        return page

    def test_refusal_is_terminal_for_options_or_post_without_body_or_retry(self):
        for method in ("OPTIONS", "POST"):
            with self.subTest(method=method), patch("builtins.print") as output:
                action = NativeInquiry(JOB)
                refused = self.response(method, 403)
                page = self.page(action, [refused, self.response("POST", 200)])
                with self.assertRaises(VintedRefused):
                    action.open(page)
                page.goto.assert_called_once()
                page.wait_for_url.assert_not_called()
                refused.json.assert_not_called()
                refused.text.assert_not_called()
                logs = str(output.call_args_list)
                self.assertIn("method=" + method + " http=403", logs)
                self.assertNotIn("private", logs)
                later = Mock(request=self.response("POST", 200).request)
                action.route(later)
                later.abort.assert_called_once()
                later.continue_.assert_not_called()

    def test_only_exact_approved_post_response_confirms_inquiry(self):
        action = NativeInquiry(JOB)
        page = self.page(action, [
            self.response("POST", 403, url=INQUIRY_URL + "?other=1"),
            self.response("GET", 403), self.response("OPTIONS", 204),
            self.response("POST", 201, 7001),
        ])
        self.assertEqual(action.open(page), "7001")
        page.get_by_role.assert_not_called()
        page.goto.assert_called_once()

    def test_report_only_a_bound_json_post_denial_as_declined_inquiry(self):
        from offer_browser_service.server import InquiryPostRefused

        for method, headers, classified in (
            ("POST", {}, True),
            ("POST", {"content-type": "text/html"}, False),
            ("POST", {"retry-after": "3600"}, False),
            ("POST", {"cf-mitigated": "challenge"}, False),
            ("OPTIONS", {}, False),
        ):
            with self.subTest(method=method, headers=headers):
                action = NativeInquiry(JOB)
                response = self.response(method, 403)
                response.headers.update(headers)
                with self.assertRaises(VintedRefused) as caught:
                    action.open(self.page(action, [response]))
                self.assertEqual(isinstance(caught.exception, InquiryPostRefused), classified)
                response.json.assert_not_called()
                response.text.assert_not_called()

    def test_preflight_alone_errors_and_unknown_results_do_not_confirm(self):
        for response, send in [
            (self.response("OPTIONS", 204), True),
            (self.response("OPTIONS", 429), True),
            (self.response("POST", 401), True),
            (self.response("POST", 200, "invalid/id"), True),
            (self.response("POST", 200, True), True),
            (self.response("POST", 200, body=BODY.replace("222", "555")), True),
            (self.response("POST", 200), False),
        ]:
            action = NativeInquiry(JOB)
            with self.subTest(status=response.status), self.assertRaises((ValueError, TimeoutError)):
                action.open(self.page(action, [response], send))

    def test_duplicate_inquiry_denied_even_before_response(self):
        action = NativeInquiry(JOB)
        route = Mock(request=self.response("POST", 200).request)
        action.route(route)
        route.continue_.assert_not_called()
        action.started = True
        action.route(route)
        action.route(route)
        self.assertEqual(route.abort.call_count, 2)
        route.continue_.assert_called_once()

    @patch.dict("os.environ", {"MSJ_BROWSER_TOKEN": "x" * 40})
    def test_stuck_cleanup_preserves_refusal_and_next_browser_can_run(self):
        self.assertEqual(run_browser(simulated_browser, "slow_cleanup", timeout=5),
                         (403, {"error": "vinted_refused"}))
        self.assertEqual(run_browser(simulated_browser, "ok", timeout=5)[0], 403)

    def test_hung_browser_is_stopped_before_caller_deadline(self):
        with self.assertRaises(TimeoutError):
            run_browser(simulated_browser, "stuck", timeout=0.2)

    @patch.dict("os.environ", {"MSJ_BROWSER_TOKEN": "x" * 40})
    def test_private_refusal_reaches_caller_without_retry(self):
        with patch("vinted_offer_browser.requests.Session") as factory:
            session = factory.return_value.__enter__.return_value
            session.get.return_value = Mock(status_code=200)
            session.get.return_value.json.return_value = {"ready": True}
            session.post.return_value = Mock(status_code=403, content=b'{"error":"vinted_refused"}')
            session.post.return_value.json.return_value = {"error": "vinted_refused"}
            with self.assertRaises(CloudRefused):
                call("/inquiry", JOB)
            session.post.assert_called_once()

    @patch.dict("os.environ", {"MSJ_BROWSER_TOKEN": "x" * 40})
    def test_inquiry_denial_stage_survives_private_response_without_retry(self):
        from vinted_offer_browser import InquiryPostRefused
        with patch("vinted_offer_browser.requests.Session") as factory:
            session = factory.return_value.__enter__.return_value
            session.get.return_value = Mock(status_code=200)
            session.get.return_value.json.return_value = {"ready": True}
            session.post.return_value = Mock(status_code=403, content=b"offline")
            session.post.return_value.json.return_value = {
                "error": "vinted_refused", "stage": "inquiry_post"
            }
            with self.assertRaises(InquiryPostRefused):
                call("/inquiry", JOB)
            session.post.assert_called_once()


class NativeBrowserBoundaryTests(unittest.TestCase):
    def asset_route(self, kind, *, method="GET", navigation=False,
                    url="https://images1.vinted.net/t/resource", body=None):
        request = Mock(method=method, resource_type=kind, url=url, post_data=body)
        request.is_navigation_request.return_value = navigation
        return Mock(request=request)

    def test_only_non_navigation_get_images_media_and_fonts_are_skipped(self):
        action = NativeInquiry(JOB)
        for kind in ("image", "media", "font"):
            route = self.asset_route(kind)
            action.route(route)
            route.abort.assert_called_once()
            route.continue_.assert_not_called()
        self.assertEqual(action.skipped_resources, {"image": 1, "media": 1, "font": 1})
        self.assertFalse(action.started or action.sent or action.refresh_started or action.stopped)

    def test_documents_scripts_styles_fetch_and_navigation_remain_unchanged(self):
        action = NativeInquiry(JOB)
        for kind in ("document", "script", "stylesheet", "fetch", "xhr", "other"):
            route = self.asset_route(kind)
            action.route(route)
            route.continue_.assert_called_once()
            route.abort.assert_not_called()
        for kind in ("image", "media", "font"):
            for method, navigation in (("GET", True), ("HEAD", False), ("OPTIONS", False)):
                route = self.asset_route(kind, method=method, navigation=navigation)
                action.route(route)
                route.continue_.assert_called_once()
                route.abort.assert_not_called()
        self.assertEqual(sum(action.skipped_resources.values()), 0)

    def test_resource_filter_does_not_change_refresh_or_bound_single_inquiry(self):
        action = NativeInquiry(JOB)
        refresh = self.asset_route("fetch", method="POST", url="https://www.vinted.co.uk/web/api/auth/refresh")
        action.route(refresh)
        refresh.continue_.assert_called_once()
        self.assertTrue(action.refresh_started)
        inquiry = self.asset_route("fetch", method="POST", url=INQUIRY_URL, body=BODY)
        action.route(inquiry)
        inquiry.abort.assert_called_once()
        action.started = True
        action.route(inquiry)
        action.route(inquiry)
        inquiry.continue_.assert_called_once()
        self.assertEqual(inquiry.abort.call_count, 2)

    def test_resource_filter_preserves_allowlist_and_terminal_refusal(self):
        action = NativeInquiry(JOB)
        foreign = self.asset_route("image", url="https://untrusted.test/picture")
        action.route(foreign)
        foreign.abort.assert_called_once()
        self.assertEqual(sum(action.skipped_resources.values()), 0)
        response = Mock(url=INQUIRY_URL, status=403, request=Mock(method="OPTIONS"))
        self.assertTrue(action.terminal_response(response))
        for kind in ("document", "script", "fetch", "image"):
            route = self.asset_route(kind)
            action.route(route)
            route.abort.assert_called_once()
            route.continue_.assert_not_called()
        self.assertEqual(sum(action.skipped_resources.values()), 0)

    def test_resource_diagnostics_contain_counts_only_and_cannot_change_outcome(self):
        action = NativeInquiry(JOB)
        action.route(self.asset_route("image", url="https://images1.vinted.net/private-sensitive"))
        with patch("builtins.print") as output:
            action.log_resource_skips()
        self.assertEqual(output.call_args.args[0], "Native inquiry resource skips: image=1 media=0 font=0")
        self.assertNotIn("private-sensitive", str(output.call_args_list))
        with patch("builtins.print", side_effect=OSError()):
            action.log_resource_skips()

    def test_refused_navigation_stops_without_retry_or_sensitive_logging(self):
        page = Mock()
        response = page.goto.return_value
        response.status = 403
        response.headers = {"content-type": "text/html"}
        response.text.return_value = "datadome captcha-delivery.com private-challenge-value"
        with patch("builtins.print") as output:
            with self.assertRaises(VintedRefused):
                open_page(page, "https://www.vinted.co.uk/", "homepage")
        page.goto.assert_called_once()
        self.assertNotIn("private-challenge-value", str(output.call_args_list))

    def test_binary_requests_are_denied_without_decoding(self):
        class BinaryRequest:
            method = "POST"
            url = "https://www.vinted.co.uk/analytics"
            @property
            def post_data(self):
                raise AssertionError("Unapproved binary body must not be accessed")
        self.assertFalse(request_allowed(BinaryRequest(), JOB))

    def test_existing_security_cookie_scope_is_preserved(self):
        auth = {"name": "access_token_web", "value": "offline-cookie", "domain": "www.vinted.co.uk",
                "path": "/", "secure": True, "expires": -1}
        security = {**auth, "name": "datadome"}
        records = returned_records([auth, security])
        self.assertEqual(records[1]["domain"], "www.vinted.co.uk")
        self.assertFalse(records[1]["domain_specified"])
        self.assertTrue(records[1]["secure"])

    def test_ancillary_cookie_is_narrowed_to_https_auth_must_already_be_secure(self):
        auth = {"name": "access_token_web", "value": "offline-cookie", "domain": "www.vinted.co.uk",
                "path": "/", "secure": True, "expires": -1}
        anon = {**auth, "name": "anon_id", "secure": False}
        payload = {**JOB, "cookies": [auth, anon], "proxy": {"server": "http://proxy.example:8080"}}
        with patch("offer_browser_service.server.socket.getaddrinfo", return_value=[(2, 1, 6, '', ('8.8.8.8', 8080))]):
            cookies, _ = validate(payload)
            self.assertTrue(all(c["secure"] for c in cookies))
            with self.assertRaises(ValueError):
                validate({**payload, "cookies": [{**auth, "secure": False}]})
        self.assertTrue(all(c["secure"] for c in returned_records([auth, anon])))

    @patch("vinted_offer_browser.time.sleep")
    @patch.dict("os.environ", {"MSJ_BROWSER_TOKEN": "x" * 40})
    def test_waking_worker_retries_health_but_never_inquiry(self, sleep):
        session = Mock()
        ready = Mock(status_code=200)
        ready.json.return_value = {"ready": True}
        session.get.side_effect = [requests.ConnectionError(), ready]
        session.post.side_effect = requests.ReadTimeout()
        with patch("vinted_offer_browser.requests.Session") as factory:
            factory.return_value.__enter__.return_value = session
            with self.assertRaises(requests.ReadTimeout):
                call("/inquiry", JOB)
        self.assertEqual(session.get.call_count, 2)
        self.assertEqual(session.post.call_count, 1)

    @patch("vinted_offer_browser.time.sleep")
    @patch.dict("os.environ", {"MSJ_BROWSER_TOKEN": "x" * 40})
    def test_unavailable_worker_does_not_receive_inquiry(self, sleep):
        session = Mock()
        session.get.side_effect = requests.ConnectionError()
        with patch("vinted_offer_browser.requests.Session") as factory:
            factory.return_value.__enter__.return_value = session
            with self.assertRaises(WorkerUnavailable):
                call("/inquiry", JOB)
        self.assertEqual(session.get.call_count, 3)
        session.post.assert_not_called()

    def test_only_selected_inquiry_or_normal_refresh_can_write(self):
        body = '{"item_ids":["1001"],"receiver_id":"222"}'
        self.assertTrue(allowed_request("https://api.vinted.co.uk/messaging/main/inquiries", "POST", body, JOB))
        self.assertTrue(allowed_request("https://www.vinted.co.uk/web/api/auth/refresh", "POST", None, JOB))
        for url, method, value in (
            ("https://api.vinted.co.uk/messaging/main/inquiries", "POST", body.replace('222', '333')),
            ("https://api.vinted.co.uk/messaging/main/inquiries?extra=1", "POST", body),
            ("https://www.vinted.co.uk/api/v2/transactions/8001/offers", "POST", '{}'),
            ("https://api.vinted.co.uk/messaging/main/conversations/7001/replies", "POST", '{}'),
            ("https://www.vinted.co.uk/api/v2/purchases/1/payment", "POST", '{}'),
            ("https://api.vinted.co.uk/checkout/purchases", "POST", '{}'),
            ("https://www.vinted.co.uk/web/api/auth/oauth", "POST", '{}'),
            ("https://www.vinted.co.uk.evil.test/", "GET", None),
            ("http://www.vinted.co.uk/", "GET", None),
            ("https://msj-vinted-fixed.railway.internal/", "GET", None),
            ("https://www.vinted.co.uk/api/v2/items/1001", "DELETE", None),
        ):
            with self.subTest(url=url, method=method):
                self.assertFalse(allowed_request(url, method, value, JOB))

    def test_cookie_scope_and_private_proxy_are_not_widened(self):
        cookie = {"name": "access_token_web", "value": "offline-cookie", "domain": "www.vinted.co.uk",
                  "path": "/", "secure": True, "expires": -1}
        self.assertFalse(returned_records([cookie])[0]["domain_specified"])
        for key, value in (("domain", ".co.uk"), ("secure", False), ("expires", float('nan')), ("name", "other_service_secret")):
            with self.assertRaises(ValueError):
                returned_records([{**cookie, key: value}])
        payload = {**JOB, "cookies": [cookie], "proxy": {"server": "http://proxy.example:8080"}}
        with patch("offer_browser_service.server.socket.getaddrinfo", return_value=[(2, 1, 6, '', ('127.0.0.1', 8080))]):
            with self.assertRaises(ValueError):
                validate(payload)


if __name__ == "__main__":
    unittest.main()
