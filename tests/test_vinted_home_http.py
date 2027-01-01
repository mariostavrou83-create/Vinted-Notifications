"""Offline checks for bounded Home reads on the existing account session."""

import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from curl_cffi.requests import exceptions as curl_errors

import vinted_home_transport as transport
from test_vinted_http import sdk_response
from vinted_accounts import account_scope
from vinted_buyer import BASE, BuyerError
from vinted_http import BrowserSession, PageLimitExceeded


class HomeSessionTests(unittest.TestCase):
    def setUp(self):
        self.session = BrowserSession()
        self.session.trust_env = False
        self.addCleanup(self.session.close)
        self.sdk = Mock()
        self.sdk.request.return_value = sdk_response()
        send = patch.object(self.session._browser, "request", self.sdk.request)
        send.start()
        self.addCleanup(send.stop)

    def test_home_get_uses_bounded_callback_only_for_this_request(self):
        def deliver(*args, **kwargs):
            self.assertEqual(args, ("GET", BASE + "/"))
            self.assertFalse(kwargs["stream"])
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual(kwargs["timeout"], (4, 8))
            self.assertEqual(kwargs["content_callback"](b"abc"), 3)
            self.assertEqual(kwargs["content_callback"](b"de"), 2)
            return sdk_response(content=b"")

        self.sdk.request.side_effect = deliver
        with self.session.get_home_page(BASE + "/", headers={}, timeout=(4, 8), max_bytes=5) as response:
            self.assertEqual(response.content, b"abcde")
        self.sdk.request.side_effect = None
        self.session.get(BASE + "/api/v2/users/current", allow_redirects=False)
        self.assertNotIn("content_callback", self.sdk.request.call_args.kwargs)
        self.assertEqual(self.sdk.request.call_count, 2)

    def test_oversized_home_body_aborts_and_keeps_only_wait_metadata(self):
        def oversize(*args, **kwargs):
            self.assertEqual(kwargs["content_callback"](b"1234"), 4)
            self.assertNotEqual(kwargs["content_callback"](b"5"), 1)
            raise curl_errors.RequestException("sensitive body", code=23, response=sdk_response(
                status=429, headers={"Retry-After": "93", "Set-Cookie": "sensitive"}
            ))

        self.sdk.request.side_effect = oversize
        with self.assertRaises(PageLimitExceeded) as failure:
            self.session.get_home_page(BASE + "/", headers={}, timeout=(4, 8), max_bytes=4)
        self.assertEqual(failure.exception.response.status_code, 429)
        self.assertEqual(dict(failure.exception.response.headers), {"Retry-After": "93"})
        self.assertNotIn("sensitive", str(failure.exception))
        self.sdk.request.assert_called_once()

    def test_only_unanswered_get_timeout_is_identified_without_exposing_a_response(self):
        for method, raw, expected in (
            ("GET", SimpleNamespace(status_code=0, headers={}), True),
            ("GET", None, False),
            ("GET", SimpleNamespace(status_code=0, headers={"Retry-After": "100"}), False),
            ("GET", sdk_response(status=429), False),
            ("POST", SimpleNamespace(status_code=0, headers={}), False),
        ):
            with self.subTest(method=method, expected=expected):
                self.sdk.request.side_effect = curl_errors.Timeout("sensitive", code=28, response=raw)
                with self.assertRaises(requests.Timeout) as failure:
                    self.session.request(method, BASE + "/", allow_redirects=False)
                self.assertIs(getattr(failure.exception, "unanswered_get", False), expected)
                self.assertIsNone(failure.exception.response)
                self.assertNotIn("sensitive", str(failure.exception))


class VerifiedHomeReadTests(unittest.TestCase):
    def client(self):
        client = Mock(account_role="buyer")
        client._verified_session = ("synthetic", b"sealed", {})
        client.accepted_response_cookies.return_value = nullcontext()
        return client

    def read(self, client):
        with patch.object(transport, "yield_to_purchase"), patch.object(
            transport.time, "time", return_value=1795212002
        ):
            return transport.read_html(client, BASE + "/")

    def test_production_session_uses_one_bounded_get_and_keeps_provider_wait(self):
        client = self.client()
        client.session = transport.BrowserSession()
        client.session.trust_env = False
        self.addCleanup(client.session.close)

        def deliver(*args, **kwargs):
            self.assertFalse(kwargs["stream"])
            self.assertEqual(kwargs["timeout"], (4, 8))
            self.assertFalse(kwargs["allow_redirects"])
            kwargs["content_callback"](b"<html>Home</html>")
            return sdk_response(content=b"", headers={"Date": "Fri, 20 Nov 2026 22:00:00 GMT"})

        with patch.object(client.session._browser, "request", side_effect=deliver) as send:
            self.assertEqual(self.read(client), ("<html>Home</html>", 1795212000))
            send.assert_called_once()
            client.persist_session.assert_called_once()
            client.persist_session.reset_mock()
            send.side_effect = curl_errors.Timeout("slow", code=28, response=sdk_response(
                status=429, headers={"Retry-After": "180"}
            ))
            with self.assertRaises(BuyerError) as failure:
                self.read(client)
            self.assertEqual(failure.exception.reason, "rate_limited")
            self.assertEqual(failure.exception.retry_after, 180)
            self.assertEqual(send.call_count, 2)
            client.persist_session.assert_not_called()

    def test_identity_retry_requires_a_confirmed_unanswered_get_and_fresh_verification(self):
        reader = transport.HomeReader()
        self.addCleanup(reader.close)
        url = transport.buyer.BASE + "/"
        verified = self.client()
        verified.account_role = "seller"
        replies = iter([SimpleNamespace(status_code=0, headers={}), sdk_response(status=200), None])

        def verify(**kwargs):
            if connect.call_count == 4:
                return verified
            client = transport.buyer.Client()
            self.addCleanup(client.session.close)
            client.session.trust_env = False
            error = curl_errors.Timeout("slow", code=28, response=next(replies))
            with patch.object(client.session._browser, "request", side_effect=error):
                client.identity()
            self.fail("A timeout cannot establish identity")

        with patch.object(transport.seller, "exclusive", side_effect=lambda: account_scope("seller")), patch.object(
            transport.seller, "connected_client", side_effect=verify
        ) as connect, patch.object(transport.buyer, "network_configuration", return_value={"proxy": ""}), patch.object(
            reader, "current_session", return_value=True
        ), patch.object(transport, "yield_to_purchase"), patch.object(
            transport, "read_html", return_value=("page", 1000)
        ) as read:
            for quick_retry in (True, False, False):
                with self.assertRaises(BuyerError) as failure:
                    reader.fetch("seller", url)
                self.assertEqual(failure.exception.stage, "identity")
                self.assertEqual(isinstance(failure.exception, transport.HomeReadTimeout), quick_retry)
                self.assertIsNone(reader.client)
                read.assert_not_called()
            self.assertEqual(reader.fetch("seller", url), ("page", 1000))
            connect.assert_called_with(solve_challenges=False, allow_refresh=False)
            read.assert_called_once_with(verified, url)
