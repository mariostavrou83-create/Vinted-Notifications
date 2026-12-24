"""New-like scheduling on an account that has been live for many days."""
import unittest
from contextlib import closing
from unittest.mock import patch

import search_settings
import test_vinted_offers as fixture
import vinted_offers as offers

NOW = fixture.NOW
DAY = 86400


class NewLikeSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.OfferTests("test_new_like_waits_full_five_minutes_across_worker_restart")
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.enterContext(patch("vinted_offer_browser.enabled", return_value=False))
        self.f.now = NOW - 10 * DAY
        self.f.enable(history="three_months")
        self.f.now = NOW
        with closing(search_settings.connection()) as conn, conn:
            conn.executemany(
                """INSERT INTO vinted_offer_jobs
                (account_id,item_id,recipient_id,notification_id,liked_at,created)
                VALUES ('111','1001',?,?,?,?)""",
                [(str(1000 + i), str(2000 + i), NOW - DAY - 370 + i, NOW - DAY)
                 for i in range(370)],
            )
        self.f.client.notifications = [fixture.notification(recipient=222, at=NOW)]

    def tick(self, seconds, *, restart=False):
        self.f.now = NOW + seconds
        if restart:
            self.f.worker = offers.OfferWorker(
                client_factory=self.f.factory, clock=lambda: self.f.now, item_reader=self.f.item_read
            )
        self.f.worker.tick()

    def sent(self):
        return sorted((j["sent_at"] - NOW, j["recipient_id"])
                      for j in self.f.jobs() if j["status"] == "sent")

    def test_five_minutes_jumps_all_370_even_after_worker_restart(self):
        self.tick(299)
        self.assertFalse(self.f.client.writes())
        self.tick(300, restart=True)
        self.assertEqual(self.sent(), [(300, "222")])
        self.assertEqual(sum(j["status"] == "queued" for j in self.f.jobs()), 370)
        self.tick(479)
        self.assertEqual(len(self.f.client.writes()), 1)
        self.tick(480)
        self.assertEqual(self.sent(), [(300, "222"), (480, "1000")])

    def test_history_fits_with_four_minutes_to_spare(self):
        self.tick(60)
        self.assertEqual(self.sent(), [(60, "1000")])
        self.tick(240)
        self.assertEqual(len(self.f.client.writes()), 1)
        self.tick(300)
        self.assertEqual(self.sent(), [(60, "1000"), (300, "222")])

    def test_history_waits_for_spacing_and_browser_startup(self):
        # 200 seconds remaining leaves only 20 seconds to open and check a chat.
        for seconds in (100, 120, 121, 280):
            self.tick(seconds)
            self.assertFalse(self.f.client.writes())
        self.tick(300)
        self.assertEqual(self.sent(), [(300, "222")])

    def test_two_new_likes_wait_in_due_order_before_history(self):
        self.f.client.notifications.insert(0, fixture.notification(recipient=333, at=NOW + 15))
        self.tick(315)
        self.assertEqual(self.sent(), [(315, "222")])
        self.tick(494, restart=True)
        self.assertEqual(len(self.f.client.writes()), 1)
        self.tick(495)
        self.assertEqual(self.sent(), [(315, "222"), (495, "333")])
        self.tick(675)
        self.assertEqual(self.sent()[-1], (675, "1000"))

    def test_slow_chat_read_must_recheck_slot_before_sending(self):
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_jobs SET conversation_id='7001' WHERE recipient_id='1000'")
        self.f.client.item_id, self.f.client.recipient_id = "1001", "1000"

        def slow_read(method, path, body):
            if method == "GET" and path == "/messaging/main/conversations/7001":
                self.f.now += 65

        self.f.client.fail = slow_read
        self.tick(60)
        self.assertEqual(self.f.now, NOW + 125)
        self.assertFalse(self.f.client.writes())
        self.assertEqual(self.f.jobs()[0]["status"], "queued")
        self.f.client.fail = None
        self.tick(300)
        self.assertEqual(self.sent(), [(300, "222")])

    def test_burst_stays_ahead_of_history_after_ten_minutes_and_restarts(self):
        self.tick(121)
        self.assertFalse(self.f.client.writes())
        self.f.client.notifications[:0] = [
            fixture.notification(recipient=recipient, at=NOW + 130)
            for recipient in (333, 444, 555)
        ]
        self.tick(300)
        self.tick(480, restart=True)
        self.tick(660)
        # The fourth like is 710 seconds old, but its original priority remains.
        self.tick(840, restart=True)
        self.assertEqual(self.sent(), [(300, "222"), (480, "333"), (660, "444"), (840, "555")])
        self.assertEqual(sum(j["status"] == "queued" for j in self.f.jobs()), 370)
        self.tick(1020)
        self.assertEqual(self.sent()[-1], (1020, "1000"))

    def test_just_due_like_overtakes_old_burst_then_burst_beats_history(self):
        self.f.client.notifications[:0] = [
            fixture.notification(recipient=444, at=NOW + 2),
            fixture.notification(recipient=333, at=NOW + 1),
        ]
        self.tick(300)
        self.assertEqual(self.sent(), [(300, "222")])
        self.f.client.notifications.insert(0, fixture.notification(recipient=555, at=NOW + 200))
        # At the next scan the fresh favourite is 15 seconds overdue. The
        # two unsent burst favourites are now more than eight minutes old.
        self.tick(515, restart=True)
        self.assertEqual(self.sent(), [(300, "222"), (515, "555")])
        self.tick(694)
        self.assertEqual(len(self.f.client.writes()), 2)
        self.tick(695)
        self.tick(875, restart=True)
        self.assertEqual(self.sent()[2:], [(695, "333"), (875, "444")])
        self.assertEqual(sum(j["status"] == "queued" for j in self.f.jobs()), 370)
        self.tick(1055)
        self.assertEqual(self.sent()[-1], (1055, "1000"))

    def test_old_burst_waits_when_new_like_is_due_in_two_minutes(self):
        self.f.client.notifications.insert(0, fixture.notification(recipient=333, at=NOW + 1))
        self.tick(300)
        self.f.client.notifications.insert(0, fixture.notification(recipient=444, at=NOW + 320))
        self.tick(500, restart=True)
        self.tick(619)
        self.assertEqual(self.sent(), [(300, "222")])
        self.tick(620)
        self.tick(799)
        self.assertEqual(self.sent(), [(300, "222"), (620, "444")])
        self.tick(800)
        self.assertEqual(self.sent()[-1], (800, "333"))

    def test_old_burst_fills_four_minute_gap_without_delaying_next_favourite(self):
        self.f.client.notifications[:0] = [
            fixture.notification(recipient=444, at=NOW + 2),
            fixture.notification(recipient=333, at=NOW + 1),
        ]
        self.tick(300)
        self.f.client.notifications.insert(0, fixture.notification(recipient=555, at=NOW + 540))
        self.tick(600, restart=True)
        self.assertEqual(self.sent(), [(300, "222"), (600, "333")])
        self.tick(780)
        self.assertEqual(len(self.f.client.writes()), 2)
        self.tick(840)
        self.tick(1020)
        self.tick(1200)
        self.assertEqual(self.sent()[2:], [(840, "555"), (1020, "444"), (1200, "1000")])

    def test_recovered_listing_does_not_reserve_a_new_like_slot(self):
        self.f.client.notifications = []
        recovered = self.f.add(item=1002, recipient=444, at=NOW)
        with closing(search_settings.connection()) as conn, conn:
            offers.event(conn, "availability_recheck", job_id=recovered, now=NOW + 60)
        self.tick(150)
        self.assertEqual(self.sent(), [(150, "1000")])
        self.assertEqual(self.f.jobs()[-1]["status"], "queued")

    def test_waiting_for_a_reserved_slot_does_not_keep_reopening_the_account(self):
        self.tick(120)
        self.f.factory.reset_mock()
        for seconds in (125, 130, 135, 140):
            self.tick(seconds)
        self.f.factory.assert_not_called()
        self.assertFalse(self.f.client.writes())
        self.tick(300)
        self.assertEqual(self.sent(), [(300, "222")])

    def test_check_front_page_every_minute_without_losing_either_cursor(self):
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_settings SET scan_page=89,next_scan=?,next_send=?",
                         (NOW + 2000, NOW + 2000))
        self.f.client.notifications = [
            fixture.notification(item=5000+i, recipient=3000+i, at=NOW-60)
            for i in range(400)
        ]
        self.tick(0)
        for seconds in range(5, 60, 5):
            self.tick(seconds)
        scan = self.f.worker.recent_scan.copy()
        self.assertGreater(scan["page"], 10)
        self.f.client.notifications.insert(0, fixture.notification(recipient=9999, at=NOW+59))
        self.tick(60)
        discovered = [j for j in self.f.jobs() if j["recipient_id"] == "9999"]
        self.assertEqual(len(discovered), 1)
        self.assertEqual(discovered[0]["liked_at"], NOW+59)
        self.assertEqual(offers.state()["scan_page"], 89)
        for key in ("page", "latest", "watermark"):
            self.assertEqual(self.f.worker.recent_scan[key], scan[key])
        self.tick(65)
        self.assertEqual(self.f.worker.recent_scan["page"], scan["page"]+1)
        self.assertEqual(offers.state()["scan_page"], 89)
        self.assertFalse(self.f.client.writes())
