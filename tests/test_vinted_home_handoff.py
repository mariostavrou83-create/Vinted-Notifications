"""Cross-process advisory handoff and bounded, purchase-first inquiry admission."""

import multiprocessing
import os
import time
import unittest
from contextlib import contextmanager
from unittest.mock import Mock, patch

from test_search_controls import DatabaseFixture
import vinted_home_handoff as handoff
import vinted_offers as offers


def hold_marker(ready):
    marker = handoff.HomeHandoff()
    marker.begin("111")
    ready.set()
    time.sleep(10)
    marker.close()


class HandoffTests(DatabaseFixture, unittest.TestCase):
    def test_marker_is_visible_between_processes_and_disappears_after_crash(self):
        ready = multiprocessing.Event()
        child = multiprocessing.Process(target=hold_marker, args=(ready,))
        child.start()
        try:
            self.assertTrue(ready.wait(5))
            self.assertTrue(handoff.active("111"))
            self.assertFalse(handoff.active("222"))
            self.assertEqual(os.stat(handoff._path("111")).st_size, 0)
            child.terminate()
            child.join(5)
            self.assertFalse(handoff.active("111"))
        finally:
            if child.is_alive():
                child.kill()
            child.join(5)

    def test_marker_does_not_extend_on_poll_and_releases_for_expiry_or_account_change(self):
        now = [100.0]
        marker = handoff.HomeHandoff(clock=lambda: now[0])
        self.addCleanup(marker.close)
        marker.begin("111")
        now[0] = 101
        marker.begin("111")
        self.assertEqual(marker.until, 103)
        marker.begin("222")
        self.assertFalse(handoff.active("111"))
        self.assertTrue(handoff.active("222"))
        now[0] = 104
        self.assertEqual(marker.remaining(), 0)
        self.assertFalse(handoff.active("222"))
        for invalid in (None, 111, "../111", "111/../../x", "0", "1" * 25):
            with self.subTest(account=invalid):
                marker.begin(invalid)
                self.assertIsNone(marker.fd)
                self.assertFalse(handoff.active(invalid))

    def grace(self, sleep=None):
        now = [0.0]
        sleeps = []
        def advance(seconds):
            sleeps.append(seconds)
            if sleep:
                sleep()
            now[0] += seconds
        grace = handoff.InquiryGrace(clock=lambda: now[0], sleep=advance)
        grace.select(("111", 4, 17))
        return grace, now, sleeps

    def test_continuous_home_cannot_extend_same_inquiry_grace_across_busy_ticks(self):
        grace, now, sleeps = self.grace()
        checkpoint = Mock()
        with patch.object(handoff, "active", return_value=True):
            grace.wait("111", checkpoint)
            self.assertAlmostEqual(now[0], 3)
            self.assertLessEqual(max(sleeps), 0.05)
            grace.select(("111", 4, 17))  # Same queued inquiry after a busy lock.
            grace.wait("111", checkpoint)
            self.assertAlmostEqual(now[0], 3)
            grace.wait("222", checkpoint)
            self.assertAlmostEqual(now[0], 3)
            grace.select(("111", 5, 17))
            grace.wait("111", checkpoint)
            self.assertAlmostEqual(now[0], 6)
        self.assertGreater(checkpoint.call_count, 2)

    def test_finished_home_releases_early_without_resetting_original_deadline(self):
        grace, now, sleeps = self.grace()
        with patch.object(handoff, "active", side_effect=lambda _: now[0] < 0.1):
            grace.wait("111", Mock())
        self.assertAlmostEqual(now[0], 0.1)
        self.assertEqual(grace.until, 3)
        now[0] = 2.9
        with patch.object(handoff, "active", return_value=True):
            grace.wait("111", Mock())
        self.assertAlmostEqual(now[0], 3)

    def test_purchase_preempts_grace_before_sleep_or_account_lock(self):
        grace, now, sleeps = self.grace()
        busy = offers.buyer.BuyerError("Owner purchase", reason="busy")
        with patch.object(offers, "yield_to_purchase", side_effect=busy), patch.object(
                offers.buyer, "exclusive") as account, patch.object(handoff, "active", return_value=True):
            with self.assertRaises(offers.buyer.BuyerError):
                with offers._offer_account_slot(0, home_grace=grace, account_id="111"):
                    self.fail("Owner purchase must win")
        account.assert_not_called()
        self.assertEqual(sleeps, [])

    def test_marker_racing_account_acquisition_releases_before_waiting(self):
        locked, acquisitions = [False], [0]
        grace, now, sleeps = self.grace(lambda: self.assertFalse(locked[0]))
        @contextmanager
        def exclusive(**kwargs):
            acquisitions[0] += 1
            locked[0] = True
            try:
                yield
            finally:
                locked[0] = False
        with patch.object(offers.buyer, "exclusive", exclusive), patch.object(
                handoff, "active", side_effect=lambda _: acquisitions[0] >= 1), patch.object(
                offers, "yield_to_purchase") as checkpoint:
            with offers._offer_account_slot(0, home_grace=grace, account_id="111"):
                self.assertTrue(locked[0])
                self.assertAlmostEqual(now[0], 3)
        self.assertEqual(acquisitions[0], 2)
        self.assertFalse(locked[0])
        self.assertGreater(checkpoint.call_count, 2)

