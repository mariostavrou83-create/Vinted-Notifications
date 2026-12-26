"""First keyword page after a long outage, using the real SQLite alert queue."""

import os
import unittest
from contextlib import closing
from queue import Queue
from types import SimpleNamespace
from unittest.mock import patch

import alert_controls
import dashboard_store
import db
import search_settings
import test_vinted_keywords as fixtures
import vinted_keywords


class SavedSearchRestartTests(fixtures.DatabaseFixture, unittest.TestCase):
    save = fixtures.KeywordTests.save
    variant_batch = fixtures.KeywordTests.variant_batch

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {
            "MSJ_SEARCH_OPPORTUNITY": "1", "MSJ_SEARCH_SPRINT": "1",
        }))

    def prime(self, **changes):
        variant, = self.save("fur", **changes)
        self.assertEqual(self.variant_batch(variant, [500]), [])
        saved, = vinted_keywords.rows(1)
        self.assertTrue(saved["primed"])
        self.assertEqual((saved["max_item_id"], saved["last_check"]), (500, 1000))
        return saved

    def page(self, variant, ids, stamps, *, started=3901.0, now=3902.0):
        source, output = Queue(), Queue()
        items = []
        for item_id in ids:
            item = SimpleNamespace(
                id=item_id, title="fur cardigan", brand_title="Hollister",
                price="15", currency="GBP", photo=None,
                url=f"https://www.vinted.co.uk/items/{item_id}",
                has_real_timestamp=False, raw_timestamp=now, observed_at=now,
            )
            if item_id in stamps:
                item.shared_rise_at = stamps[item_id]
            items.append(item)
        batch = (items, 1, variant["url"], variant["id"])
        source.put(batch if started is None else batch + (started,))
        with patch.object(self.core, "time", return_value=now):
            self.core.clear_item_queue(source, output)
        return [int(output.get_nowait()[1].rsplit("/", 1)[1]) for _ in range(output.qsize())]

    def outbox(self):
        with closing(search_settings.connection()) as conn:
            return [int(row[0]) for row in conn.execute(
                "SELECT item_id FROM alert_outbox WHERE status='pending' ORDER BY item_id"
            )]

    def test_only_risen_item_notifies_then_whole_page_advances(self):
        variant = self.prime()
        self.assertEqual(self.page(variant, [503, 502, 501], {502: 3900.0}), [502])
        self.assertEqual(self.outbox(), [502])
        self.assertFalse(db.is_item_in_db_by_id(503))
        saved, = vinted_keywords.rows(1)
        self.assertEqual((saved["max_item_id"], saved["last_check"]), (503, 3902))
        self.assertEqual(self.page(variant, [504, 503, 502, 501], {}, now=3904, started=3903), [504])
        self.assertEqual(self.outbox(), [502, 504])

    def test_age_and_request_start_inclusive_but_invalid_stamps_are_quiet(self):
        variant = self.prime()
        stamps = {
            501: 3872.0, 502: 3901, 503: 3871.999, 504: 3901.001,
            505: "3900", 506: None, 507: float("nan"), 508: 3910,
        }
        self.assertCountEqual(self.page(variant, sorted(stamps, reverse=True), stamps), [501, 502])
        self.assertEqual(self.outbox(), [501, 502])

    def test_resume_discards_pre_pause_rise_even_if_exact_request_started_after(self):
        variant = self.prime()
        with patch.object(alert_controls.time, "time", side_effect=lambda: 3900.0):
            alert_controls.set_paused("search", True)
            alert_controls.set_paused("search", False)
        self.assertEqual(self.page(variant, [502, 501], {501: 3899.99, 502: 3900.0}), [502])
        self.assertEqual(self.outbox(), [502])

    def test_variant_frontier_applies_independently_of_global_checkpoint(self):
        variant = self.prime()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("DELETE FROM listing_checkpoints")
        self.assertEqual(self.page(variant, [501, 500, 499], dict.fromkeys([499, 500, 501], 3900)), [501])
        self.assertEqual(self.outbox(), [501])

    def test_old_global_checkpoint_still_blocks_resurfaced_ids(self):
        variant = self.prime()
        search_settings.remember_listing_frontier(2, [600], 2000)
        self.assertEqual(self.page(variant, [601, 600, 599], dict.fromkeys([599, 600, 601], 3900)), [601])
        self.assertEqual(self.outbox(), [601])

    def test_first_ever_page_stays_quiet(self):
        variant, = self.save("fur")
        self.assertEqual(self.page(variant, [501], {501: 3900}), [])
        self.assertEqual(self.outbox(), [])
        self.assertTrue(vinted_keywords.rows(1)[0]["primed"])

    def test_paused_search_is_quiet(self):
        variant = self.prime()
        dashboard_store.change_state(1, "pause", str(search_settings.get_search(1)["revision"]))
        self.assertEqual(self.page(variant, [501], {501: 3900}), [])
        self.assertEqual(self.outbox(), [])

    def test_global_pause_rejects_even_a_later_rise(self):
        variant = self.prime()
        with patch.object(alert_controls.time, "time", return_value=3899.0):
            alert_controls.set_paused("search", True)
        self.assertEqual(self.page(variant, [501], {501: 3900}), [])
        self.assertEqual(self.outbox(), [])

    def test_non_keyword_search_retains_quiet_restart(self):
        search = search_settings.get_search(1)
        search_settings.remember_listing_frontier(1, [500], 1000)
        base = {"url": search["query"], "id": None}
        self.assertEqual(self.page(base, [501], {501: 3900}), [])
        self.assertEqual(self.outbox(), [])

    def test_replaced_keyword_is_quiet(self):
        variant = self.prime()
        self.save("sherpa")
        self.assertEqual(self.page(variant, [501], {501: 3900}), [])
        self.assertEqual(self.outbox(), [])

    def test_local_exclusions_still_apply(self):
        variant = self.prime(exclusions="cardigan")
        self.assertEqual(self.page(variant, [501], {501: 3900}), [])
        self.assertEqual(self.outbox(), [])
        self.assertFalse(db.is_item_in_db_by_id(501))

    def test_missing_batch_start_stays_quiet(self):
        self.assertEqual(self.page(self.prime(), [501], {501: 3900}, started=None), [])
        self.assertEqual(self.outbox(), [])

    def test_future_batch_start_stays_quiet(self):
        self.assertEqual(self.page(self.prime(), [501], {501: 3900}, started=3903), [])
        self.assertEqual(self.outbox(), [])

    def test_disabled_sprint_stays_quiet(self):
        with patch.dict(os.environ, MSJ_SEARCH_SPRINT="0"):
            self.assertEqual(self.page(self.prime(), [501], {501: 3900}), [])
        self.assertEqual(self.outbox(), [])
