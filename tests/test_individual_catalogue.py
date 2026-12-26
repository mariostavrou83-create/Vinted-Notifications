"""Verify that independent GETs reuse only the same anonymous market session."""
import importlib
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import requests

import catalogue_config
import polling
from individual_catalogue import GuestCatalogue

transport = importlib.import_module("pyVintedVN.requester")


def response(status, retry=None):
    reply = requests.Response()
    reply.status_code = status
    reply._content = b""
    reply._content_consumed = True
    if retry is not None:
        reply.headers["Retry-After"] = retry
    return reply


class IndividualCatalogueTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, MSJ_INDIVIDUAL_SEARCHES="1"))
        self.budget = polling.RequestBudget()
        self.enterContext(patch.object(transport, "budget", self.budget))
        self.options = self.enterContext(patch.object(
            catalogue_config, "header_options", return_value=(("offline",), ())
        ))
        self.enterContext(patch.object(
            catalogue_config, "snapshot", return_value={"last_proxy_check_time": 0}
        ))
        self.enterContext(patch.object(transport.proxies, "configure_proxy", return_value=False))
        self.catalogue = GuestCatalogue()
        self.heads = []

    def client(self, market="www.vinted.co.uk"):
        client = self.catalogue.requester()
        self.addCleanup(client.session.close)
        client.set_locale(market)

        def handshake(url, **kwargs):
            self.heads.append(url)
            client.session.cookies.set("access_token_web", f"offline-{len(self.heads)}")
            client.session.cookies.set("anon_id", "offline")
            return response(200)

        client.session.head = Mock(side_effect=handshake)
        client.session.get = Mock(side_effect=lambda *a, **kw: response(200))
        return client

    def test_separate_gets_one_handshake_and_one_refresh(self):
        clients = [self.client() for _ in range(8)]
        url = "https://example.invalid/search"
        with ThreadPoolExecutor(max_workers=len(clients)) as pool:
            list(pool.map(lambda c: c.get(url), clients))
            self.assertEqual(len(self.heads), 1)
            for client in clients:
                self.assertEqual(client.session.get.call_count, 1)
                self.assertEqual(client._auth_headers()["Authorization"], "Bearer offline-1")
                client.session.get.side_effect = [response(401), response(200)]
            clients[0].session.cookies.set("local", "worker-0")
            self.assertIsNone(clients[1].session.cookies.get("local"))
            list(pool.map(lambda c: c.get(url), clients))
        self.assertEqual(len(self.heads), 2)
        for client in clients:
            self.assertEqual(client.session.get.call_count, 3)
            self.assertEqual(client._auth_headers()["Authorization"], "Bearer offline-2")

    def test_different_markets_headers_and_routes_do_not_reuse_guest(self):
        self.client().set_cookies()
        self.client("www.vinted.fr").set_cookies()
        self.options.return_value = (("changed",), ())
        self.client().set_cookies()
        routed = self.client()
        routed.session.proxies.update({"https": "http://example.invalid"})
        routed.set_cookies()
        self.assertEqual(len(self.heads), 4)

    def test_refused_handshake_stops_get_and_all_other_workers(self):
        first, second = self.client(), self.client()
        first.session.head.side_effect = [response(429, "100")]
        with self.assertRaises(requests.HTTPError):
            first.get("https://example.invalid/search")
        with self.assertRaises(polling.CoolingDown):
            second.get("https://example.invalid/search")
        first.session.get.assert_not_called()
        second.session.head.assert_not_called()
        second.session.get.assert_not_called()
        self.assertFalse(self.catalogue.markets)
        self.assertGreater(self.budget.remaining(), 99)

    def test_repeated_session_refusals_keep_one_minute_fallback_and_longer_headers(self):
        client = self.client()
        client.session.head.side_effect = [
            response(307), response(403), response(403, "195"), response(403), response(403),
        ]
        with patch.object(polling.time, "monotonic", return_value=100) as clock:
            for i, delay in enumerate((60, 60, 195, 60, 60)):
                with self.assertRaises((requests.HTTPError, transport.CatalogueSessionUnavailable)):
                    client.get("https://example.invalid/search")
                self.assertEqual(self.budget.remaining(), delay)
                clock.return_value += delay - 0.001
                with self.assertRaises(polling.CoolingDown):
                    client.get("https://example.invalid/search")
                self.assertEqual(client.session.head.call_count, i + 1)
                clock.return_value = self.budget.until
        client.session.get.assert_not_called()
        with patch.dict(os.environ, MSJ_INDIVIDUAL_SEARCHES="0"):
            normal = polling.RequestBudget()
            with patch.object(polling.time, "monotonic", return_value=100) as clock:
                normal.pause_auth_refusal()
                clock.return_value = normal.until
                normal.pause_auth_refusal()
                self.assertEqual(normal.remaining(), 120)

    def test_short_retry_after_is_exact_and_only_missing_values_use_fallback(self):
        first, second = self.client(), self.client()
        first.session.get.side_effect = [response(429, "7")]
        with patch.object(polling.time, "monotonic", return_value=50) as clock:
            first.get("https://example.invalid/search")
            self.assertEqual(self.budget.remaining(), 7)
            clock.return_value = 56.999
            with self.assertRaises(polling.CoolingDown):
                second.get("https://example.invalid/search")
            clock.return_value = 57
            self.assertEqual(second.get("https://example.invalid/search").status_code, 200)
        for value in (None, "unknown", "nan", "-1", "inf"):
            self.assertEqual(polling.retry_after_seconds(value), 60)
        with patch.object(polling.time, "time", return_value=10):
            self.assertEqual(polling.retry_after_seconds("Thu, 01 Jan 1970 00:00:17 GMT"), 7)
        with patch.dict(os.environ, MSJ_INDIVIDUAL_SEARCHES="0"):
            self.assertEqual(polling.retry_after_seconds("7"), 60)
