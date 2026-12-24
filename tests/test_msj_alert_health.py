"""Offline checks for refusal handling and anonymised listing diagnostics."""
import time
import unittest
from contextlib import closing
from unittest.mock import Mock, MagicMock, patch

from requests.exceptions import HTTPError
from test_search_controls import DatabaseFixture
import alert_delivery
import search_settings
import importlib


class ListingHealth(DatabaseFixture, unittest.TestCase):
    def test_delivery_breakdown_does_not_log_private_data(self):
        now = time.time()
        with closing(search_settings.connection()) as conn, conn:
            conn.executemany(
                """INSERT INTO alert_outbox
                (item_id,search_name,content,url,title,price,currency,found_at,status,error,telegram_message_id)
                VALUES (?,'fixture','private listing','url','clothing','10','GBP',?,?,?,?)""",
                [("a", now, "cancelled", "Listing withheld while a Finder account needed reconnection", None),
                 ("b", now, "sent", "", 199111),
                 ("c", now, "pending", "", None),
                 ("d", now, "failed", "private reason", None),
                 ("e", now - 1900, "sent", "", 199112)],
            )
            with self.assertLogs(alert_delivery.logger, level="INFO") as output:
                alert_delivery.log_listing_health(conn, now)
        message = " ".join(output.output)
        self.assertIn("last_30m=4 accepted=1 pending=1 failed=1 cancelled=1 account_hold=1", message)
        self.assertNotIn("private", message)
        self.assertNotIn("199111", message)


class CatalogueSafety(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        requester = importlib.import_module("pyVintedVN.requester")
        self.budget = self.enterContext(patch.object(requester, "budget"))
        self.enterContext(patch.object(requester.proxies, "configure_proxy", return_value=False))
        self.client = requester.Requester.__new__(requester.Requester)
        self.client.session = MagicMock()
        self.client.single_attempt = self.client.shared_config = self.client.debug = False
        self.client.request_deadline = None
        self.client.MAX_RETRIES = 3
        self.client._auth_headers = Mock(return_value={})
        self.client.VINTED_AUTH_URL = "https://example.invalid/"

    def test_forbidden_stops_immediately_even_with_unused_attempts(self):
        for retry, expected in [(None, 60), ("7", 60), ("140", 140)]:
            with self.subTest(retry=retry):
                self.client.session.reset_mock()
                self.budget.reset_mock()
                response = self.client.session.get.return_value.__enter__.return_value
                response.status_code = 403
                response.headers = {"Retry-After": retry}
                self.assertIs(self.client.get("https://example.invalid"), response)
                self.client.session.get.assert_called_once()
                self.client.session.head.assert_not_called()
                self.budget.pause_auth_refusal.assert_called_once_with(expected)

    def test_refused_initial_request_does_not_start_a_search(self):
        self.client.session.cookies.get.return_value = None
        response = self.client.session.head.return_value
        response.status_code = 403
        response.headers = {"Retry-After": "125"}
        response.raise_for_status.side_effect = HTTPError(response=response)
        with self.assertRaises(HTTPError):
            self.client.get("https://example.invalid")
        self.client.session.get.assert_not_called()
        self.budget.pause_auth_refusal.assert_called_once_with(125)
