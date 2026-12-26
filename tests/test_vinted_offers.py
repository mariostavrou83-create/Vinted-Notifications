"""Real SQLite and Flask; all marketplace reads/writes use an offline fake."""

import sqlite3
import unittest
from contextlib import closing
from datetime import datetime
from itertools import pairwise
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from test_dashboard import DashboardTests
from test_search_controls import DatabaseFixture

import search_settings
import vinted_buyer as buyer
import vinted_offers as offers

NOW = 1792594800.0


def notification(item=1001, recipient=222, at=NOW, **extra):
    return {
        "id": str(item * 1000 + recipient),
        "link": f"https://www.vinted.co.uk/items/{item}/want_it/new?offering_id={recipient}",
        "created_at": at,
        **extra,
    }


class FakeClient:
    def __init__(self):
        self._verified_session = ("111", b"offline", {})
        self.session = Mock()
        self.calls = []
        self.notifications = []
        self.items = {}
        self.price = "23.00"
        self.messages = []
        self.conversation_changes = {}
        self.offer_result = {"offer": {"id": 9001}}
        self.fail = None
        self.before_offer = None
        self.wardrobe = []

    def listing_page(self, url, item_id, *, for_offer=False):
        item = dict(self.request("GET", f"/api/v2/items/{item_id}")["item"])
        item["user_id"] = item.get("user", {}).get("id")
        return {"item": item}

    def request(self, method, path, body=None, *, params=None):
        self.calls.append((method, path, body))
        if self.fail:
            self.fail(method, path, body)
        if path == buyer.NOTIFICATIONS_PATH:
            page = params["page"]
            return {"notifications": self.notifications[(page - 1) * 20 : page * 20]}
        if path.startswith("/api/v2/wardrobe/"):
            page = int(parse_qs(urlsplit(path).query)["page"][0])
            return {"items": self.wardrobe[(page - 1) * 96 : page * 96]}
        if path.startswith("/api/v2/items/"):
            item_id = path.rsplit("/", 1)[1]
            return {
                "item": self.items.get(
                    item_id,
                    {
                        "id": item_id,
                        "user": {"id": 111},
                        "title": "Offline test jacket",
                        "price": {"amount": self.price, "currency_code": "GBP"},
                        "is_closed": False,
                        "is_reserved": False,
                        "is_hidden": False,
                    },
                )
            }
        if path == "/messaging/main/inquiries":
            self.item_id, self.recipient_id = body["item_ids"][0], body["receiver_id"]
            return {"conversation_id": "7001", "transaction_id": "8001"}
        if path == "/messaging/main/conversations/7001":
            return {
                "id": "7001", "conversation_type": "inquiry", "allow_reply": True,
                "data": {"transaction_id": "8001", "current_user_side": "seller",
                         "items": [{"inventory_item_id": str(self.item_id), "is_deleted": False}]},
                "opposite_users": [{"data": self.conversation_changes.get("opposite_user", {"id": self.recipient_id})}],
                "messages": [{"message_type": "transaction", "data": message} for message in self.messages],
            }
        if path == "/api/v2/conversations/7001":
            result = {
                "id": 7001,
                "transaction": {
                    "id": 8001,
                    "seller_id": 111,
                    "user_side": "seller",
                    "item_id": self.item_id,
                },
                "opposite_user": {"id": self.recipient_id},
                "messages": self.messages,
            }
            result.update(self.conversation_changes)
            return {"conversation": result}
        if path == "/api/v2/transactions/8001/offers":
            if self.before_offer:
                self.before_offer()
            return self.offer_result
        raise AssertionError((method, path, body))

    def writes(self):
        return [c for c in self.calls if c[0] == "POST" and c[1].endswith("/offers")]


class OfferTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.now = NOW
        self.client = FakeClient()
        self.factory = Mock(return_value=self.client)
        self.worker = offers.OfferWorker(
            client_factory=self.factory,
            clock=lambda: self.now,
            item_reader=self.item_read,
        )
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_buyer SET user_id='111',username='offline-seller',verified_at=?,session=? WHERE id=1",
                (NOW, b"offline-sealed"),
            )

    def item_read(self, client, job):
        return client.request("GET", f"/api/v2/items/{job['item_id']}")

    def enable(self, mode="live", rounding="half_pound", history="today"):
        offers.configure(mode, rounding, history, now=self.now)

    def add(self, item=1001, recipient=222, at=NOW - offers.LIKE_DELAY):
        with closing(search_settings.connection()) as conn, conn:
            return conn.execute(
                """INSERT INTO vinted_offer_jobs
                (account_id,item_id,recipient_id,notification_id,liked_at,created)
                VALUES ('111',?,?,?,?,?)""",
                (str(item), str(recipient), f"{item}-{recipient}", at, self.now),
            ).lastrowid

    def jobs(self):
        with closing(search_settings.connection()) as conn:
            return [
                dict(r)
                for r in conn.execute("SELECT * FROM vinted_offer_jobs ORDER BY id")
            ]

    def test_native_handoff_removes_job_before_opening_and_never_counts_as_sent(self):
        self.enable(mode="paused")
        first, second = self.add(), self.add(item=1002)
        self.assertEqual(offers.open_on_vinted(first, now=NOW),
                         buyer.BASE + "/inbox/want_it?receiver_id=222&item_id=1001")
        self.assertEqual(self.jobs()[0]["reason"], "vinted_handoff")
        self.assertIsNone(self.jobs()[0]["sent_at"])
        self.assertIsNone(offers.open_on_vinted(first, now=NOW + 180))
        self.assertIsNone(offers.open_on_vinted(second, now=NOW + 179))
        self.enable()
        self.now = NOW + 181
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "skipped")
        self.assertEqual(self.jobs()[1]["status"], "sent")
        self.assertEqual(len(self.client.writes()), 1)

    def test_native_handoff_rejects_live_changed_account_young_or_attempted_jobs(self):
        self.enable()
        job_id = self.add()
        self.assertIsNone(offers.open_on_vinted(job_id, now=NOW))
        self.enable(mode="paused")
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_jobs SET account_id='333' WHERE id=?", (job_id,))
        self.assertIsNone(offers.open_on_vinted(job_id, now=NOW))
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_jobs SET account_id='111',liked_at=? WHERE id=?", (NOW, job_id))
        self.assertIsNone(offers.open_on_vinted(job_id, now=NOW))
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_jobs SET liked_at=? WHERE id=?", (NOW - 300, job_id))
            offers.event(conn, "sending", job_id=job_id, now=NOW)
        self.assertIsNone(offers.open_on_vinted(job_id, now=NOW))
        self.assertEqual(self.jobs()[0]["status"], "queued")

    def test_new_like_waits_full_five_minutes_across_worker_restart(self):
        self.enable(history="three_months")
        self.add(at=NOW)
        for offset in (0, 60, 180, 299):
            self.now = NOW + offset
            offers.OfferWorker(
                client_factory=self.factory,
                clock=lambda: self.now,
                item_reader=self.item_read,
            ).tick()
            self.assertFalse(self.client.writes())
            self.assertFalse(any(c[0] == "POST" for c in self.client.calls))
            self.assertEqual(self.jobs()[0]["status"], "queued")
        self.now = NOW + 300
        self.worker.tick()
        self.assertEqual(len(self.client.writes()), 1)
        self.assertEqual(self.jobs()[0]["sent_at"], NOW + 300)

    def test_idle_recovery_does_not_open_write_transactions(self):
        offers._recover(NOW)
        statements = []
        connect = search_settings.connection

        def traced():
            conn = connect()
            conn.set_trace_callback(statements.append)
            return conn

        with patch.object(offers, "connection", side_effect=traced):
            offers._recover(NOW + 5)
        self.assertTrue(statements)
        self.assertFalse(
            any(
                sql.lstrip().upper().startswith(("UPDATE", "BEGIN"))
                for sql in statements
            )
        )

    def test_due_new_likes_take_priority_over_history(self):
        self.enable(history="three_months")
        old = self.add(item=1001, at=NOW - 86400)
        new = self.add(item=1002, at=NOW)
        self.now += 300
        self.worker.tick()
        jobs = {j["id"]: j for j in self.jobs()}
        self.assertEqual(jobs[new]["status"], "sent")
        self.assertEqual(jobs[old]["status"], "queued")
        self.now += 180
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "sent")

    def test_history_leaves_next_send_slot_free_for_upcoming_new_like(self):
        self.enable(history="three_months")
        self.add(item=1001, at=NOW - 86400)
        self.add(item=1002, at=NOW)
        self.now += 121
        self.worker.tick()
        self.assertFalse(self.client.writes())
        self.now = NOW + 300
        self.worker.tick()
        self.assertEqual(self.jobs()[1]["status"], "sent")
        self.assertEqual(self.jobs()[0]["status"], "queued")

    def test_history_can_use_slot_before_new_like_is_due(self):
        self.enable(history="three_months")
        self.add(item=1001, at=NOW - 86400)
        self.add(item=1002, at=NOW)
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "sent")
        self.now = NOW + 300
        self.worker.tick()
        self.assertEqual(self.jobs()[1]["status"], "sent")

    def test_first_notification_page_is_checked_before_sending_history(self):
        self.enable(history="three_months")
        self.add(item=1001, at=NOW - 86400)
        self.client.notifications = [notification(item=1002, at=NOW)]
        self.now += 121
        self.worker.tick()
        self.assertFalse(self.client.writes())
        self.now = NOW + 300
        self.worker.tick()
        self.assertEqual(self.jobs()[1]["status"], "sent")

    def test_three_month_cutoff_calendar_boundaries_and_london_dst(self):
        london = ZoneInfo("Europe/London")
        for current, expected in (
            ((2026, 10, 24, 12), (2026, 7, 24, 12)),
            ((2026, 5, 31, 12), (2026, 2, 28, 12)),
            ((2024, 5, 31, 12), (2024, 2, 29, 12)),
            ((2026, 1, 31, 12), (2025, 10, 31, 12)),
            ((2026, 12, 24, 12), (2026, 9, 24, 12)),
        ):
            now = datetime(*current, tzinfo=london).timestamp()
            self.assertEqual(
                datetime.fromtimestamp(offers.three_months_before(now), london),
                datetime(*expected, tzinfo=london),
            )

    def test_history_narrowing_excludes_existing_jobs_and_rescan_deduplicates(self):
        self.enable(history="all")
        cutoff = offers.three_months_before(self.now)
        self.add(item=1001, at=cutoff - 1)
        self.add(item=1002, at=cutoff)
        self.add(item=1003, at=cutoff + 1)
        self.enable("preview", history="three_months")
        self.client.notifications = [
            notification(item=1001, at=cutoff - 1),
            notification(item=1002, at=cutoff),
            notification(item=1003, at=cutoff + 1),
        ]
        self.worker.scan(self.client, offers.state())
        jobs = self.jobs()
        self.assertEqual(len(jobs), 3)
        self.assertEqual(jobs[0]["reason"], "outside_history")
        self.assertEqual(jobs[1]["status"], "queued")
        self.assertEqual(jobs[2]["status"], "queued")

    def test_rolling_cutoff_is_rechecked_at_send_time(self):
        self.enable(history="three_months")
        cutoff = offers.three_months_before(self.now)
        self.add(item=1001, at=cutoff + 30)

        def slower_read(client, job):
            self.now += 31
            return self.item_read(client, job)

        self.worker.item_reader = slower_read
        self.worker.tick()
        self.assertFalse(self.client.writes())
        self.assertEqual(self.jobs()[0]["reason"], "outside_history")

    def test_history_cutoff_and_priority_survive_pause_resume(self):
        self.enable(history="three_months")
        before = offers.state()
        self.now += 86400
        self.enable("paused", history="three_months")
        self.enable(history="three_months")
        after = offers.state()
        self.assertEqual(after["since"], before["since"])
        self.assertEqual(after["priority_since"], before["priority_since"])
        self.assertGreater(offers.history_cutoff(after, self.now), before["since"])

    def test_current_notifications_checked_while_history_cursor_is_deep(self):
        self.enable(history="three_months")
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_offer_settings SET scan_page=50,next_scan=?",
                (NOW + 100,),
            )
        self.client.notifications = [notification(at=NOW)]
        self.worker.tick()
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(offers.state()["scan_page"], 50)
        self.assertFalse(self.client.writes())
        self.now += 300
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "sent")

    def test_migration_adds_priority_without_resetting_queue_or_send_spacing(self):
        self.enable(history="all")
        self.add()
        self.worker.tick()
        before = offers.state()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("ALTER TABLE vinted_offer_settings DROP COLUMN priority_since")
            offers.migrate(conn)
            offers.migrate(conn)
        after = offers.state()
        self.assertEqual(after["mode"], before["mode"])
        self.assertEqual(after["next_send"], before["next_send"])
        self.assertEqual(self.jobs()[0]["status"], "sent")

    def test_price_rules_and_no_float_drift(self):
        self.assertEqual(offers.offer_amount(2300, "half_pound"), 2150)
        self.assertEqual(offers.offer_amount(2300, "penny"), 2185)
        self.assertEqual(offers.offer_amount(1999, "penny"), 1899)
        self.assertEqual(offers.offer_amount(2000, "half_pound"), 1900)
        for price in (0, -10, 100, 100.0, True, 10**12):
            with self.assertRaises(offers.OfferCheck):
                offers.offer_amount(price, "penny")
        for price in ("NaN", "Infinity", "-10", "2.001", None, True):
            with self.assertRaises(offers.OfferCheck):
                offers.price_pennies(price)

    def test_favourites_only_explicit_same_site_ids_and_timezone(self):
        n = notification()
        self.assertEqual(offers.favourite(n)["recipient_id"], "222")
        self.assertEqual(
            offers.favourite(
                dict(n, link="/inbox/want_it?item_id=1001&offering_id=222")
            )["item_id"],
            "1001",
        )
        for changes in (
            {"link": "https://evil.invalid/items/1001/want_it/new?offering_id=222"},
            {
                "link": "https://www.vinted.co.uk@evil.invalid/items/1001/want_it/new?offering_id=222"
            },
            {"link": "/items/1001/want_it/new?offering_id=222&offering_id=333"},
            {"link": "/items/1001?offering_id=222"},
            {"link": "/items/1001/want_it/new?offering_id=-1"},
            {"created_at": "yesterday"},
            {"created_at": "2026-10-21T11:00:00"},
            {"created_at": None},
        ):
            self.assertIsNone(offers.favourite(dict(n, **changes)), changes)
        self.assertIsNotNone(
            offers.favourite(dict(n, created_at="2026-10-21T11:00:00Z"))
        )

    def test_gateway_notification_updated_date_is_supported(self):
        row = notification(created_at=None, updated_at="2026-10-21T11:00:00Z")
        parsed = offers.favourite(row)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["item_id"], "1001")

    def test_current_item_favourite_uses_explicit_subject_and_liker(self):
        row = {
            "id": "notification-uuid",
            "entry_type": 20,
            "subject_id": 1001,
            "user_id": 222,
            "updated_at": "2026-10-21T11:00:00Z",
            "link": "vinted://messaging?item_id=1001&offering_id=222&portal=uk",
        }
        parsed = offers.favourite(row)
        self.assertEqual(parsed["item_id"], "1001")
        self.assertEqual(parsed["recipient_id"], "222")
        for entry_type in (30, 50, 110, 120, 121, 300, 750, "20", True):
            self.assertIsNone(offers.favourite(dict(row, entry_type=entry_type)))
        for field in ("subject_id", "link", "updated_at"):
            invalid = dict(row)
            invalid.pop(field)
            self.assertIsNone(offers.favourite(invalid))

    def test_current_gateway_favourites_queue_without_messaging_other_notices(self):
        self.enable("preview", history="all")
        self.client.notifications = [
            {
                "entry_type": kind,
                "subject_id": 1000 + index,
                "user_id": 222,
                "updated_at": self.now,
                "link": "/inbox/want_it?item_id="
                + str(1000 + index)
                + "&offering_id=222",
            }
            for index, kind in enumerate((20, 50, 110, 121, 300))
        ]
        self.worker.tick()
        self.assertEqual([j["item_id"] for j in self.jobs()], ["1000"])
        self.assertFalse(self.client.writes())

    def test_typed_favourite_accepts_current_web_action_without_user_field(self):
        row = {
            "entry_type": 20,
            "subject_id": 1001,
            "updated_at": NOW,
            "link": "vinted://messaging?item_id=1001&offering_id=222&portal=uk",
        }
        parsed = offers.favourite(row)
        self.assertEqual(parsed["item_id"], "1001")
        self.assertEqual(parsed["recipient_id"], "222")
        self.assertEqual(
            offers.favourite(dict(row, user_id=111))["recipient_id"], "222"
        )
        self.assertIsNotNone(
            offers.favourite(
                dict(row, link="/inbox/want_it?item_id=1001&offering_id=222")
            )
        )
        for changes in (
            {"subject_id": 1002},
            {"entry_type": 110},
            {"link": "https://untrusted.invalid/?offering_id=222"},
            {"link": "vinted://messaging?offering_id=222&offering_id=333"},
            {"link": "vinted://messaging?offering_id=0"},
            {"link": "/inbox", "user_id": 222},
        ):
            self.assertIsNone(offers.favourite(dict(row, **changes)), changes)

    def test_notification_diagnostics_never_log_bodies_links_or_ids(self):
        row = notification(
            item=98765432101,
            recipient=98765432102,
            body="Private buyer text",
            entry_type=20,
            subject_id=98765432101,
            user_id=98765432102,
            updated_at="2026-10-21T11:00:00Z",
        )
        with self.assertLogs("vinted_offers", level="INFO") as logs:
            offers.notification_shape([row], 1)
        rendered = " ".join(logs.output)
        self.assertNotIn("Private buyer", rendered)
        self.assertNotIn("98765432101", rendered)
        self.assertNotIn("98765432102", rendered)
        self.assertNotIn("https://", rendered)
        self.assertIn("updated_dates=1", rendered)
        self.assertIn("supported_favourites=1", rendered)

    def test_old_valid_likes_are_not_parse_errors_and_scan_counts_reset(self):
        self.enable("preview", history="new")
        self.client.notifications = [notification(at=NOW - 60)]
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_settings SET unknown_notifications=35")
        self.worker.tick()
        self.assertFalse(self.jobs())
        self.assertEqual(offers.state()["unknown_notifications"], 0)
        self.client.notifications = [notification(link="/inbox", entry_type=20)]
        self.now += 61
        self.worker.tick()
        self.assertEqual(offers.state()["unknown_notifications"], 1)
        self.now += 61
        self.worker.tick()
        self.assertEqual(offers.state()["unknown_notifications"], 1)

    def test_gateway_pagination_keeps_scanning_when_server_returns_short_page(self):
        self.enable("preview", history="all")
        rows = [notification(item=1000 + i) for i in range(5)]
        client = Mock()
        client.request.return_value = {
            "notifications": rows,
            "pagination": {"current_page": 1, "total_pages": 3, "per_page": 5},
        }
        self.worker.scan(client, offers.state())
        self.assertEqual(offers.state()["scan_page"], 2)
        client.request.assert_called_once_with(
            "GET", buyer.NOTIFICATIONS_PATH, params={"page": 1, "per_page": 20}
        )

    def test_paused_worker_makes_no_marketplace_requests(self):
        self.worker.tick()
        self.factory.assert_not_called()
        self.assertEqual(self.client.calls, [])

    def test_preview_reads_prices_without_creating_conversations_or_offers(self):
        self.enable("preview")
        self.client.notifications = [notification()]
        self.worker.tick()
        self.now += 5
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "ready")
        self.assertEqual(self.jobs()[0]["offer_price"], 2150)
        self.assertFalse(any(c[0] != "GET" for c in self.client.calls))
        count = self.factory.call_count
        self.now += 5
        self.worker.tick()
        self.assertEqual(self.factory.call_count, count)

    def test_more_than_two_notification_pages_and_dedup_survive_restart(self):
        self.enable("preview", history="all")
        self.client.notifications = [
            notification(item=1000 + i, recipient=300 + i) for i in range(65)
        ]
        for _ in range(4):
            self.worker.tick()
            self.now += 5
        self.assertEqual(len(self.jobs()), 65)
        self.assertEqual(offers.state()["scan_page"], 1)
        self.enable("preview", history="all")
        restarted = offers.OfferWorker(
            client_factory=self.factory,
            clock=lambda: self.now,
            item_reader=self.item_read,
        )
        for _ in range(4):
            restarted.tick()
            self.now += 5
        self.assertEqual(len(self.jobs()), 65)

    def test_history_scope_and_likes_from_self_are_excluded(self):
        self.enable("preview", history="new")
        self.client.notifications = [
            notification(at=NOW - 1),
            notification(item=1002, at=NOW + 1),
            notification(item=1003, recipient=111),
        ]
        self.now += 5
        self.worker.tick()
        self.assertEqual([j["item_id"] for j in self.jobs()], ["1002"])
        since = offers.state()["since"]
        self.now += 500
        self.enable("paused", history="new")
        self.enable("preview", history="new")
        self.assertEqual(offers.state()["since"], since)

    def test_send_uses_current_price_and_seller_endpoint_exactly_once(self):
        self.enable(rounding="penny")
        self.add()
        self.client.price = "30.00"
        self.worker.tick()
        self.assertEqual(
            self.client.writes(),
            [
                (
                    "POST",
                    "/api/v2/transactions/8001/offers",
                    {"offer": {"price": "28.50", "currency": "GBP"}},
                )
            ],
        )
        self.assertEqual(self.jobs()[0]["status"], "sent")
        self.assertEqual(self.jobs()[0]["price"], 3000)
        self.assertTrue(
            all(
                "payment" not in c[1]
                and "checkout" not in c[1]
                and "replies" not in c[1]
                for c in self.client.calls
            )
        )
        self.client.notifications = [notification()]
        self.now += 300
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(len(self.client.writes()), 1)

    def test_three_minute_global_spacing_persists_across_workers_and_restart(self):
        self.enable()
        self.add()
        self.add(item=1002, recipient=223)
        self.worker.tick()
        for offset in (1, 5, 60, 179):
            self.now = NOW + offset
            offers.OfferWorker(
                client_factory=self.factory,
                clock=lambda: self.now,
                item_reader=self.item_read,
            ).tick()
            self.assertEqual(len(self.client.writes()), 1)
        self.now = NOW + 180
        self.worker.tick()
        self.assertEqual(len(self.client.writes()), 2)

    def test_same_buyer_can_receive_offers_on_different_items_without_daily_cap(self):
        self.enable()
        self.add()
        self.add(item=1002)
        self.worker.tick()
        self.now += 180
        self.worker.tick()
        self.assertEqual([j["status"] for j in self.jobs()], ["sent", "sent"])

    def test_250_offers_fit_thirteen_hours_at_configured_spacing(self):
        self.enable()
        for i in range(250):
            self.add(item=1000 + i, recipient=1000 + i)
        for _ in range(250):
            self.worker.tick()
            self.now += 180
        rows = self.jobs()
        self.assertEqual(sum(j["status"] == "sent" for j in rows), 250)
        self.assertLess(rows[-1]["sent_at"] - NOW, 13 * 3600)
        self.assertTrue(
            all(b["sent_at"] - a["sent_at"] >= 180 for a, b in pairwise(rows))
        )

    def test_sold_reserved_hidden_foreign_and_bad_prices_are_not_sent(self):
        self.enable()
        cases = [
            {"is_closed": True},
            {"is_reserved": True},
            {"is_hidden": True},
            {"user": {"id": 999}},
            {"price": {"amount": "23", "currency_code": "EUR"}},
            {"price": {"amount": "NaN", "currency_code": "GBP"}},
        ]
        for i, change in enumerate(cases):
            item = str(1000 + i)
            self.add(item=int(item))
            base = self.client.request("GET", f"/api/v2/items/{item}")["item"]
            self.client.items[item] = dict(base, **change)
            self.worker.tick()
        self.assertFalse(self.client.writes())
        self.assertTrue(all(j["status"] == "skipped" for j in self.jobs()))

    def test_recipient_mismatch_pauses_before_offer(self):
        self.enable()
        self.add()
        self.client.conversation_changes = {"opposite_user": {"id": 999}}
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertEqual(self.jobs()[0]["reason"], "recipient")
        self.assertFalse(self.client.writes())

    def test_seller_id_or_role_confirms_seller_but_conflicts_stop_offer(self):
        self.client.item_id, self.client.recipient_id = 1001, 222
        base = self.client.request("GET", "/api/v2/conversations/7001")
        job = {"item_id": "1001", "recipient_id": "222", "account_id": "111"}
        for transaction in (
            {"id": 8001, "item_id": 1001, "seller_id": 111},
            {"id": 8001, "item_id": 1001, "user_side": "seller"},
        ):
            data = {
                "conversation": {**base["conversation"], "transaction": transaction}
            }
            self.assertEqual(offers.checked_conversation(data, job), ("7001", "8001"))
        for fields in (
            {},
            {"seller_id": 999, "user_side": "seller"},
            {"seller_id": 111, "user_side": "buyer"},
            {"seller_id": "invalid", "user_side": "seller"},
        ):
            transaction = {"id": 8001, "item_id": 1001, **fields}
            data = {
                "conversation": {**base["conversation"], "transaction": transaction}
            }
            with self.assertRaises(offers.OfferCheck):
                offers.checked_conversation(data, job)

    def test_failed_check_keeps_chat_and_rechecks_without_recreating_it(self):
        self.enable()
        job_id = self.add()
        self.client.conversation_changes = {"opposite_user": {"id": 999}}
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["conversation_id"], "7001")
        self.assertTrue(offers.recheck(job_id))
        count = len(self.client.calls)
        self.worker.tick()  # Recheck does not clear the paused mode.
        self.assertEqual(len(self.client.calls), count)
        self.client.conversation_changes = {}
        self.enable()
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "sent")
        self.assertEqual(
            sum(path == "/messaging/main/inquiries" for _, path, _ in self.client.calls), 1
        )
        self.assertFalse(offers.recheck(job_id))
        self.assertEqual(len(self.client.writes()), 1)

    def test_recheck_never_replays_uncertain_or_attempted_writes(self):
        self.enable()
        for index, (status, reason, attempted) in enumerate(
            (
                ("uncertain", "uncertain", True),
                ("sent", "", True),
                ("skipped", "cancelled", False),
                ("skipped", "recipient", True),
            )
        ):
            job_id = self.add(item=1001 + index)
            with closing(search_settings.connection()) as conn, conn:
                conn.execute(
                    "UPDATE vinted_offer_jobs SET status=?,reason=? WHERE id=?",
                    (status, reason, job_id),
                )
                if attempted:
                    offers.event(conn, "sending", job_id=job_id, now=self.now)
            self.assertFalse(offers.recheck(job_id))
        job_id = self.add(item=2001)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_offer_jobs SET status='skipped',reason='recipient',account_id='999' WHERE id=?",
                (job_id,),
            )
        self.assertFalse(offers.recheck(job_id))

    def test_existing_offer_is_not_overwritten_or_repeated(self):
        self.enable()
        self.add()
        self.client.messages = [
            {"entity_type": "offer_request_message", "entity": {"price": "20"}}
        ]
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["reason"], "existing_offer")
        self.assertFalse(self.client.writes())

    def test_pause_during_checks_prevents_next_write(self):
        self.enable()
        self.add()

        def pause_in_read(method, path, body):
            if path == "/messaging/main/conversations/7001":
                offers.pause("")

        self.client.fail = pause_in_read
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "queued")
        self.assertFalse(self.client.writes())

    def test_rate_limit_waits_while_security_failures_require_review_without_replay(
        self,
    ):
        for status, reason in (
            (429, "rate_limited"),
            (403, "security_challenge"),
            (401, "credentials"),
        ):
            self.now += 1000
            self.enable()

            def refused(method, path, body, status=status, reason=reason):
                raise buyer.BuyerError(
                    "private body must never be shown", status, reason=reason
                )

            self.client.fail = refused
            self.worker.tick()
            self.assertEqual(
                offers.state()["mode"], "live" if status == 429 else "paused"
            )
            count = len(self.client.calls)
            self.now += 200
            self.worker.tick()
            self.assertEqual(len(self.client.calls), count)
            self.assertFalse(self.client.writes())

    def test_identity_503_waits_then_sends_once_after_restart(self):
        self.enable(history="three_months")
        self.add()
        self.factory.side_effect = buyer.response_error(
            Mock(status_code=503, headers={"Retry-After": "120"}, text="unavailable"),
            {},
            "identity",
        )
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "live")
        self.assertEqual(offers.state()["cooldown_until"], NOW + 120)
        self.assertEqual(self.jobs()[0]["status"], "queued")
        self.assertFalse(self.client.calls)
        self.factory.side_effect = None
        self.now = NOW + 119
        self.worker = offers.OfferWorker(
            client_factory=self.factory,
            clock=lambda: self.now,
            item_reader=self.item_read,
        )
        self.worker.tick()
        self.assertEqual(self.factory.call_count, 1)
        self.now += 1
        self.worker.tick()
        self.now += 400
        self.worker.tick()
        self.assertEqual(len(self.client.writes()), 1)
        self.assertEqual(self.jobs()[0]["status"], "sent")

    def test_temporary_server_errors_before_offer_keep_the_job_queued(self):
        self.enable()
        self.add()

        def unavailable(method, path, body):
            if path == "/messaging/main/conversations/7001":
                raise buyer.BuyerError("unavailable", 502)

        self.client.fail = unavailable
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "live")
        self.assertEqual(self.jobs()[0]["status"], "queued")
        self.assertFalse(self.client.writes())
        self.client.fail = None
        self.now += offers.SCAN_GAP
        self.worker.tick()
        self.assertEqual(len(self.client.writes()), 1)

    def test_auth_recovery_preserves_history_delays_and_same_account(self):
        self.enable(history="three_months")
        self.add(at=NOW - 86400)
        self.add(item=1002, at=NOW)
        since = offers.state()["since"]
        self.factory.side_effect = buyer.BuyerError(
            "expired", 401, reason="credentials", stage="identity"
        )
        with patch.object(offers.time, "time", return_value=NOW):
            self.worker.tick()
        self.assertEqual(offers.state()["pause_reason"], "auth")
        self.factory.side_effect = None
        self.now = NOW + 100
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET verified_at=?", (self.now,))
            conn.execute(
                "UPDATE vinted_offer_settings SET next_send=?,cooldown_until=?",
                (NOW + 180, NOW + 120),
            )
        self.worker.tick()
        config = offers.state()
        self.assertEqual((config["mode"], config["pause_reason"]), ("live", ""))
        self.assertEqual(config["since"], since)
        self.assertEqual(config["history"], "three_months")
        self.assertEqual(config["next_send"], NOW + 180)
        self.assertEqual(config["cooldown_until"], NOW + 120)
        self.assertEqual(self.factory.call_count, 1)
        self.now = NOW + 180
        self.worker.tick()
        # Preserve the existing reservation for a new like due within one slot.
        self.assertEqual([j["status"] for j in self.jobs()], ["queued", "queued"])
        self.now = NOW + 299
        self.worker.tick()
        self.assertFalse(self.client.writes())
        self.now = NOW + 300
        self.worker.tick()
        self.assertEqual([j["status"] for j in self.jobs()], ["queued", "sent"])
        self.assertEqual(len(self.client.writes()), 1)
        self.now = NOW + 480
        self.worker.tick()
        self.assertEqual(len(self.client.writes()), 2)

    def test_auth_recovery_restores_preview_without_sending(self):
        self.enable("preview")
        self.add()
        with patch.object(offers.time, "time", return_value=NOW):
            offers.pause("auth")
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET verified_at=?", (NOW + 1,))
        self.now = NOW + 1
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "preview")
        self.assertEqual(self.jobs()[0]["status"], "ready")
        self.assertFalse(self.client.writes())

    def test_missing_saved_session_recovers_after_same_account_reconnect(self):
        self.enable()
        self.add()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET session=NULL,verified_at=NULL")
        disconnected = offers.OfferWorker(clock=lambda: self.now)
        with patch.object(offers.time, "time", return_value=NOW):
            disconnected.tick()
        self.assertEqual(offers.state()["pause_reason"], "auth")
        self.assertEqual(self.jobs()[0]["status"], "queued")

        self.manual_reconnect(at=NOW + 1)
        self.now = NOW + 2
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "live")
        self.assertEqual(self.jobs()[0]["status"], "sent")
        self.assertEqual(len(self.client.writes()), 1)

    def manual_reconnect(self, *, at, user_id="111"):
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_buyer SET user_id=?,verified_at=?,session=?",
                (user_id, at, b"fresh-offline-session"),
            )
            conn.execute(
                """INSERT OR REPLACE INTO vinted_buyer_event
                (channel,event_id,buyer_id,kind,checked,sent)
                VALUES ('connection','offline-reconnect',?,'reconnected',?,1)""",
                (user_id, at + 0.01),
            )

    def test_restricted_read_recovers_once_after_explicit_same_account_reconnect(self):
        self.enable(history="three_months")
        self.add(at=NOW - 86400)
        since = offers.state()["since"]
        with patch.object(offers.time, "time", return_value=NOW):
            offers.pause("restricted")
        self.manual_reconnect(at=NOW + 1)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_offer_settings SET next_send=?,cooldown_until=?",
                (NOW + 180, NOW + 120),
            )
        self.now = NOW + 2
        self.worker.tick()
        config = offers.state()
        self.assertEqual((config["mode"], config["pause_reason"]), ("live", ""))
        self.assertEqual(config["since"], since)
        self.assertEqual(config["history"], "three_months")
        self.assertEqual((config["next_send"], config["cooldown_until"]), (NOW + 180, NOW + 120))
        self.factory.assert_not_called()

        # The explicit reconnect authorizes one normal check, not a retry loop.
        def refused(method, path, body):
            if path == buyer.NOTIFICATIONS_PATH:
                raise buyer.BuyerError("refused", 403, reason="forbidden")

        self.client.fail = refused
        self.now = NOW + 180
        with patch.object(offers.time, "time", return_value=self.now):
            self.worker.tick()
        self.assertEqual(offers.state()["pause_reason"], "restricted")
        self.now += 400
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET verified_at=?", (self.now,))
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertEqual(self.factory.call_count, 1)
        self.assertFalse(self.client.writes())

    def test_manual_reconnect_does_not_resume_manual_pause_changed_account_or_uncertain_send(self):
        for reason, user_id, uncertain in (
            ("", "111", False),
            ("restricted", "999", False),
            ("restricted", "111", True),
        ):
            with self.subTest(reason=reason, user_id=user_id, uncertain=uncertain):
                self.now = NOW
                with closing(search_settings.connection()) as conn, conn:
                    conn.execute("DELETE FROM vinted_offer_jobs")
                    conn.execute("DELETE FROM vinted_offer_events")
                    conn.execute("UPDATE vinted_buyer SET user_id='111',verified_at=?", (NOW,))
                self.enable()
                if uncertain:
                    job = self.add()
                    with patch.object(offers.time, "time", return_value=NOW):
                        offers._finish(job, "uncertain", "uncertain")
                with patch.object(offers.time, "time", return_value=NOW):
                    offers.pause(reason)
                self.manual_reconnect(at=NOW + 1, user_id=user_id)
                self.now = NOW + 2
                self.worker.tick()
                self.assertEqual(offers.state()["mode"], "paused")
        self.factory.assert_not_called()

    def declined_chat(self, *, legacy=False):
        self.enable(history="three_months")
        previous = self.add(item=1010, recipient=230, at=NOW - 1800)
        offers._finish(previous, "sent", offer_id="800", sent_at=NOW - 360)
        failed = self.add(at=NOW - 1200)
        other = self.add(item=1002, recipient=223, at=NOW - 900)
        if legacy:
            offers._finish(failed, "queued", "restricted")
            with patch.object(offers.time, "time", return_value=NOW):
                offers.pause("restricted")
        else:
            def refuse(method, path, body):
                if path == "/messaging/main/inquiries":
                    raise buyer.BuyerError("declined", 403, reason="forbidden", stage="inquiry_post")
            self.client.fail = refuse
            self.worker.tick()
            self.client.fail = None
            self.assertEqual(self.jobs()[1]["reason"], "inquiry_review")
            self.assertEqual(self.jobs()[1]["status"], "skipped")
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertFalse(self.client.writes())
        return failed, other

    def renew_seller(self, when):
        with patch.object(buyer.time, "time", return_value=when):
            buyer.record_auth("renewed", "renewal", 200)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET verified_at=? WHERE id=1", (when + 1,))

    def test_isolated_refusal_holds_chat_and_requires_later_renewal_and_identity(self):
        failed, other = self.declined_chat()
        self.now = NOW + 901
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET verified_at=?", (NOW + 200,))
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.renew_seller(NOW + 300)
        offers._recover(NOW + 899)
        self.assertEqual(offers.state()["mode"], "paused")
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "live")
        self.assertEqual([j["id"] for j in self.jobs() if j["reason"] == "inquiry_review"], [failed])
        self.assertEqual(self.jobs()[-1]["id"], other)
        self.assertEqual(self.jobs()[-1]["status"], "sent")
        self.assertEqual(self.client.recipient_id, "223")
        self.assertEqual(len(self.client.writes()), 1)
        self.now += 3600
        self.worker.tick()
        self.assertEqual(len(self.client.writes()), 1)

    @patch.dict("os.environ", MSJ_OFFERS_CONTINUE="1")
    def test_dedicated_seller_waits_briefly_for_home_and_honours_racing_pause(self):
        from contextlib import contextmanager
        self.enable()
        self.add()
        waits = []
        @contextmanager
        def local_lock(*, wait_seconds):
            waits.append(wait_seconds)
            offers.pause("")
            yield
        with patch.object(offers, "seller_role", return_value="seller"), patch.object(
                offers.buyer, "exclusive", local_lock):
            self.worker.tick()
        self.assertEqual(waits, [1.0])
        self.factory.assert_not_called()
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertEqual(self.jobs()[0]["status"], "queued")

    @patch.dict("os.environ", MSJ_OFFERS_CONTINUE="1")
    def test_shared_buyer_never_gets_offer_lock_priority(self):
        from contextlib import nullcontext
        self.enable()
        self.add()
        with patch.object(offers, "seller_role", return_value="buyer"), patch.object(
                offers.buyer, "exclusive", return_value=nullcontext()) as lock:
            self.worker.tick()
        lock.assert_called_once_with(wait_seconds=0)
        self.assertEqual(self.jobs()[0]["status"], "sent")

    @patch.dict("os.environ", MSJ_OFFERS_CONTINUE="1")
    def test_held_inquiries_leave_live_queue_paced_and_never_repeat(self):
        self.enable(history="three_months")
        for n in range(3):
            self.add(item=1001+n, recipient=222+n)
        def reject(method, path, body):
            if path == "/messaging/main/inquiries":
                raise buyer.BuyerError("no", 403, reason="forbidden", stage="inquiry_post")
        self.client.fail = reject
        for delay in (offers.SEND_GAP, offers.SEND_GAP):
            self.worker.tick()
            self.assertEqual(offers.state()["mode"], "live")
            self.assertEqual(offers.state()["next_send"], self.now + delay)
            self.now += delay - 1
            self.worker.tick()
            self.assertFalse(self.client.writes())
            self.now += 1
        self.client.fail = None
        self.worker.tick()
        self.assertEqual([j["status"] for j in self.jobs()], ["skipped", "skipped", "sent"])
        self.assertEqual(self.client.recipient_id, "224")
        self.assertEqual(len(self.client.writes()), 1)
        self.assertEqual([body["receiver_id"] for _, path, body in self.client.calls
                          if path == "/messaging/main/inquiries"], ["222", "223", "224"])

    @patch.dict("os.environ", MSJ_OFFERS_CONTINUE="1")
    def test_only_cumulative_chat_spacing_can_return_to_one_normal_slot(self):
        self.enable()
        self.add()
        job = self.worker.claim(offers.state())
        offers._hold_declined_inquiry(job, offers.state(), self.now)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_settings SET next_send=?,cooldown_until=?",
                         (NOW+720, NOW+450))
        offers._recover(NOW+10)
        self.assertEqual(offers.state()["next_send"], NOW+720)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_settings SET next_send=?,cooldown_until=0", (NOW+725,))
        offers._recover(NOW+20)
        self.assertEqual(offers.state()["next_send"], NOW+725)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_settings SET next_send=?", (NOW+720,))
        offers._recover(NOW+30)
        self.assertEqual(offers.state()["next_send"], NOW+offers.SEND_GAP)
        self.assertEqual(self.jobs()[0]["status"], "skipped")

    def test_continuation_upgrades_only_recorded_declined_chat(self):
        self.declined_chat()
        with patch.dict("os.environ", MSJ_OFFERS_CONTINUE="1"):
            self.now += 1
            self.worker.tick()
            self.assertEqual(offers.state()["mode"], "live")
            self.assertFalse(self.client.writes())
            self.now += offers.SEND_GAP
            self.worker.tick()
            self.assertEqual([j["status"] for j in self.jobs()], ["sent", "skipped", "sent"])
            self.assertEqual(self.client.recipient_id, "223")
            self.assertEqual(len(self.client.writes()), 1)

    def test_continuation_never_releases_account_or_manual_holds(self):
        self.declined_chat()
        self.now += 3600
        with patch.dict("os.environ", MSJ_OFFERS_CONTINUE="1"):
            with closing(search_settings.connection()) as conn, conn:
                conn.execute("UPDATE vinted_buyer SET user_id='222'")
            self.worker.tick()
            self.assertEqual(offers.state()["mode"], "paused")
            with closing(search_settings.connection()) as conn, conn:
                conn.execute("UPDATE vinted_buyer SET user_id='111'")
                conn.execute("UPDATE vinted_offer_jobs SET status='uncertain' WHERE item_id='1002'")
            self.worker.tick()
            self.assertEqual(offers.state()["mode"], "paused")
            with closing(search_settings.connection()) as conn, conn:
                conn.execute("UPDATE vinted_offer_jobs SET status='queued' WHERE item_id='1002'")
            for reason in ("restricted", ""):
                offers.pause(reason)
                self.worker.tick()
                self.assertEqual(offers.state()["mode"], "paused")
            self.assertFalse(self.client.writes())

    @patch.dict("os.environ", MSJ_OFFERS_CONTINUE="1")
    def test_inquiry_with_retry_after_or_challenge_does_not_continue(self):
        self.enable()
        self.add()
        def reject(method, path, body):
            if path == "/messaging/main/inquiries":
                raise buyer.BuyerError("no", 403, reason="forbidden",
                                       stage="inquiry_post", retry_after=600)
        self.client.fail = reject
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertGreaterEqual(offers.state()["cooldown_until"], self.now + 600)
        self.assertFalse(self.client.writes())

    def test_reviewed_legacy_pause_is_scoped_to_exact_job_and_time(self):
        failed, other = self.declined_chat(legacy=True)
        self.renew_seller(NOW + 100)
        self.now += 3600
        for value in ("", "1", f"{other}:{int(NOW)}", f"{failed}:{int(NOW) - 100}"):
            with patch.dict("os.environ", MSJ_OFFERS_REVIEWED_INQUIRY=value):
                self.worker.tick()
                self.assertEqual(offers.state()["mode"], "paused")
        with patch.dict("os.environ", MSJ_OFFERS_REVIEWED_INQUIRY=f"{failed}:{int(NOW)}"):
            self.worker.tick()
            self.assertEqual(offers.state()["mode"], "live")
            self.assertEqual(self.jobs()[1]["reason"], "inquiry_review")
            self.assertEqual(self.client.recipient_id, "223")
            self.assertEqual(len(self.client.writes()), 1)
            offers.pause("")
            self.worker.tick()
            self.assertEqual(offers.state()["mode"], "paused")

    def test_second_decline_without_intervening_success_stays_paused(self):
        self.declined_chat()
        self.renew_seller(NOW + 100)
        self.now += 1800
        offers._recover(self.now)
        config = offers.state()
        self.assertEqual(config["mode"], "live")
        job = self.worker.claim(config)
        offers._hold_declined_inquiry(job, config, self.now)
        self.renew_seller(self.now + 100)
        self.now += 1800
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertFalse(self.client.writes())

    def test_declined_inquiry_does_not_clear_account_or_send_holds(self):
        self.declined_chat()
        self.renew_seller(NOW + 100)
        self.now += 2000
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET user_id='other'")
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET user_id='111'")
            conn.execute("UPDATE vinted_offer_jobs SET status='uncertain' WHERE item_id='1002'")
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertFalse(self.client.writes())

    def test_buyer_renewal_cannot_release_separate_sellers_inquiry_hold(self):
        import vinted_accounts
        import vinted_seller

        self.declined_chat()
        with closing(search_settings.connection()) as conn, conn:
            vinted_accounts.preserve_seller(conn)
            conn.execute("UPDATE vinted_buyer SET user_id='222'")
            conn.execute("UPDATE vinted_seller SET verified_at=?", (NOW + 500,))
        self.renew_seller(NOW + 100)  # The original table now belongs to the buyer.
        self.now += 1200
        offers._recover(self.now)
        self.assertEqual(offers.state()["mode"], "paused")
        with patch.object(buyer.time, "time", return_value=NOW + 400):
            vinted_seller.record_auth("renewed", "renewal", 200)
        offers._recover(self.now)
        self.assertEqual(offers.state()["mode"], "live")
        self.assertEqual(self.jobs()[1]["reason"], "inquiry_review")
        self.assertFalse(self.client.writes())

    def test_automatic_connection_confirmation_does_not_reopen_refused_offers(self):
        self.enable()
        with patch.object(offers.time, "time", return_value=NOW):
            offers.pause("restricted")
        self.manual_reconnect(at=NOW + 1)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer_event SET kind='recovered'")
        self.now = NOW + 2
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.factory.assert_not_called()

    def test_cookie_scope_pause_requires_manual_reconnect_and_keeps_queue(self):
        self.enable()
        self.add()
        self.factory.side_effect = buyer.BuyerError(
            "Original cookie details required", reason="api_cookie_scope"
        )
        with patch.object(offers.time, "time", return_value=NOW):
            self.worker.tick()
        self.assertEqual(offers.state()["pause_reason"], "cookie_scope")
        self.assertEqual(self.jobs()[0]["status"], "queued")
        self.factory.side_effect = None
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET verified_at=?", (NOW + 1,))
        self.now = NOW + 2
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertEqual(self.factory.call_count, 1)
        self.manual_reconnect(at=NOW + 3)
        self.now = NOW + 4
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "live")
        self.assertEqual(self.jobs()[0]["status"], "sent")
        self.assertEqual(len(self.client.writes()), 1)

    def test_auth_recovery_requires_fresh_verification_and_automatic_pause(self):
        for reason, user_id, verified_at, session in (
            ("", "111", NOW + 1, b"offline"),
            ("restricted", "111", NOW + 1, b"offline"),
            ("uncertain", "111", NOW + 1, b"offline"),
            ("shape", "111", NOW + 1, b"offline"),
            ("auth", "999", NOW + 1, b"offline"),
            ("auth", "111", NOW, b"offline"),
            ("auth", "111", NOW + 1000, b"offline"),
            ("auth", "111", NOW + 1, None),
        ):
            with self.subTest(reason=reason, user_id=user_id, verified_at=verified_at):
                with closing(search_settings.connection()) as conn, conn:
                    conn.execute(
                        "UPDATE vinted_buyer SET user_id='111',verified_at=?,session=?",
                        (NOW, b"offline"),
                    )
                self.enable()
                with patch.object(offers.time, "time", return_value=NOW):
                    offers.pause(reason)
                with closing(search_settings.connection()) as conn, conn:
                    conn.execute(
                        "UPDATE vinted_buyer SET user_id=?,verified_at=?,session=?",
                        (user_id, verified_at, session),
                    )
                self.now = NOW + 2
                self.worker.tick()
                self.assertEqual(offers.state()["mode"], "paused")
                self.factory.assert_not_called()

    def test_auth_failure_after_offer_never_auto_resumes_on_session_refresh(self):
        self.enable()
        self.add()

        def expired(method, path, body):
            if path.endswith("/offers"):
                raise buyer.BuyerError("expired", 401, reason="credentials")

        self.client.fail = expired
        with patch.object(offers.time, "time", return_value=NOW):
            self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "uncertain")
        self.add(item=1002)
        self.client.fail = None
        self.now = NOW + 400
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET verified_at=?", (self.now,))
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertEqual(len(self.client.writes()), 1)

    def test_owner_reviewed_old_uncertain_offer_stays_quarantined_after_recovery(self):
        self.enable()
        old = self.add()
        with patch.object(offers.time, "time", return_value=NOW):
            offers._finish(old, "uncertain", "network")
            offers.pause("uncertain")
        self.now = NOW + 400
        self.enable()
        self.add(item=1002)
        with patch.object(offers.time, "time", return_value=self.now):
            offers.pause("auth")
        self.now += 1
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET verified_at=?", (self.now,))
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "live")
        self.assertEqual([j["status"] for j in self.jobs()], ["uncertain", "sent"])
        self.assertEqual(len(self.client.writes()), 1)

    def test_503_after_offer_write_is_uncertain_and_never_replayed(self):
        self.enable()
        self.add()

        def unavailable(method, path, body):
            if path.endswith("/offers"):
                raise buyer.BuyerError("unavailable", 503)

        self.client.fail = unavailable
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "uncertain")
        self.assertEqual(offers.state()["pause_reason"], "uncertain")
        self.client.fail = None
        self.now += 400
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertEqual(len(self.client.writes()), 1)

    def test_network_failure_after_offer_is_uncertain_and_never_replayed(self):
        self.enable()
        self.add()

        def failed(method, path, body):
            if path.endswith("/offers"):
                raise buyer.BuyerError("network", reason="network")

        self.client.fail = failed
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "uncertain")
        self.assertEqual(offers.state()["mode"], "paused")
        self.client.fail = None
        self.now += 400
        self.enable()
        self.worker.tick()
        self.assertEqual(len(self.client.writes()), 1)

    def test_unreadable_success_is_uncertain_not_sent(self):
        self.enable()
        self.add()
        self.client.offer_result = {"code": 0}
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "uncertain")
        self.assertIsNone(offers.state()["last_sent"])

    def test_interrupted_send_is_not_reclaimed_or_replayed(self):
        self.enable()
        job_id = self.add()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_offer_jobs SET status='sending',lease_until=? WHERE id=?",
                (NOW - 1, job_id),
            )
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "uncertain")
        self.assertEqual(offers.state()["mode"], "paused")
        self.factory.assert_not_called()

    def test_expired_check_restarts_safely_and_skip_is_persistent(self):
        self.enable("preview")
        first = self.add()
        second = self.add(item=1002)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_offer_jobs SET status='checking',lease_until=? WHERE id=?",
                (NOW - 1, first),
            )
        self.assertTrue(offers.cancel(second))
        self.worker.tick()
        self.assertEqual([j["status"] for j in self.jobs()], ["ready", "skipped"])
        self.assertTrue(offers.cancel(first))

    def test_account_swap_stops_all_work_before_marketplace_writes(self):
        self.enable()
        self.add()
        self.client._verified_session = ("999", b"offline", {})
        self.worker.tick()
        self.assertEqual(offers.state()["pause_reason"], "account_changed")
        self.assertFalse(self.client.calls)

    def test_busy_buyer_lock_does_not_wait_or_issue_requests(self):
        self.enable()
        with patch.object(
            buyer, "exclusive", side_effect=buyer.BuyerError("busy", reason="busy")
        ):
            self.worker.tick()
        self.factory.assert_not_called()
        self.assertEqual(offers.state()["mode"], "live")

    def test_busy_storage_before_account_access_waits_without_pausing(self):
        self.enable("preview")
        self.client.notifications = [notification()]
        with patch.object(
            offers,
            "_recover",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            self.worker.tick()
        self.factory.assert_not_called()
        self.assertEqual(offers.state()["mode"], "preview")
        self.worker.tick()
        self.assertEqual(len(self.jobs()), 1)
        self.assertFalse(self.client.writes())

    def test_storage_recovery_must_finish_before_expired_sends_are_considered(self):
        self.enable()
        job_id = self.add()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_offer_jobs SET status='sending',lease_until=? WHERE id=?",
                (NOW - 1, job_id),
            )
        with patch.object(
            offers,
            "_recover",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            self.worker.tick()
        self.factory.assert_not_called()
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "uncertain")
        self.assertEqual(offers.state()["mode"], "paused")
        self.factory.assert_not_called()

    def test_non_busy_storage_failure_still_fails_closed(self):
        self.enable()
        with patch.object(
            offers, "_recover", side_effect=sqlite3.OperationalError("disk I/O error")
        ), self.assertRaises(sqlite3.OperationalError):
            self.worker.tick()
        self.factory.assert_not_called()

    def test_preview_does_not_require_autobuy_permission(self):
        self.enable("preview")
        self.add()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET enabled=0 WHERE id=1")
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "ready")

    def test_current_wardrobe_api_and_listing_page_recheck_price(self):
        self.client.wardrobe = [
            self.client.request("GET", "/api/v2/items/1001")["item"]
        ]
        self.client.price = "30.00"
        reader = offers.SellerItems(lambda: self.now)
        data = reader.read(self.client, {"account_id": "111", "item_id": "1001"})
        self.assertEqual(
            offers.checked_item(
                data, {"account_id": "111", "item_id": "1001"}, "penny"
            )["offer_price"],
            2850,
        )
        self.assertTrue(
            any(
                c[1] == "/api/v2/wardrobe/111/items?page=1&per_page=96&order=relevance"
                for c in self.client.calls
            )
        )

    def test_default_worker_runs_notification_wardrobe_page_conversation_offer_flow(
        self,
    ):
        self.enable()
        self.client.notifications = [notification()]
        self.client.wardrobe = [
            self.client.request("GET", "/api/v2/items/1001")["item"]
        ]
        worker = offers.OfferWorker(client_factory=self.factory, clock=lambda: self.now)
        worker.tick()
        self.now += offers.LIKE_DELAY
        worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "sent")
        self.assertEqual(self.jobs()[0]["offer_price"], 2150)
        self.assertEqual(len(self.client.writes()), 1)
        self.assertTrue(
            any("/wardrobe/111/items?" in path for _, path, _ in self.client.calls)
        )

    def test_default_worker_keeps_older_wardrobe_item_queued_between_pages(self):
        self.enable()
        self.add(item=1099)
        self.client.wardrobe = [
            self.client.request("GET", f"/api/v2/items/{1000+i}")["item"]
            for i in range(100)
        ]
        worker = offers.OfferWorker(client_factory=self.factory, clock=lambda: self.now)
        worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "queued")
        self.assertEqual(self.jobs()[0]["reason"], "inventory")
        self.now += 5
        worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "sent")

    def test_wardrobe_pagination_yields_between_pages_and_keeps_old_items(self):
        self.client.wardrobe = [
            self.client.request("GET", f"/api/v2/items/{1000+i}")["item"]
            for i in range(100)
        ]
        job = {"account_id": "111", "item_id": "1099"}
        reader = offers.SellerItems(lambda: self.now)
        with self.assertRaises(offers.InventoryPending):
            reader.read(self.client, job)
        self.now += 5
        data = reader.read(self.client, job)
        self.assertEqual(data["item"]["id"], "1099")
        pages = [c for c in self.client.calls if c[1].startswith("/api/v2/wardrobe/")]
        self.assertEqual(len(pages), 2)

    def test_missing_or_closed_wardrobe_item_cannot_be_offered(self):
        job = {"account_id": "111", "item_id": "1001"}
        with self.assertRaises(offers.OfferCheck) as absent:
            offers.SellerItems(lambda: self.now).read(self.client, job)
        self.assertEqual(absent.exception.reason, "inventory_missing")
        self.client.wardrobe = [
            dict(
                self.client.request("GET", "/api/v2/items/1001")["item"], is_closed=True
            )
        ]
        with self.assertRaises(offers.OfferCheck):
            offers.SellerItems(lambda: self.now).read(self.client, job)
        self.assertFalse(self.client.writes())

    def test_cooldown_cannot_be_cleared_by_resume(self):
        self.enable()
        self.add()
        self.client.fail = lambda *args: (_ for _ in ()).throw(
            buyer.BuyerError("wait", 429, reason="rate_limited", retry_after=3600)
        )
        self.worker.tick()
        self.assertEqual(offers.state()["cooldown_until"], NOW + 3600)
        self.client.fail = None
        self.now += 900
        self.enable()
        count = len(self.client.calls)
        self.worker.tick()
        self.assertEqual(len(self.client.calls), count)
        self.now = NOW + 3601
        self.worker.tick()
        self.assertEqual(len(self.client.writes()), 1)

    def test_read_cooldown_automatically_resumes_across_worker_restart(self):
        self.enable(history="three_months")
        self.add()
        self.client.fail = lambda *args: (_ for _ in ()).throw(
            buyer.BuyerError("wait", 429, reason="rate_limited", retry_after=1200)
        )
        self.worker.tick()
        config = offers.state()
        self.assertEqual(config["mode"], "live")
        self.assertEqual(config["pause_reason"], "cooldown")
        calls = len(self.client.calls)
        self.client.fail = None
        for offset in (100, 900, 1199):
            self.now = NOW + offset
            offers.OfferWorker(
                client_factory=self.factory,
                clock=lambda: self.now,
                item_reader=self.item_read,
            ).tick()
        self.assertEqual(len(self.client.calls), calls)
        self.now = NOW + 1200
        offers.OfferWorker(
            client_factory=self.factory,
            clock=lambda: self.now,
            item_reader=self.item_read,
        ).tick()
        self.assertEqual(self.jobs()[0]["status"], "sent")
        self.assertEqual(len(self.client.writes()), 1)
        self.assertEqual(offers.state()["pause_reason"], "")
        self.assertEqual(offers.state()["history"], "three_months")

    def test_cooldown_before_an_offer_write_retains_the_job_and_active_mode(self):
        self.enable()
        self.add()

        def limited(method, path, body):
            if path == "/api/v2/items/1001":
                raise buyer.BuyerError(
                    "wait", 429, reason="rate_limited", retry_after=900
                )

        self.client.fail = limited
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "queued")
        self.assertEqual(offers.state()["mode"], "live")
        self.client.fail = None
        self.now = NOW + 900
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "sent")
        self.assertEqual(len(self.client.writes()), 1)

    def test_renewal_cooldown_has_a_deadline_and_does_not_disable_offers(self):
        self.enable()
        self.add()
        self.factory.side_effect = buyer.BuyerError(
            "wait", reason="renewal_cooldown", retry_after=3600
        )
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "live")
        self.assertEqual(offers.retry_deadline(offers.state()), NOW + 3600)
        count = self.factory.call_count
        self.now = NOW + 3599
        self.worker.tick()
        self.assertEqual(self.factory.call_count, count)
        self.factory.side_effect = None
        self.now = NOW + 3600
        self.worker.tick()
        self.assertEqual(len(self.client.writes()), 1)

    def test_manual_pause_during_cooldown_is_not_automatically_undone(self):
        self.enable()
        self.add()
        self.client.fail = lambda *args: (_ for _ in ()).throw(
            buyer.BuyerError("wait", 429, reason="rate_limited")
        )
        self.worker.tick()
        offers.pause("")
        self.client.fail = None
        self.now = NOW + 4000
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertFalse(self.client.writes())

    def test_rate_limit_after_attempted_offer_never_auto_resumes_or_replays(self):
        self.enable()
        self.add()

        def limited(method, path, body):
            if path.endswith("/offers"):
                raise buyer.BuyerError("wait", 429, reason="rate_limited")

        self.client.fail = limited
        self.worker.tick()
        self.assertEqual(self.jobs()[0]["status"], "uncertain")
        self.assertEqual(offers.state()["mode"], "paused")
        attempts = len(self.client.writes())
        self.client.fail = None
        self.now = NOW + 4000
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertEqual(len(self.client.writes()), attempts)

    def test_upgrade_recovers_expired_legacy_read_cooldown_without_resetting_history(
        self,
    ):
        self.enable(history="three_months")
        self.add()
        since = offers.state()["since"]
        offers.pause("cooldown")
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "ALTER TABLE vinted_offer_settings DROP COLUMN cooldown_recovery_version"
            )
            conn.execute(
                "UPDATE parameters SET value='28' WHERE key='msj_search_schema'"
            )
            conn.execute(
                "UPDATE vinted_offer_settings SET cooldown_until=?", (NOW - 1,)
            )
        backup = search_settings.ensure_schema()
        self.assertTrue(backup)
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "live")
        self.assertEqual(offers.state()["since"], since)
        self.assertEqual(len(self.client.writes()), 1)

    def test_legacy_cooldown_recovery_waits_until_the_original_deadline(self):
        self.enable()
        self.add()
        offers.pause("cooldown")
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_offer_settings SET cooldown_until=?", (NOW + 1200,)
            )
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "live")
        self.factory.assert_not_called()
        self.now = NOW + 1199
        self.worker.tick()
        self.factory.assert_not_called()
        self.now = NOW + 1200
        self.worker.tick()
        self.assertEqual(len(self.client.writes()), 1)

    def test_legacy_manual_pause_is_never_restored_from_an_older_live_setting(self):
        self.enable()
        self.add()
        offers.pause("cooldown")
        offers.pause("")
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_offer_settings SET cooldown_until=?", (NOW - 1,)
            )
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.factory.assert_not_called()

    def test_legacy_recovery_never_resumes_unknown_writes_or_manual_pauses(self):
        for status in ["uncertain", "sending"]:
            self.enable()
            job = self.add(item=1000 + len(self.jobs()))
            offers.pause("cooldown")
            with closing(search_settings.connection()) as conn, conn:
                conn.execute(
                    "UPDATE vinted_offer_settings SET cooldown_until=?,cooldown_recovery_version=0",
                    (NOW - 1,),
                )
                conn.execute(
                    "UPDATE vinted_offer_jobs SET status=?,lease_until=? WHERE id=?",
                    (status, NOW + 600, job),
                )
            self.worker.tick()
            self.assertEqual(offers.state()["mode"], "paused")
            self.assertFalse(self.client.writes())

    def test_retry_after_headers_are_carried_without_echoing_response(self):
        response = Mock(
            status_code=429, headers={"Retry-After": "1200"}, text="private body"
        )
        error = buyer.response_error(response, {"message": "private body"}, "request")
        self.assertEqual(error.retry_after, 1200)
        self.assertNotIn("private body", str(error))

    def test_unknown_item_availability_pauses_before_contacting_anyone(self):
        self.enable()
        self.add()
        item = self.client.request("GET", "/api/v2/items/1001")["item"]
        item.pop("is_closed")
        self.client.items["1001"] = item
        self.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertFalse(any(c[0] == "POST" for c in self.client.calls))


