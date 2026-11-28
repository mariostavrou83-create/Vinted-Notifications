"""Real cookie transport with fictional upstream replies; never a live purchase."""

import asyncio
import base64
import hashlib
import json
import sqlite3
import threading
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import requests
import test_vinted_buying as buying_tests

import search_settings
import vinted_buyer as buyer
import vinted_session_worker as worker


def token(expiry, label):
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": expiry, "test": label}).encode())
        .decode()
        .rstrip("=")
    )
    return f"test-header.{payload}.test-signature"


class MaintenanceTests(buying_tests.SessionRotationFixture, unittest.TestCase):
    transport_response = buying_tests.NativeCookieTransportTests.transport_response
    token_headers = buying_tests.NativeCookieTransportTests.token_headers

    def setUp(self):
        # Keep the real Requests cookie pipeline behind our mocked HTTP adapter.
        native_session = patch.object(buyer, "BrowserSession", requests.Session)
        native_session.start()
        self.addCleanup(native_session.stop)
        self.now = int(time.time())
        self.old_access = token(self.now + 60, "old-access")
        self.old_refresh = token(self.now + 7 * 86400, "old-refresh")
        self.new_access = token(self.now + 1900, "new-access")
        self.new_refresh = token(self.now + 7 * 86400, "new-refresh")
        self.calls = []
        self.renew_status = 200
        self.renew_error = {"error": "private-error"}
        self.identity_status = 200
        self.renewed_user = 99
        super().setUp()
        # Seed the full canonical records production exports. An accepted
        # identity read may upgrade a legacy flat view without rotating tokens.
        client = buyer.Client(self.saved()[1])
        try:
            canonical = client.exported()
        finally:
            client.session.close()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_buyer SET session=?", (buyer.encrypt(canonical),)
            )

    def native(self, adapter, prepared, **kwargs):
        path = prepared.url.removeprefix(buyer.BASE)
        self.calls.append((prepared.method, path))
        if path == "/":
            self.assertNotIn("access_token_web", prepared.headers.get("Cookie", ""))
            return self.transport_response(
                prepared,
                text='<meta name="csrf-token" content="fresh-csrf-token-0123456789">',
            )
        if path == "/web/api/auth/refresh":
            self.assertEqual(prepared.method, "POST")
            self.assertIsNone(prepared.body)
            self.assertNotIn("Content-Type", prepared.headers)
            self.assertIn(
                self.saved()[1]["cookies"]["refresh_token_web"],
                prepared.headers["Cookie"],
            )
            self.assertNotIn("Authorization", prepared.headers)
            self.assertEqual(worker.maintain_connection(), "busy")
            return self.transport_response(
                prepared,
                {} if self.renew_status == 200 else self.renew_error,
                status=self.renew_status,
                cookies=self.token_headers(self.new_access, self.new_refresh),
            )
        self.assertEqual(path, "/api/v2/users/current")
        rotated = self.new_access in prepared.headers.get("Cookie", "")
        return self.transport_response(
            prepared,
            {"user": {"id": self.renewed_user if rotated else 99}},
            status=self.identity_status,
        )

    def run_cycle(self, at=None):
        with (
            patch.object(worker.time, "time", return_value=at or self.now),
            patch.object(
                requests.adapters.HTTPAdapter,
                "send",
                autospec=True,
                side_effect=self.native,
            ),
        ):
            return worker.maintain_connection()

    def foreground_connection(self, at=None, **kwargs):
        with (
            patch.object(worker.time, "time", return_value=at or self.now),
            patch.object(
                requests.adapters.HTTPAdapter,
                "send",
                autospec=True,
                side_effect=self.native,
            ),
            buyer.exclusive(),
        ):
            return buyer.connected_client(**kwargs)

    def expire_original_identity(self):
        native = self.native

        def expired(adapter, prepared, **kwargs):
            if prepared.url.endswith("/api/v2/users/current") and (
                self.new_access not in prepared.headers.get("Cookie", "")
            ):
                self.calls.append((prepared.method, "/api/v2/users/current"))
                return self.transport_response(
                    prepared, {"error": "authentication_required"}, status=401
                )
            return native(adapter, prepared, **kwargs)

        self.native = expired

    def maintenance(self):
        with closing(search_settings.connection()) as conn:
            return dict(
                conn.execute("SELECT * FROM vinted_buyer_maintenance").fetchone()
            )

    def failure_metadata(self):
        with closing(search_settings.connection()) as conn:
            return (
                tuple(conn.execute("SELECT * FROM vinted_buyer_access").fetchone()),
                tuple(
                    conn.execute("SELECT * FROM vinted_connection_notice").fetchone()
                ),
            )

    def seed_backoff(self, *, blocked=False):
        fingerprint = hashlib.sha256(self.saved()[0]["session"]).hexdigest()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_buyer_maintenance SET session_fingerprint=?,retry_at=?,blocked=?",
                (fingerprint, self.now + 900, int(blocked)),
            )
        return fingerprint

    def controls(self):
        with closing(search_settings.connection()) as conn:
            return (
                tuple(
                    conn.execute(
                        "SELECT user_id,enabled,max_total,max_extra,pickup_mode,preferred_card_last4 FROM vinted_buyer"
                    ).fetchone()
                ),
                [tuple(r) for r in conn.execute("SELECT * FROM vinted_search_budgets")],
                [tuple(r) for r in conn.execute("SELECT * FROM vinted_buy_attempts")],
            )

    def test_foreground_401_observes_worker_backoff_without_replacing_failure(self):
        self.expire_original_identity()
        self.renew_status = 400
        controls, seal = self.controls(), self.saved()[0]["session"]
        self.assertEqual(self.run_cycle(), "cooldown")
        state, metadata = self.maintenance(), self.failure_metadata()
        self.assertEqual(state["retry_at"], self.now + 900)
        for elapsed in (8, 9, 899):
            with self.assertRaises(buyer.BuyerError) as failure:
                self.foreground_connection(self.now + elapsed)
            self.assertEqual(failure.exception.reason, "renewal_cooldown")
            self.assertEqual(failure.exception.retry_after_seconds, 900 - elapsed)
            self.assertEqual(self.maintenance(), state)
            self.assertEqual(self.failure_metadata(), metadata)
        self.assertEqual(self.saved()[0]["session"], seal)
        self.assertEqual(self.controls(), controls)
        self.assertEqual(self.calls.count(("POST", "/web/api/auth/refresh")), 1)
        self.assertEqual(self.calls.count(("GET", "/")), 1)

    def test_foreground_400_schedules_worker_and_next_owner_retry_at_900_seconds(self):
        self.expire_original_identity()
        self.renew_status = 400
        controls = self.controls()
        with self.assertRaises(buyer.BuyerError) as failure:
            self.foreground_connection()
        self.assertEqual(failure.exception.reason, "renewal_failed")
        state = self.maintenance()
        self.assertEqual(state["retry_at"], self.now + 900)
        self.assertEqual(self.run_cycle(self.now + 1), "cooldown")
        with self.assertRaises(buyer.BuyerError) as failure:
            self.foreground_connection(self.now + 899)
        self.assertEqual(failure.exception.reason, "renewal_cooldown")
        self.assertEqual(self.maintenance(), state)
        self.renew_status = 200
        client = self.foreground_connection(self.now + 900)
        client.session.close()
        self.assertEqual(self.calls.count(("POST", "/web/api/auth/refresh")), 2)
        # Accepted rotation moves the short reservation to its new saved seal.
        self.assertEqual(self.maintenance()["retry_at"], self.now + 1200)
        self.assertEqual(self.run_cycle(self.now + 901), "cooldown")
        self.assertEqual(self.controls(), controls)

    def test_foreground_401_does_not_clear_or_repeat_a_terminal_block(self):
        self.expire_original_identity()
        self.seed_backoff(blocked=True)
        state, metadata = self.maintenance(), self.failure_metadata()
        with self.assertRaises(buyer.BuyerError) as failure:
            self.foreground_connection()
        self.assertEqual(failure.exception.reason, "renewal_blocked")
        self.assertEqual(self.calls, [("GET", "/api/v2/users/current")])
        self.assertEqual(self.maintenance(), state)
        self.assertEqual(self.failure_metadata(), metadata)

    def test_verified_foreground_identity_stays_usable_during_backoff_or_block(self):
        controls, seal = self.controls(), self.saved()[0]["session"]
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                self.seed_backoff(blocked=blocked)
                state = self.maintenance()
                client = self.foreground_connection()
                client.session.close()
                self.assertEqual(self.maintenance(), state)
                self.assertEqual(self.saved()[0]["session"], seal)
                self.assertEqual(self.controls(), controls)
        self.assertEqual(self.calls, [("GET", "/api/v2/users/current")] * 2)

    def test_proactive_foreground_renewal_observes_backoff_before_bootstrap(self):
        self.seed_backoff()
        state = self.maintenance()
        with self.assertRaises(buyer.BuyerError) as failure:
            self.foreground_connection(renew_before=worker.ACCESS_MARGIN)
        self.assertEqual(failure.exception.reason, "renewal_cooldown")
        self.assertEqual(self.calls, [("GET", "/api/v2/users/current")])
        self.assertEqual(self.maintenance(), state)

    def rotate_preference_on_first_identity(self):
        normal = self.native

        def respond(adapter, prepared, **kwargs):
            if not self.calls and prepared.url.endswith("/api/v2/users/current"):
                self.calls.append((prepared.method, "/api/v2/users/current"))
                return self.transport_response(
                    prepared, {"user": {"id": 99}},
                    cookies=("display_preference=compact; Domain=www.vinted.co.uk; Path=/; Secure",),
                )
            return normal(adapter, prepared, **kwargs)

        self.native = respond

    def test_due_worker_renews_when_verified_identity_changes_only_a_preference(self):
        self.seed_separate_buyer()
        self.rotate_preference_on_first_identity()
        self.assertEqual(self.run_cycle(), "verified")
        self.assertEqual(self.calls.count(("POST", "/web/api/auth/refresh")), 1)
        self.assertEqual(self.saved()[1]["cookies"]["refresh_token_web"], self.new_refresh)

    def test_unrelated_cookie_update_honours_provider_wait_for_other_callers(self):
        self.seed_separate_buyer()
        original = self.seed_backoff()
        self.rotate_preference_on_first_identity()
        with self.assertRaises(buyer.BuyerError) as failure:
            self.foreground_connection(
                renew_before=worker.BUYER_ACCESS_MARGIN,
                _renewal_reservation=(original, self.now + 899),
            )
        self.assertEqual(failure.exception.reason, "renewal_cooldown")
        self.assertEqual(self.maintenance()["retry_at"], self.now + 900)
        self.assertNotEqual(self.maintenance()["session_fingerprint"], original)
        self.assertEqual(self.calls, [("GET", "/api/v2/users/current")])

    def test_worker_reservation_requires_its_exact_fingerprint_and_deadline(self):
        self.expire_original_identity()
        fingerprint = self.seed_backoff()
        state = self.maintenance()
        for reservation in (
            (fingerprint, self.now + 899),
            ("0" * 64, self.now + 900),
        ):
            with self.subTest(reservation=reservation):
                with self.assertRaises(buyer.BuyerError) as failure:
                    self.foreground_connection(_renewal_reservation=reservation)
                self.assertEqual(failure.exception.reason, "renewal_cooldown")
                self.assertEqual(self.maintenance(), state)
        self.seed_backoff(blocked=True)
        with self.assertRaises(buyer.BuyerError) as failure:
            self.foreground_connection(
                _renewal_reservation=(fingerprint, self.now + 900)
            )
        self.assertEqual(failure.exception.reason, "renewal_blocked")
        self.assertEqual(self.calls, [("GET", "/api/v2/users/current")] * 3)

    def test_owner_replacement_cannot_inherit_old_session_backoff(self):
        self.expire_original_identity()
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                old_fingerprint = self.seed_backoff(blocked=blocked)
                self.replacement_session()
                client = self.foreground_connection()
                client.session.close()
                self.assertNotEqual(
                    self.maintenance()["session_fingerprint"], old_fingerprint
                )
                self.assertEqual(self.maintenance()["blocked"], 0)
        self.assertEqual(self.calls.count(("POST", "/web/api/auth/refresh")), 2)

    def test_foreground_failure_cannot_defer_a_replacement_during_renewal(self):
        self.expire_original_identity()
        native = self.native
        replacement = []

        def replace(adapter, prepared, **kwargs):
            if prepared.url.endswith("/web/api/auth/refresh"):
                self.replacement_session()
                replacement.append(self.saved()[0]["session"])
            return native(adapter, prepared, **kwargs)

        self.native = replace
        self.renew_status = 400
        with self.assertRaises(buyer.BuyerError) as failure:
            self.foreground_connection()
        self.assertEqual(failure.exception.reason, "renewal_failed")
        self.assertIsNone(failure.exception.session_fingerprint)
        self.assertEqual(self.saved()[0]["session"], replacement[0])
        self.assertNotEqual(
            self.maintenance()["session_fingerprint"],
            hashlib.sha256(replacement[0]).hexdigest(),
        )

    def test_backoff_storage_error_is_sanitised_and_does_not_replace_auth_failure(self):
        fingerprint = self.seed_backoff()
        error = buyer.BuyerError(
            "Offline refusal", 400, reason="renewal_failed", stage="renewal"
        )
        with (
            patch.object(worker, "connection", side_effect=sqlite3.Error("private")),
            self.assertLogs(worker.logger, level="WARNING") as logs,
        ):
            self.assertFalse(
                worker.record_renewal_result(error, session_fingerprint=fingerprint)
            )
        self.assertNotIn("private", " ".join(logs.output))

    def test_due_connection_renews_once_and_keeps_purchase_controls(self):
        before = self.controls()
        with self.assertLogs("vinted_buyer", level="INFO") as logs:
            self.assertEqual(self.run_cycle(), "verified")
        self.assertEqual(
            self.calls,
            [
                ("GET", "/api/v2/users/current"),
                ("GET", "/"),
                ("POST", "/web/api/auth/refresh"),
                ("GET", "/api/v2/users/current"),
            ],
        )
        self.assertEqual(
            self.saved()[1]["cookies"]["refresh_token_web"], self.new_refresh
        )
        self.assertEqual(self.controls(), before)
        self.assertNotIn(self.new_access, " ".join(logs.output))
        self.assertEqual(self.run_cycle(), "cooldown")
        self.assertEqual(self.run_cycle(self.now + 300), "fresh")
        self.assertEqual(len(self.calls), 4)

    def test_idle_health_check_verifies_account_without_checkout_and_is_rate_limited(
        self,
    ):
        before = self.controls()
        with (
            patch.object(worker.time, "time", return_value=self.now),
            patch.object(
                requests.adapters.HTTPAdapter,
                "send",
                autospec=True,
                side_effect=self.native,
            ),
        ):
            self.assertEqual(worker.check_account_health(), "verified")
            self.assertEqual(worker.check_account_health(), "fresh")
        self.assertEqual(self.calls, [("GET", "/api/v2/users/current")])
        self.assertEqual(self.controls(), before)

    def test_idle_health_check_cannot_bypass_renewal_backoff(self):
        self.seed_backoff()
        with (
            patch.object(worker.time, "time", return_value=self.now),
            patch.object(buyer, "connected_client") as connect,
        ):
            self.assertEqual(worker.check_account_health(), "cooldown")
        connect.assert_not_called()

    def seed_separate_buyer(self):
        from vinted_accounts import MARKER

        with closing(search_settings.connection()) as conn, conn:
            conn.execute("INSERT INTO parameters(key,value) VALUES (?, '1')", (MARKER,))

    def test_separate_buyer_renews_earlier_and_keeps_verified_identity_on_generic_refusal(self):
        self.seed_separate_buyer()
        saved = self.saved()[1]
        self.old_access = token(self.now + 1800, "buyers-earlier-renewal")
        saved["cookies"]["access_token_web"] = self.old_access
        for cookie in saved["cookie_records"]:
            if cookie["name"] == "access_token_web":
                cookie.update(value=self.old_access, expires=self.now + 1800)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET session=?", (buyer.encrypt(saved),))
        self.assertFalse(worker.due(saved, self.now))
        self.renew_status = 400
        self.assertEqual(self.run_cycle(), "cooldown")
        self.assertEqual(self.calls, [
            ("GET", "/api/v2/users/current"),
            ("GET", "/"),
            ("POST", "/web/api/auth/refresh"),
        ])
        self.assertEqual(self.saved()[0]["verified_at"], self.now)
        with closing(search_settings.connection()) as conn:
            access = conn.execute("SELECT stage,reason,http_status FROM vinted_buyer_access").fetchone()
            self.assertEqual(tuple(access), ("identity", "connected", 200))
        self.assertEqual(self.maintenance()["retry_at"], self.now + 900)
        self.assertEqual(self.run_cycle(self.now + 899), "cooldown")
        self.renew_status = 200
        self.assertEqual(self.run_cycle(self.now + 900), "verified")

    def test_recent_verified_buyer_gets_one_earlier_retry_after_actual_identity_rejection(self):
        self.seed_separate_buyer()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET verified_at=?", (self.now - 60,))
        self.expire_original_identity()
        self.renew_status = 400
        with self.assertRaises(buyer.BuyerError):
            self.foreground_connection()
        self.assertEqual(self.maintenance()["retry_at"], self.now + 60)
        self.assertEqual(buyer.settings()["connection_health"]["state"], "recovering")
        with closing(search_settings.connection()) as conn:
            import vinted_connection_notices as notices
            notice = dict(conn.execute("SELECT * FROM vinted_connection_notice").fetchone())
            self.assertEqual(notices.warning_level(notice, self.now), 1)
            self.assertIn("wait for the result", notices.warning_text(notice))
        self.assertEqual(self.run_cycle(self.now + 59), "cooldown")
        with patch.object(worker, "due", return_value=False):
            self.assertEqual(self.run_cycle(self.now + 60), "cooldown")
        self.assertEqual(buyer.settings()["connection_health"]["state"], "recovering")
        self.assertEqual(self.maintenance()["retry_at"], self.now + 960)
        self.assertEqual(self.run_cycle(self.now + 960), "cooldown")
        self.assertEqual(buyer.settings()["connection_health"]["state"], "recovering")
        self.assertEqual(self.run_cycle(self.now + 1860), "cooldown")
        self.assertEqual(buyer.settings()["connection_health"]["state"], "reconnect_required")
        self.renew_status = 200
        self.assertEqual(self.run_cycle(self.now + 2760), "verified")

    def test_pending_buyer_recovers_when_expiry_would_otherwise_skip_renewal(self):
        self.seed_separate_buyer()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET verified_at=?", (self.now - 60,))
        self.expire_original_identity()
        self.renew_status = 400
        with self.assertRaises(buyer.BuyerError):
            self.foreground_connection()
        self.renew_status = 200
        with patch.object(worker, "due", return_value=False):
            self.assertEqual(self.run_cycle(self.now + 60), "verified")
        self.assertEqual(self.saved()[0]["verified_at"], self.now + 60)
        self.assertEqual(buyer.settings()["connection_health"]["state"], "verified")

    def test_v38_upgrade_adds_pending_recovery_to_both_existing_roles(self):
        tables = ("vinted_connection_notice", "vinted_seller_connection_notice")
        with closing(search_settings.connection()) as conn, conn:
            for table in tables:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN recovery_pending")
            conn.execute("UPDATE parameters SET value='38' WHERE key='msj_search_schema'")
        self.assertTrue(search_settings.ensure_schema())
        self.assertIsNone(search_settings.ensure_schema())
        with closing(search_settings.connection()) as conn:
            for table in tables:
                self.assertEqual(conn.execute(f"SELECT recovery_pending FROM {table} WHERE id=1").fetchone()[0], 0)

    def idle_probe(self, at):
        with (
            patch.object(worker.time, "time", return_value=at),
            patch.object(requests.adapters.HTTPAdapter, "send", autospec=True, side_effect=self.native),
        ):
            return worker.check_account_health()

    def test_one_identity_only_check_during_generic_proactive_renewal_cooldown(self):
        self.seed_separate_buyer()
        self.renew_status = 400
        self.assertEqual(self.run_cycle(), "cooldown")
        cooldown = self.maintenance()
        self.calls.clear()

        def rotate(adapter, prepared, **kwargs):
            self.calls.append((prepared.method, prepared.url.removeprefix(buyer.BASE)))
            return self.transport_response(
                prepared, {"user": {"id": 99}},
                cookies=self.token_headers(self.new_access, self.new_refresh),
            )

        self.native = rotate
        self.assertEqual(self.idle_probe(self.now + 301), "verified")
        self.assertEqual(self.maintenance()["retry_at"], cooldown["retry_at"])
        current_seal = self.saved()[0]["session"]
        self.assertEqual(self.maintenance()["session_fingerprint"], hashlib.sha256(current_seal).hexdigest())
        self.assertNotEqual(self.maintenance()["session_fingerprint"], cooldown["session_fingerprint"])
        self.assertEqual(self.idle_probe(self.now + 602), "cooldown")
        self.assertEqual(self.run_cycle(self.now + 603), "cooldown")
        self.assertEqual(self.calls, [("GET", "/api/v2/users/current")])

    def test_provider_retry_after_prevents_identity_probe(self):
        self.seed_separate_buyer()
        self.renew_status = 400
        native = self.native

        def delayed(adapter, prepared, **kwargs):
            response = native(adapter, prepared, **kwargs)
            if prepared.url.endswith("/web/api/auth/refresh"):
                response.headers["Retry-After"] = "1200"
            return response

        self.native = delayed
        self.assertEqual(self.run_cycle(), "cooldown")
        self.calls.clear()
        self.assertEqual(self.idle_probe(self.now + 301), "cooldown")
        self.assertEqual(self.maintenance()["retry_at"], self.now + 1200)
        self.assertEqual(self.calls, [])

    def test_separate_buyer_keeps_true_identity_rejection_and_provider_wait(self):
        self.seed_separate_buyer()
        self.expire_original_identity()
        self.renew_status = 400
        native = self.native

        def with_provider_wait(adapter, prepared, **kwargs):
            response = native(adapter, prepared, **kwargs)
            if prepared.url.endswith("/web/api/auth/refresh"):
                response.headers["Retry-After"] = "1200"
            return response

        self.native = with_provider_wait
        self.assertEqual(self.run_cycle(), "cooldown")
        self.assertEqual(self.saved()[0]["verified_at"], 1)
        self.assertEqual(self.maintenance()["retry_at"], self.now + 1200)
        self.assertEqual(self.run_cycle(self.now + 1199), "cooldown")
        with closing(search_settings.connection()) as conn:
            notice = conn.execute("SELECT identity_rejected FROM vinted_connection_notice").fetchone()
            self.assertEqual(notice[0], 1)
        self.assertEqual(self.calls.count(("POST", "/web/api/auth/refresh")), 1)

    def test_idle_health_check_detects_revocation_with_fresh_expiry_metadata(self):
        with closing(search_settings.connection()) as conn, conn:
            saved = self.saved()[1]
            for cookie in saved["cookie_records"]:
                if cookie["name"] == "access_token_web":
                    cookie["value"] = token(self.now + 3600, "revoked-access")
                    saved["cookies"]["access_token_web"] = cookie["value"]
            conn.execute("UPDATE vinted_buyer SET session=?", (buyer.encrypt(saved),))
        self.identity_status = 401
        self.renew_status = 400
        self.renew_error = {"error": "invalid_grant"}
        with (
            patch.object(worker.time, "time", return_value=self.now),
            patch.object(
                requests.adapters.HTTPAdapter,
                "send",
                autospec=True,
                side_effect=self.native,
            ),
        ):
            self.assertEqual(worker.check_account_health(), "unavailable")
        with closing(search_settings.connection()) as conn:
            notice = conn.execute(
                "SELECT reason,http_status FROM vinted_connection_notice"
            ).fetchone()
        self.assertEqual(tuple(notice), ("refresh_rejected", 400))
        self.assertFalse(
            any("checkout" in path or "payment" in path for _, path in self.calls)
        )

    def test_longest_cooldown_recovers_before_the_original_access_cookie_expires(self):
        self.old_access = "offline-opaque-access-still-valid-0123456789"
        self.new_access = token(self.now + 7200, "longer-renewed-access")
        _, saved = self.saved()
        for cookie in saved["cookie_records"]:
            if cookie["name"] == "access_token_web":
                cookie.update(value=self.old_access, expires=self.now + 1200)
                saved["cookies"][cookie["name"]] = self.old_access
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET session=?", (buyer.encrypt(saved),))
        before = self.controls()
        present_on_identity_reads = []
        native = self.native

        def record_account_cookie(adapter, prepared, **kwargs):
            if prepared.url.endswith("/api/v2/users/current"):
                present_on_identity_reads.append(
                    self.old_access in prepared.headers.get("Cookie", "")
                )
            return native(adapter, prepared, **kwargs)

        self.native = record_account_cookie
        self.renew_status = 400
        with self.assertLogs("vinted_session_worker", level="INFO") as logs:
            self.assertEqual(self.run_cycle(), "cooldown")
        due_line = next(line for line in logs.output if "due access_remaining" in line)
        self.assertIn("access_remaining_seconds=1200", due_line)
        self.assertIn("refresh_due=False", due_line)
        self.assertIn("access_margin_seconds=1200", due_line)
        self.assertNotIn(self.old_access, due_line)
        self.assertNotIn(self.old_refresh, due_line)
        self.assertEqual(self.run_cycle(self.now + 899), "cooldown")
        self.assertEqual(len(self.calls), 3)
        self.renew_status = 200
        self.assertEqual(self.run_cycle(self.now + 900), "verified")
        # Both pre-renewal identity reads genuinely sent the still-valid original
        # cookie; the final identity read authenticated with its accepted rotation.
        self.assertEqual(present_on_identity_reads, [True, True, False])
        self.assertEqual(self.controls(), before)
        self.assertEqual(self.run_cycle(self.now + 1200), "fresh")
        self.assertEqual(len(self.calls), 7)

    def test_short_lived_accepted_credentials_do_not_trigger_each_60_second_tick(self):
        self.new_access = token(self.now + 900, "short-lived-renewed-access")
        before = self.controls()
        self.assertEqual(self.run_cycle(), "verified")
        self.assertLess(
            worker.session_cookie_expiry(self.saved()[1], "access_token_web"),
            self.now + worker.ACCESS_MARGIN,
        )
        for elapsed in (60, 120, 240, 299):
            self.assertEqual(self.run_cycle(self.now + elapsed), "cooldown")
        self.assertEqual(len(self.calls), 4)
        self.new_access = token(self.now + 7200, "long-lived-next-access")
        self.assertEqual(self.run_cycle(self.now + 300), "verified")
        self.assertEqual(self.run_cycle(self.now + 600), "fresh")
        self.assertEqual(len(self.calls), 8)
        self.assertEqual(self.controls(), before)

    def test_unknown_400_cools_down_across_ticks_then_retries_the_same_session(self):
        self.renew_status = 400
        original = self.saved()[0]["session"]
        before = self.controls()
        with self.assertLogs(level="INFO") as logs:
            self.assertEqual(self.run_cycle(), "cooldown")
            self.assertEqual(self.run_cycle(self.now + 899), "cooldown")
        self.assertEqual(self.saved()[0]["session"], original)
        self.assertEqual(self.controls(), before)
        self.assertEqual(len(self.calls), 3)
        self.assertNotIn("private-error", " ".join(logs.output))
        self.renew_status = 200
        self.assertEqual(self.run_cycle(self.now + 900), "verified")
        self.assertEqual(len(self.calls), 7)
        self.assertEqual(self.controls(), before)

    def test_repeated_unknown_400_remains_limited_to_one_attempt_per_15_minutes(self):
        self.renew_status = 400
        original = self.saved()[0]["session"]
        self.assertEqual(self.run_cycle(), "cooldown")
        self.assertEqual(self.run_cycle(self.now + 900), "cooldown")
        # Re-entering the worker does not lose its persistent cooldown.
        self.assertEqual(self.run_cycle(self.now + 1799), "cooldown")
        self.assertEqual(len(self.calls), 6)
        self.assertEqual(self.saved()[0]["session"], original)
        self.assertEqual(self.controls()[2], [])

    def test_explicit_refresh_rejection_remains_blocked_until_connection_changes(self):
        self.renew_status = 400
        self.renew_error = {"error": "invalid_grant"}
        original = self.saved()[0]["session"]
        self.assertEqual(self.run_cycle(), "blocked")
        self.assertEqual(self.run_cycle(self.now + 3600), "blocked")
        self.assertEqual(self.saved()[0]["session"], original)
        self.assertEqual(len(self.calls), 3)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_buyer SET session=?", (buyer.encrypt(self.saved()[1]),)
            )
        self.renew_status = 200
        self.assertEqual(self.run_cycle(), "verified")

    def test_other_terminal_errors_do_not_inherit_ambiguous_400_cooldown(self):
        for reason, stage, status in (
            ("refresh_rejected", "renewal", 400),
            ("credentials", "renewal", 400),
            ("account_restricted", "renewal", 400),
            ("security_challenge", "renewal", 400),
            ("account_changed", "identity", 400),
            ("renewal_failed", "renewal", 422),
            ("renewal_failed", "identity", 400),
        ):
            with self.subTest(reason=reason, stage=stage, status=status):
                with closing(search_settings.connection()) as conn, conn:
                    conn.execute(
                        "UPDATE vinted_buyer_maintenance SET session_fingerprint=NULL,retry_at=0,blocked=0"
                    )
                error = buyer.BuyerError(
                    "Offline fixed error", status, reason=reason, stage=stage
                )
                error.session_fingerprint = hashlib.sha256(
                    self.saved()[0]["session"]
                ).hexdigest()
                with patch.object(buyer, "connected_client", side_effect=error) as call:
                    self.assertEqual(self.run_cycle(), "blocked")
                    self.assertEqual(self.run_cycle(self.now + 3600), "blocked")
                call.assert_called_once()

    def replacement_session(self):
        _, saved = self.saved()
        for cookie in saved["cookie_records"]:
            if cookie["name"] == "access_token_web":
                cookie["value"] = token(self.now + 3600, "replacement-access")
                saved["cookies"][cookie["name"]] = cookie["value"]
        sealed = buyer.encrypt(saved)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET session=?", (sealed,))
        return sealed

    def test_missing_error_metadata_can_only_block_the_unchanged_original_session(self):
        error = buyer.BuyerError(
            "Fixed offline rejection", 400, reason="refresh_rejected", stage="renewal"
        )
        fingerprint = hashlib.sha256(self.saved()[0]["session"]).hexdigest()
        with patch.object(buyer, "connected_client", side_effect=error):
            self.assertEqual(self.run_cycle(), "blocked")
        self.assertEqual(
            self.maintenance_state(),
            (1, fingerprint, self.now + worker.RETRY_DELAY, 1),
        )
        self.assertEqual(self.calls, [])

    def test_failed_maintenance_with_no_reference_cannot_block_a_replacement(self):
        original = self.saved()[0]["session"]
        original_fingerprint = hashlib.sha256(original).hexdigest()
        replacement = []
        native = self.native
        self.renew_status = 400

        def replace_during_renewal(adapter, prepared, **kwargs):
            if prepared.url.endswith("/web/api/auth/refresh"):
                replacement.append(self.replacement_session())
            return native(adapter, prepared, **kwargs)

        self.native = replace_during_renewal
        self.assertEqual(self.run_cycle(), "session_changed")
        self.assertEqual(self.saved()[0]["session"], replacement[0])
        self.assertEqual(
            self.maintenance_state(),
            (1, original_fingerprint, self.now + worker.RETRY_DELAY, 0),
        )
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.run_cycle(), "fresh")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.controls()[2], [])

    def test_stale_failure_reference_cannot_block_a_replacement(self):
        original_fingerprint = hashlib.sha256(self.saved()[0]["session"]).hexdigest()
        error = buyer.BuyerError(
            "Fixed offline CAS failure", reason="saved_session", stage="saved_session"
        )
        error.session_fingerprint = original_fingerprint
        replacement = []

        def replaced(**kwargs):
            replacement.append(self.replacement_session())
            raise error

        with patch.object(buyer, "connected_client", side_effect=replaced):
            self.assertEqual(self.run_cycle(), "session_changed")
        self.assertEqual(self.saved()[0]["session"], replacement[0])
        self.assertEqual(
            self.maintenance_state(),
            (1, original_fingerprint, self.now + worker.RETRY_DELAY, 0),
        )
        self.assertEqual(self.run_cycle(), "fresh")
        self.assertEqual(self.calls, [])

    def test_successful_connection_cannot_apply_its_cooldown_to_a_replacement(self):
        connected = buyer.connected_client
        replacement = []
        accepted_fingerprint = []

        def replaced_after_connection(**kwargs):
            client = connected(**kwargs)
            accepted_fingerprint.append(
                hashlib.sha256(client._verified_session[1]).hexdigest()
            )
            replacement.append(self.replacement_session())
            return client

        with patch.object(
            buyer, "connected_client", side_effect=replaced_after_connection
        ):
            self.assertEqual(self.run_cycle(), "session_changed")
        self.assertEqual(self.saved()[0]["session"], replacement[0])
        self.assertEqual(
            self.maintenance_state(),
            (1, accepted_fingerprint[0], self.now + worker.RETRY_DELAY, 0),
        )
        self.assertNotEqual(
            accepted_fingerprint[0], hashlib.sha256(replacement[0]).hexdigest()
        )
        self.assertEqual(self.run_cycle(), "fresh")
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.controls()[2], [])

    def test_due_maintenance_runs_before_the_first_startup_sleep(self):
        _, saved = self.saved()
        # The JWT is still fresh, but Requests stops sending the cookie sooner.
        # Startup must schedule from that earlier cookie expiry.
        for cookie in saved["cookie_records"]:
            if cookie["name"] == "access_token_web":
                cookie["value"] = token(self.now + 3600, "longer-jwt-access")
                cookie["expires"] = self.now + 60
                saved["cookies"]["access_token_web"] = cookie["value"]
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET session=?", (buyer.encrypt(saved),))
        events = []

        async def thread_call(function, **kwargs):
            if function is worker.maintain_connection:
                self.assertEqual(kwargs, {"wait_seconds": worker.MAINTENANCE_LOCK_WAIT})
                events.append(self.run_cycle())
            else:
                self.assertIs(function, worker.check_account_health)
                self.assertEqual(function(), "fresh")

        async def sleep(seconds):
            self.assertEqual(seconds, 60)
            events.append("sleep")
            raise asyncio.CancelledError

        with (
            patch.object(worker.asyncio, "to_thread", side_effect=thread_call),
            patch.object(worker.asyncio, "sleep", side_effect=sleep),
            self.assertRaises(asyncio.CancelledError),
            self.assertLogs("vinted_session_worker", level="INFO") as logs,
        ):
            asyncio.run(worker.run())
        self.assertEqual(events, ["verified", "sleep"])
        self.assertEqual(len(self.calls), 4)
        startup = next(line for line in logs.output if "worker started" in line)
        self.assertIn("interval=60s", startup)
        self.assertIn("access_margin_seconds=1200", startup)
        self.assertIn("network_retry_seconds=300", startup)
        self.assertIn("renewal_retry_seconds=900", startup)
        self.assertNotIn(saved["cookies"]["access_token_web"], startup)

    def test_unexpected_tick_failure_does_not_stop_the_background_worker(self):
        calls = []

        async def thread_call(function, **kwargs):
            calls.append(function)
            if len(calls) == 1:
                raise RuntimeError("private-error")
            return "fresh"

        sleeps = 0

        async def sleep(_seconds):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 2:
                raise asyncio.CancelledError

        with (
            patch.object(worker.asyncio, "to_thread", side_effect=thread_call),
            patch.object(worker.asyncio, "sleep", side_effect=sleep),
            self.assertRaises(asyncio.CancelledError),
            self.assertLogs(worker.logger, level="WARNING") as logs,
        ):
            asyncio.run(worker.run())
        self.assertEqual(
            calls,
            [
                worker.maintain_connection,
                worker.maintain_connection,
                worker.check_account_health,
            ],
        )
        self.assertNotIn("private-error", " ".join(logs.output))

    def test_startup_does_not_clear_an_existing_terminal_block(self):
        fingerprint = hashlib.sha256(self.saved()[0]["session"]).hexdigest()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_buyer_maintenance SET session_fingerprint=?,blocked=1",
                (fingerprint,),
            )
        self.assertEqual(self.run_cycle(), "blocked")
        self.assertEqual(self.calls, [])

    def maintenance_state(self):
        with closing(search_settings.connection()) as conn:
            return tuple(
                conn.execute("SELECT * FROM vinted_buyer_maintenance").fetchone()
            )

    def test_fresh_ambiguous_check_adopts_cooldown_only_for_its_exact_session(self):
        original = self.saved()[0]["session"]
        fingerprint = hashlib.sha256(original).hexdigest()
        before = self.controls()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_buyer_maintenance SET session_fingerprint=?,blocked=1",
                (fingerprint,),
            )
        error = buyer.BuyerError(
            "Fixed offline failure", 400, reason="renewal_failed", stage="renewal"
        )
        with patch.object(worker.time, "time", return_value=self.now):
            self.assertTrue(
                worker.note_ambiguous_failure(error, session_fingerprint=fingerprint)
            )
        self.assertEqual(self.maintenance_state(), (1, fingerprint, self.now + 900, 0))
        self.assertEqual(self.saved()[0]["session"], original)
        self.assertEqual(self.controls(), before)
        self.assertEqual(self.run_cycle(self.now + 899), "cooldown")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.run_cycle(self.now + 900), "verified")

    def test_failure_adoption_rejects_other_errors_or_a_newer_session(self):
        fingerprint = hashlib.sha256(self.saved()[0]["session"]).hexdigest()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_buyer_maintenance SET session_fingerprint=?,retry_at=12,blocked=1",
                (fingerprint,),
            )
        before = self.maintenance_state()
        for reason, stage, status in (
            ("refresh_rejected", "renewal", 400),
            ("credentials", "renewal", 400),
            ("security_challenge", "renewal", 400),
            ("account_restricted", "renewal", 400),
            ("renewal_failed", "identity", 400),
            ("renewal_failed", "renewal", 422),
        ):
            error = buyer.BuyerError(
                "Fixed offline failure", status, reason=reason, stage=stage
            )
            self.assertFalse(
                worker.note_ambiguous_failure(error, session_fingerprint=fingerprint)
            )
            self.assertEqual(self.maintenance_state(), before)
        error = buyer.BuyerError(
            "Fixed offline failure", 400, reason="renewal_failed", stage="renewal"
        )
        for invalid in (None, "", "not-a-fingerprint", "f" * 63, "g" * 64, "0" * 64):
            self.assertFalse(
                worker.note_ambiguous_failure(error, session_fingerprint=invalid)
            )
            self.assertEqual(self.maintenance_state(), before)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_buyer SET session=?", (buyer.encrypt(self.saved()[1]),)
            )
        self.assertFalse(
            worker.note_ambiguous_failure(error, session_fingerprint=fingerprint)
        )
        self.assertEqual(self.maintenance_state(), before)
        self.assertEqual(self.calls, [])

    def test_failure_adoption_never_competes_with_an_active_buyer_operation(self):
        fingerprint = hashlib.sha256(self.saved()[0]["session"]).hexdigest()
        before = self.maintenance_state()
        error = buyer.BuyerError(
            "Fixed offline failure", 400, reason="renewal_failed", stage="renewal"
        )
        with buyer.exclusive():
            self.assertFalse(
                worker.note_ambiguous_failure(error, session_fingerprint=fingerprint)
            )
        self.assertEqual(self.maintenance_state(), before)
        self.assertEqual(self.calls, [])

    def assert_access_probe_recovers(self, role):
        from finder_connections import gate
        from vinted_accounts import account_scope, account_table, preserve_seller
        from vinted_connection_notices import warning_level

        with closing(search_settings.connection()) as conn, conn:
            preserve_seller(conn)
            other = "seller" if role == "buyer" else "buyer"
            conn.execute(f"UPDATE vinted_{other} SET user_id='100' WHERE id=1")
            conn.execute(f"UPDATE vinted_{role} SET verified_at=? WHERE id=1", (self.now - 10,))
        self.expire_original_identity()
        controls = self.controls()
        with account_scope(role), closing(search_settings.connection()) as conn:
            def notice():
                return dict(conn.execute(f"SELECT * FROM {account_table('vinted_connection_notice')}").fetchone())

            with self.assertRaises(buyer.BuyerError):
                self.foreground_connection(allow_refresh=False, solve_challenges=False)
            self.assertEqual(self.calls, [("GET", "/api/v2/users/current")])
            self.assertIn(role, gate(conn)[0])
            self.assertEqual(buyer.settings()["connection_health"]["state"], "recovering")
            self.renew_status = 400
            self.assertEqual(self.run_cycle(self.now + 1), "cooldown")
            self.assertEqual((notice()["stage"], warning_level(notice(), self.now + 1)), ("renewal", 1))
            with self.assertRaises(buyer.BuyerError):
                self.foreground_connection(self.now + 10, allow_refresh=False, solve_challenges=False)
            self.assertEqual((notice()["stage"], notice()["checked"]), ("renewal", self.now + 1))
            self.assertEqual(self.run_cycle(self.now + 60), "cooldown")
            self.renew_status = 200
            self.assertEqual(self.run_cycle(self.now + 61), "verified")
            self.assertEqual(buyer.settings()["connection_health"]["state"], "verified")
            self.assertNotIn(role, gate(conn)[0])
        self.assertEqual(self.controls(), controls)
        self.assertEqual(self.calls.count(("POST", "/web/api/auth/refresh")), 2)

    def test_buyer_home_read_waits_for_ordinary_renewal(self):
        self.assert_access_probe_recovers("buyer")

    def test_seller_home_read_waits_for_ordinary_renewal(self):
        self.assert_access_probe_recovers("seller")

    def test_background_wait_yields_to_an_owner_and_does_not_register_as_a_purchase(self):
        from vinted_buyer_priority import purchase_waiter, purchase_waiting
        with buyer.exclusive(wait_seconds=worker.MAINTENANCE_LOCK_WAIT, background=True):
            self.assertFalse(purchase_waiting())
        with purchase_waiter():
            self.assertEqual(worker.maintain_connection(wait_seconds=worker.MAINTENANCE_LOCK_WAIT), "busy")
        self.assertFalse(self.calls)

    def test_seller_proactive_refusal_keeps_verified_identity_and_its_own_probe(self):
        from vinted_accounts import account_key, account_scope, preserve_seller
        with closing(search_settings.connection()) as conn, conn:
            preserve_seller(conn)
        self.renew_status = 400
        with account_scope("seller"), closing(search_settings.connection()) as conn:
            self.assertEqual(self.run_cycle(), "cooldown")
            self.assertEqual(buyer.settings()["connection_health"]["state"], "verified")
            self.assertIsNotNone(conn.execute("SELECT 1 FROM parameters WHERE key=?",
                                              (account_key(worker.PROBE_RESERVATION_KEY),)).fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM parameters WHERE key=?",
                                           (worker.PROBE_RESERVATION_KEY,)).fetchone())

    def test_terminal_refusal_survives_unrelated_cookie_changes(self):
        from vinted_connection_notices import record_failure

        self.seed_separate_buyer()
        old_hash = self.seed_backoff(blocked=True)
        row, saved = self.saved()
        record_failure(buyer.BuyerError("Rejected", 401, reason="refresh_rejected", stage="renewal"), old_hash)
        client = buyer.Client(saved)
        try:
            client.bind_verified_session(row["user_id"], row["session"], saved)
            client.session.cookies.set("offline_preference", "1", domain="www.vinted.co.uk", path="/")
            client.persist_session()
        finally:
            client.session.close()
        new_hash = hashlib.sha256(self.saved()[0]["session"]).hexdigest()
        self.assertNotEqual(old_hash, new_hash)
        self.assertEqual(self.maintenance()["session_fingerprint"], new_hash)
        with closing(search_settings.connection()) as conn:
            self.assertEqual(conn.execute("SELECT session_fingerprint FROM vinted_connection_notice").fetchone()[0], new_hash)
        self.assertEqual(self.run_cycle(self.now + 1000), "blocked")
        self.assertFalse(self.calls)

    def test_accepted_rotations_survive_three_days_with_no_new_login(self):
        self.seed_separate_buyer()
        controls = self.controls()
        for half_hour in range(145):
            at = self.now + half_hour * 1800
            self.new_access = token(at + 3600, f"access-{half_hour}")
            self.new_refresh = token(at + 7 * 86400, f"refresh-{half_hour}")
            self.assertEqual(self.run_cycle(at), "verified")
            self.assertEqual(self.saved()[1]["cookies"]["refresh_token_web"], self.new_refresh)
        self.assertEqual(self.calls.count(("POST", "/web/api/auth/refresh")), 145)
        self.assertEqual(self.controls(), controls)

    def test_rotations_use_latest_saved_tokens_over_simulated_hour(self):
        self.assertEqual(self.run_cycle(), "verified")
        first = self.new_refresh
        self.new_access = token(self.now + 3600, "second-access")
        self.new_refresh = token(self.now + 8 * 86400, "second-refresh")
        self.assertEqual(self.run_cycle(self.now + 1800), "verified")
        self.assertNotEqual(self.saved()[1]["cookies"]["refresh_token_web"], first)
        self.assertEqual(self.run_cycle(self.now + 2100), "fresh")
        self.new_access = token(self.now + 5700, "third-access")
        self.new_refresh = token(self.now + 9 * 86400, "third-refresh")
        self.assertEqual(self.run_cycle(self.now + 3600), "verified")
        self.assertEqual(len(self.calls), 12)
        self.assertEqual(self.controls()[2], [])

    def test_missing_unverified_fresh_or_unknown_session_makes_no_request(self):
        for change in ({"verified_at": None}, {"session": None}):
            row, _ = self.saved()
            with closing(search_settings.connection()) as conn, conn:
                for key, value in change.items():
                    conn.execute(f"UPDATE vinted_buyer SET {key}=?", (value,))
            self.assertEqual(self.run_cycle(), "idle")
            with closing(search_settings.connection()) as conn, conn:
                for key in change:
                    conn.execute(f"UPDATE vinted_buyer SET {key}=?", (row[key],))
        for access, refresh in (
            (token(self.now + 3600, "fresh"), self.old_refresh),
            ("opaque-token", "opaque-refresh"),
            (self.old_access, ""),
        ):
            saved = {
                "cookies": {"access_token_web": access, "refresh_token_web": refresh}
            }
            with closing(search_settings.connection()) as conn, conn:
                conn.execute(
                    "UPDATE vinted_buyer SET session=?", (buyer.encrypt(saved),)
                )
            self.assertEqual(self.run_cycle(), "fresh")
        self.assertEqual(self.calls, [])

    def test_transient_refusal_observes_cooldown_then_retries(self):
        self.identity_status = 429
        self.assertEqual(self.run_cycle(), "cooldown")
        self.assertEqual(self.run_cycle(self.now + 899), "cooldown")
        self.assertEqual(len(self.calls), 1)
        self.identity_status = 200
        self.assertEqual(self.run_cycle(self.now + 900), "verified")

    def test_lock_skips_busy_buyer_without_requests_or_state_changes(self):
        with buyer.exclusive():
            self.assertEqual(self.run_cycle(), "busy")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.run_cycle(), "verified")

    def test_interactive_lock_waits_for_maintenance_and_times_out_safely(self):
        entered = threading.Event()
        release = threading.Event()

        def holding():
            with buyer.exclusive():
                entered.set()
                release.wait(1)

        thread = threading.Thread(target=holding)
        thread.start()
        self.assertTrue(entered.wait(1))
        try:
            with (
                self.assertRaises(buyer.BuyerError) as error,
                buyer.exclusive(wait_seconds=0.01),
            ):
                self.fail("Maintenance still holds the buyer lock")
            self.assertEqual(error.exception.reason, "busy")
            timer = threading.Timer(0.05, release.set)
            timer.start()
            with buyer.exclusive(wait_seconds=0.5):
                self.assertTrue(release.is_set())
            timer.join()
        finally:
            release.set()
            thread.join(1)
        self.assertFalse(thread.is_alive())

    def test_changed_identity_cannot_become_a_verified_connection(self):
        self.renewed_user = 100
        self.assertEqual(self.run_cycle(), "blocked")
        row, saved = self.saved()
        self.assertEqual((row["user_id"], row["verified_at"]), ("99", 1))
        self.assertEqual(saved["cookies"]["refresh_token_web"], self.new_refresh)
        self.assertEqual(self.run_cycle(self.now + 3600), "blocked")

    def test_recent_rotation_on_identity_read_does_not_refresh_again(self):
        original = self.native

        def rotated(adapter, prepared, **kwargs):
            if prepared.url.endswith("/users/current"):
                self.calls.append((prepared.method, "/api/v2/users/current"))
                return self.transport_response(
                    prepared,
                    {"user": {"id": 99}},
                    cookies=self.token_headers(self.new_access, self.new_refresh),
                )
            return original(adapter, prepared, **kwargs)

        with (
            patch.object(worker.time, "time", return_value=self.now),
            patch.object(
                requests.adapters.HTTPAdapter,
                "send",
                autospec=True,
                side_effect=rotated,
            ),
        ):
            self.assertEqual(worker.maintain_connection(), "verified")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(
            self.saved()[1]["cookies"]["access_token_web"], self.new_access
        )

    def test_version_18_upgrade_preserves_account_and_budget_settings(self):
        before = self.controls()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("DROP TABLE vinted_buyer_maintenance")
            conn.execute(
                "UPDATE parameters SET value='18' WHERE key='msj_search_schema'"
            )
        self.assertIsNotNone(search_settings.ensure_schema())
        self.assertEqual(self.controls(), before)
        self.assertEqual(self.run_cycle(), "verified")
        self.assertIsNone(search_settings.ensure_schema())
