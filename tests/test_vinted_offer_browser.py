import unittest
from unittest.mock import patch, Mock
from offer_browser_service.server import allowed_request, request_allowed, validate, open_page, VintedRefused
from vinted_offer_browser import returned_records, call, WorkerUnavailable
import requests

JOB = {"item_id": "1001", "recipient_id": "222", "account_id": "111"}


class NativeBrowserBoundaryTests(unittest.TestCase):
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