class OfferGatewayTests(DatabaseFixture, unittest.TestCase):
    def test_only_exact_read_only_gateway_has_web_headers(self):
        from test_vinted_network import response

        client = buyer.Client()
        client.solver_attempted = True
        try:
            with patch.object(
                client.session,
                "request",
                return_value=response(data={"notifications": []}),
            ) as request:
                result = client.request(
                    "GET", buyer.NOTIFICATIONS_PATH, params={"page": 2, "per_page": 20}
                )
            self.assertEqual(result, {"notifications": []})
            self.assertEqual(
                request.call_args.args,
                (
                    "GET",
                    "https://api.vinted.co.uk/inbox-notifications/v1/notifications",
                ),
            )
            self.assertEqual(
                request.call_args.kwargs["params"], {"page": 2, "per_page": 20}
            )
            self.assertEqual(
                request.call_args.kwargs["headers"],
                {
                    "Platform": "web",
                    "X-Next-App": "marketplace-web",
                    "Sec-Fetch-Site": "same-site",
                },
            )
            self.assertFalse(request.call_args.kwargs["allow_redirects"])
            self.assertNotIn("Authorization", client.session.headers)
        finally:
            client.session.close()

    def test_gateway_rejects_mutations_or_unbounded_parameters_before_network(self):
        client = buyer.Client()
        try:
            with patch.object(client.session, "request") as request:
                for method, body, params in (
                    ("POST", None, {"page": 1, "per_page": 20}),
                    ("GET", {"anything": "not allowed"}, {"page": 1, "per_page": 20}),
                    ("GET", None, {"page": True, "per_page": 20}),
                    ("GET", None, {"page": 0, "per_page": 20}),
                    ("GET", None, {"page": 1, "per_page": 101}),
                    (
                        "GET",
                        None,
                        {"page": 1, "per_page": 20, "url": "https://untrusted.invalid"},
                    ),
                    ("GET", None, None),
                ):
                    with self.assertRaises(buyer.BuyerError):
                        client.request(
                            method, buyer.NOTIFICATIONS_PATH, body, params=params
                        )
                request.assert_not_called()
        finally:
            client.session.close()

    def test_gateway_refusal_never_replays_an_old_route(self):
        from test_vinted_network import response

        client = buyer.Client()
        client.solver_attempted = True
        try:
            with patch.object(
                client.session,
                "request",
                return_value=response(status=404, text="not found"),
            ) as request, self.assertRaises(buyer.BuyerError):
                client.request(
                    "GET",
                    buyer.NOTIFICATIONS_PATH,
                    params={"page": 1, "per_page": 20},
                )
            self.assertEqual(request.call_count, 1)
        finally:
            client.session.close()


