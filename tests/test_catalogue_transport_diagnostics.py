"""Bootstrap metadata cannot leak credentials or change refusal handling."""
import importlib
import os
import sqlite3
import unittest
from unittest.mock import Mock, patch

import requests

import catalogue_config
import polling
from test_search_controls import DatabaseFixture

transport = importlib.import_module("pyVintedVN.requester")


class RedirectSummaryTests(unittest.TestCase):
    def test_only_known_hosts_and_path_categories_can_leave_the_process(self):
        origin = "https://www.vinted.co.uk/"
        cases = (
            (None, ("none", "none")),
            ("/login?token=private#private", ("www.vinted.co.uk", "login")),
            ("https://www.vinted.co.uk/private-token?secret=private", ("www.vinted.co.uk", "other")),
            ("https://private-token.example/private", ("external", "other")),
            ("https://private:credential@www.vinted.co.uk/login", ("redacted", "other")),
            ("http://www.vinted.co.uk/", ("redacted", "other")),
            ("https://[malformed", ("redacted", "other")),
        )
        for location, expected in cases:
            with self.subTest(location=location):
                self.assertEqual(transport._safe_guest_redirect(location, origin), expected)


class GuestTransportDiagnosticsTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(catalogue_config, "header_options", return_value=(("private-UA",), ())))
        self.enterContext(patch.dict(os.environ, MSJ_INDIVIDUAL_SEARCHES="1", HTTPS_PROXY="http://private:secret@proxy.invalid"))
        self.budget = polling.RequestBudget()
        self.enterContext(patch.object(transport, "budget", self.budget))
        self.client = transport.Requester(shared_config=True)
        self.client.set_locale("www.vinted.co.uk")
        self.addCleanup(self.client.session.close)
        self.log = self.enterContext(patch.object(transport.logger, "info"))
        self.client.session.get = Mock()

    def reply(self, status, location=None):
        response = requests.Response()
        response.status_code = status
        if location:
            response.headers["Location"] = location
        self.client.session.head = Mock(return_value=response)
        return response

    def test_configured_proxy_without_selected_proxy_is_visible_without_values(self):
        import db
        db.set_parameter("proxy_list", "http://private-user:private-password@first.invalid:80;http://second.invalid:80")
        db.set_parameter("proxy_list_link", "https://private-link.invalid/private-token")
        db.set_parameter("check_proxies", "True")
        self.reply(307, "https://www.vinted.co.uk/private-token?secret=private")
        with self.assertRaises(transport.CatalogueSessionUnavailable):
            self.client.set_cookies()
        message = self.log.call_args.args[0] % self.log.call_args.args[1:]
        self.assertIn("configured_proxy_count=2", message)
        self.assertIn("selected_https_proxy=False", message)
        self.assertIn("check_proxies=True", message)
        self.assertIn("environment_proxy_present=True", message)
        self.assertIn("redirect_path_category=other", message)
        for secret in ("private", "credential", "first.invalid", "second.invalid"):
            self.assertNotIn(secret, message)
        self.client.session.head.assert_called_once_with("https://www.vinted.co.uk/", timeout=(5, 10))
        self.client.session.get.assert_not_called()
        self.assertGreater(self.budget.remaining(), 59)

    def test_selected_proxy_and_read_failure_do_not_change_403_hold(self):
        self.client.session.proxies["https"] = "http://private:credential@route.invalid"
        self.reply(403)
        with patch.object(transport.sqlite3, "connect", side_effect=sqlite3.OperationalError("private-error")):
            with self.assertRaises(requests.HTTPError):
                self.client.set_cookies()
        message = self.log.call_args.args[0] % self.log.call_args.args[1:]
        self.assertIn("configured_proxy_count=-1", message)
        self.assertIn("selected_https_proxy=True", message)
        self.assertNotIn("private", message)
        self.assertGreater(self.budget.remaining(), 59)
        self.client.session.get.assert_not_called()
