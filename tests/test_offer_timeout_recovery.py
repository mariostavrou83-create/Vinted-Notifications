"""Local incident recovery cannot send or reopen unrelated pauses."""
import json
import os
import unittest
from unittest.mock import patch

import search_settings
import vinted_accounts
import vinted_offer_timeout_recovery as recovery
import vinted_offers as offers
from test_search_controls import DatabaseFixture

NOW = 2_000_000_000


class BrowserRecoveryTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        conn = search_settings.connection()
        self.addCleanup(conn.close)
        self.conn = conn
        with conn:
            conn.execute("UPDATE vinted_buyer SET user_id='111',session=?,verified_at=? WHERE id=1",
                         (b"offline", NOW - 1200))
            conn.execute(
                """UPDATE vinted_offer_settings SET account_id='111',mode='paused',pause_reason='shape',
                history='three_months',priority_since=?,since=?,next_send=?,next_scan=?,
                scan_page=7,scan_watermark=?,scan_latest=? WHERE id=1""",
                (NOW - 2000, NOW - 80000, NOW + 100, NOW + 50, NOW - 500, NOW - 50),
            )
            self.pairs = []
            for i, instant in enumerate((NOW - 900, NOW - 100)):
                job = self.add_job(str(700 + i))
                offers.event(conn, "live", now=instant - 10)
                offers.event(conn, "paused", "shape", now=instant + 0.4)
                self.pairs.append([job, instant])
            self.unrelated = self.add_job("900")
        self.first = self.pairs[0][0]
        env = patch.dict(os.environ, {recovery.VARIABLE: json.dumps(self.pairs)})
        env.start()
        self.addCleanup(env.stop)

    def add_job(self, recipient):
        return self.conn.execute(
            """INSERT INTO vinted_offer_jobs
            (account_id,item_id,recipient_id,notification_id,liked_at,created,reason)
            VALUES ('111','1001',?,?,?,?,'shape')""",
            (recipient, "test-" + recipient, NOW - 2400, NOW - 2200),
        ).lastrowid

    def jobs(self):
        return [dict(j) for j in self.conn.execute("SELECT * FROM vinted_offer_jobs ORDER BY id")]

    def blocked(self, expected):
        before, jobs = offers.state(), self.jobs()
        self.assertEqual(recovery.run_once(now=NOW), expected)
        self.assertEqual(offers.state(), before)
        self.assertEqual(self.jobs(), jobs)

    def test_resumes_once_preserving_history_pacing_and_other_jobs(self):
        before, jobs = offers.state(), self.jobs()
        self.assertEqual(recovery.run_once(now=NOW), "applied")
        after = offers.state()
        self.assertEqual((after["mode"], after["pause_reason"]), ("live", ""))
        self.assertEqual(after["revision"], before["revision"] + 1)
        for key in ("account_id", "history", "rounding", "since", "priority_since", "next_send"):
            self.assertEqual(after[key], before[key])
        self.assertEqual([after[k] for k in ("next_scan", "scan_page", "scan_latest", "scan_watermark")],
                         [0, 1, 0, 0])
        self.assertEqual(self.jobs(), [dict(job, reason="browser_retry") for job in jobs[:2]] + jobs[2:])
        os.environ[recovery.VARIABLE] = json.dumps(self.pairs[::-1])
        self.blocked("already_applied")

    def test_invalid_private_requests_are_ignored(self):
        os.environ.pop(recovery.VARIABLE)
        self.blocked("not_requested")
        for invalid in ("[", "[]", "null", "[]" * 400, "[[true,1]]", json.dumps([self.pairs[0]] * 2),
                        json.dumps([[1, NOW + 1]]), json.dumps([[1, NOW - 86401]]),
                        json.dumps([[2**64, NOW]]), json.dumps([[1, NOW + 0.0]])):
            os.environ[recovery.VARIABLE] = invalid
            self.blocked("invalid_request")

    def test_manual_pause_changed_mode_or_different_timestamps_block(self):
        for index in (0, 1):
            changed = [p.copy() for p in self.pairs]
            changed[index][1] += 3
            os.environ[recovery.VARIABLE] = json.dumps(changed)
            self.blocked("state_changed_or_unverified")
        os.environ[recovery.VARIABLE] = json.dumps(self.pairs)
        for action in ("inbox", "preview", "live", "paused"):
            with self.conn:
                offers.event(self.conn, action, now=NOW - 1)
            self.blocked("state_changed_or_unverified")

    def test_previous_mode_must_be_live(self):
        for action in ("inbox", "preview"):
            with self.conn:
                self.conn.execute("UPDATE vinted_offer_events SET action=? WHERE id=3", (action,))
            self.blocked("state_changed_or_unverified")

    def test_repeated_live_save_between_incidents_only(self):
        with self.conn:
            self.conn.execute("DELETE FROM vinted_offer_events WHERE id=4")
            offers.event(self.conn, "live", now=NOW - 105)
            offers.event(self.conn, "paused", "shape", now=NOW - 100)
        self.assertEqual(recovery.run_once(now=NOW), "applied")

    def test_intervening_manual_pause_blocks_even_if_live_again(self):
        with self.conn:
            self.conn.execute("DELETE FROM vinted_offer_events WHERE id=4")
            offers.event(self.conn, "paused", now=NOW - 108)
            offers.event(self.conn, "live", now=NOW - 105)
            offers.event(self.conn, "paused", "shape", now=NOW - 100)
        self.blocked("state_changed_or_unverified")

    def test_selling_account_only(self):
        with self.conn:
            vinted_accounts.preserve_seller(self.conn)
        for user, session, verified in (("222", b"offline", NOW), ("111", b"", NOW),
                                        ("111", b"offline", None), ("111", b"offline", NOW + 1)):
            with self.conn:
                self.conn.execute("UPDATE vinted_seller SET user_id=?,session=?,verified_at=?",
                                  (user, session, verified))
            self.blocked("state_changed_or_unverified")

    def test_cooldown_and_renewal_wait_are_preserved(self):
        for column in ("cooldown_until", "renewal_retry_until"):
            with self.conn:
                self.conn.execute("UPDATE vinted_offer_settings SET cooldown_until=0,renewal_retry_until=0")
                self.conn.execute(f"UPDATE vinted_offer_settings SET {column}=?", (NOW + 60,))
            self.blocked("state_changed_or_unverified")

    def test_changed_job_never_partially_restores_batch(self):
        target = self.pairs[1][0]
        for change in ("reason='inquiry_review'", "status='skipped',reason='cancelled'",
                       "account_id='222'", "conversation_id='30'", "transaction_id='70'",
                       "offer_id='90'", "sent_at=10", f"liked_at={NOW-290}", "liked_at=1"):
            with self.subTest(change=change):
                with self.conn:
                    self.conn.execute(f"UPDATE vinted_offer_jobs SET {change} WHERE id=?", (target,))
                self.blocked("queue_changed")
                with self.conn:
                    self.conn.execute(
                        """UPDATE vinted_offer_jobs SET account_id='111',status='queued',reason='shape',
                        conversation_id=NULL,transaction_id=NULL,offer_id=NULL,sent_at=NULL,liked_at=? WHERE id=?""",
                        (NOW - 2400, target),
                    )

    def test_any_prior_attempt_or_handoff_blocks(self):
        for action in ("sending", "sent", "uncertain", "opened_on_vinted"):
            with self.conn:
                self.conn.execute("DELETE FROM vinted_offer_events WHERE job_id=?", (self.first,))
                offers.event(self.conn, action, job_id=self.first, now=NOW - 1000)
            self.blocked("queue_changed")

    def test_inflight_or_current_uncertainty_blocks(self):
        for status in ("checking", "sending", "uncertain"):
            with self.conn:
                self.conn.execute("UPDATE vinted_offer_jobs SET status=? WHERE id=?", (status, self.unrelated))
            self.blocked("uncertain_offer")