class OfferRouteTests(DashboardTests):
    def test_offers_warning_test_is_owner_only_csrf_protected_and_does_not_change_queue(self):
        from unittest.mock import AsyncMock

        self.assertEqual(self.client.post("/offers/test-warning").status_code, 400)
        self.owner()
        with self.client.session_transaction() as session:
            session.pop("owner")
        self.assertEqual(
            self.client.post("/offers/test-warning", data={"csrf": "offline-csrf"}).location,
            "/login",
        )
        self.owner()
        self.assertEqual(self.client.post("/offers/test-warning").status_code, 400)
        before = offers.state()
        with patch("vinted_offer_notices.send_test", new_callable=AsyncMock, return_value="Test accepted") as send:
            response = self.client.post("/offers/test-warning", data={"csrf": "offline-csrf"})
        self.assertEqual(response.status_code, 302)
        send.assert_awaited_once()
        self.assertEqual(offers.state(), before)

    def test_mode_selector_and_cooldown_notice_match_the_saved_state(self):
        self.owner()
        body = self.client.get("/offers").data
        self.assertIn(b'<option value="paused" selected>', body)
        self.assertNotIn(b'<option value="preview" selected>', body)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_offer_settings SET mode='live',pause_reason='cooldown',cooldown_until=?",
                (__import__("time").time() + 3600,),
            )
        body = self.client.get("/offers").data
        self.assertIn(b"Cooling down", body)
        self.assertIn(b"Offers are waiting for a successful Vinted favourites check", body)
        self.assertIn(b"at or after", body)
        self.assertIn(b'<option value="live" selected>', body)

    def test_owner_can_enable_three_month_history_and_see_five_minute_rule(self):
        self.owner()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_buyer SET user_id='111',verified_at=?,session=? WHERE id=1",
                (NOW, b"offline-sealed"),
            )
        response = self.client.post(
            "/offers/settings",
            data={
                "csrf": "offline-csrf",
                "mode": "live",
                "rounding": "half_pound",
                "history": "three_months",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(offers.state()["mode"], "live")
        self.assertEqual(offers.state()["history"], "three_months")
        page = self.client.get("/offers").data
        self.assertIn(b"Last 3 months, then new favourites", page)
        self.assertIn(b"New likes wait 5 minutes from the like", page)

    def test_offers_auth_csrf_render_and_pause(self):
        self.assertEqual(self.client.get("/offers").location, "/login")
        self.owner()
        self.assertEqual(self.client.get("/offers").status_code, 200)
        self.assertIn(b"Offers to favourites", self.client.get("/offers").data)
        self.assertEqual(self.client.post("/offers/pause").status_code, 400)
        self.assertEqual(self.client.post("/offers/1/recheck").status_code, 400)
        self.assertEqual(self.client.post("/offers/1/open-vinted").status_code, 400)
        self.assertEqual(
            self.client.post(
                "/offers/1/recheck", data={"csrf": "offline-csrf"}
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                "/offers/settings",
                data={
                    "csrf": "offline-csrf",
                    "mode": "live",
                    "rounding": "penny",
                    "history": "today",
                },
            ).status_code,
            302,
        )
        self.assertEqual(offers.state()["mode"], "paused")  # No connected account.
        self.assertEqual(
            self.client.post(
                "/offers/pause", data={"csrf": "offline-csrf"}
            ).status_code,
            302,
        )

    def test_queue_text_is_escaped_and_reads_never_send_offers(self):
        self.owner()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_settings SET account_id='111'")
            conn.execute(
                """INSERT INTO vinted_offer_jobs
                (account_id,item_id,recipient_id,notification_id,liked_at,created,title)
                VALUES ('111','1001','222','1',?,?,'<script>unsafe</script>')""",
                (NOW, NOW),
            )
        with patch.object(buyer, "connected_client") as factory:
            data = self.client.get("/offers").data
        self.assertNotIn(b"<script>unsafe</script>", data)
        self.assertIn(b"&lt;script&gt;", data)
        factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()

