"""Offline publication timing from a listing already read for enrichment."""

import time
import unittest
from contextlib import nullcontext
from email.utils import formatdate
from unittest.mock import MagicMock, patch

import vinted_buyer as buyer
import vinted_gallery as gallery
from saved_search_timing import PublicationTiming
from test_vinted_home_feed import listing


NOW = 1795443600
HEADERS = {"Date": formatdate(NOW, usegmt=True)}
ROW = {
    "kind": "photo", "status": "sent", "platform": "vinted", "item_id": "123",
    "sent_at": NOW - 5, "found_at": NOW - 8, "content": "private alert",
    "url": "https://www.vinted.co.uk/items/123-top",
}


def observe(page, headers=HEADERS, started=NOW, received=NOW + 2):
    timing = PublicationTiming.for_alert(ROW, {})
    timing.observe(page, headers, started, received)
    return timing


class PublicationTests(unittest.TestCase):
    def test_only_accepted_saved_search_photo_jobs_are_eligible(self):
        for changes in (
            {"kind": "listing"}, {"status": "pending"}, {"platform": "ebay"},
            {"sent_at": None}, {"sent_at": True}, {"sent_at": float("nan")},
            {"sent_at": 0}, {"content": "🏠 Home"}, {"item_id": "not-an-item"},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(PublicationTiming.for_alert(dict(ROW, **changes), {}))
        for details in ({"home_discovery": {}}, {"platform": "ebay"}):
            self.assertIsNone(PublicationTiming.for_alert(ROW, details))

    def test_native_epoch_is_at_acceptance_even_if_enrichment_was_delayed(self):
        page = listing("just now", created_at_ts=(NOW - 20) * 1000)
        for received in (NOW + 1, NOW + 5):
            self.assertEqual(
                observe(page, received=received).interval,
                ("target_upload_timestamp", 14, 15),
            )

    def test_rounded_age_includes_request_window_and_cache_age(self):
        page = listing("1 min ago")
        self.assertEqual(observe(page).interval, ("target_upload_date", 53, 115))
        self.assertEqual(
            observe(page, dict(HEADERS, Age="12")).interval,
            ("target_upload_date", 53, 128),
        )
        self.assertEqual(
            observe(page, {"Date": formatdate(NOW - 30, usegmt=True)}).interval,
            ("target_upload_date", 53, 145),
        )
        self.assertEqual(observe(listing("just now")).interval, ("target_upload_date", 0, 55))

    def test_no_exact_timing_from_photos_neighbors_or_conflicting_epochs(self):
        for page in (
            listing("just now", photo={"high_resolution": {"timestamp": NOW - 20}}),
            listing("just now", id="999", created_at_ts=NOW - 20),
            listing("just now", created_at_ts=NOW - 20, created_at=NOW - 30),
            listing("just now", created_at_ts=NOW - 120),
        ):
            self.assertEqual(observe(page).interval, ("target_upload_date", 0, 55))

    def test_rejects_missing_or_inconsistent_timing_and_identity(self):
        page = listing("just now", created_at_ts=NOW - 20)
        for headers in ({}, {"Date": "invalid"}, dict(HEADERS, Age="-1"),
                        {"Date": formatdate(NOW + 60, usegmt=True)}):
            self.assertEqual(observe(page, headers).reason, "response_time_unverified")
        self.assertIsNone(observe(page, started=NOW - 10).interval)
        self.assertIsNone(observe(page, received=NOW - 1).interval)
        for bad in (listing(identity="999"), listing(summary="just now"),
                    page.replace("upload_date", "last_seen")):
            self.assertEqual(observe(bad).reason, "upload_age_unverified")
        late = observe(listing("just now", created_at_ts=NOW - 1))
        self.assertEqual(late.reason, "publication_after_acceptance")


class GalleryTimingTests(unittest.IsolatedAsyncioTestCase):
    def test_candidate_age_is_at_log_time_with_one_existing_detail_read(self):
        response = MagicMock(status_code=200, headers=HEADERS)
        response.iter_content.return_value = [listing("just now", created_at_ts=NOW - 20).encode()]
        connection = MagicMock()
        connection.execute.return_value.fetchone.return_value = None
        with (
            patch.object(gallery, "connection", return_value=connection),
            patch.object(gallery, "listing_client", return_value=nullcontext(None)),
            patch.object(gallery, "listing_response", return_value=nullcontext(response)) as read,
            patch.object(buyer, "redirect_reason", return_value=None),
            patch.object(buyer, "security_challenge", return_value=False),
            patch.object(gallery, "time", wraps=time) as clock,
            self.assertLogs(gallery.logger, level="INFO") as logs,
        ):
            clock.time.side_effect = [NOW, NOW + 2, NOW + 3]
            data = gallery.fetch_candidate_details({"item_id": "123", "url": ROW["url"]})
        read.assert_called_once()
        self.assertTrue(data["available"])
        self.assertTrue(data["description_complete"])
        self.assertNotIn("timing", data)
        self.assertEqual(len([s for s in logs.output if "timing:" in s]), 1)
        self.assertIn("Saved search candidate timing: item=123 source=target_upload_timestamp "
                      "min_seconds=22.000 max_seconds=23.000", logs.output[-1])
        self.assertNotIn("Fitted", logs.output[-1])

    def test_unobserved_or_mismatched_candidate_has_no_timing_or_extra_read(self):
        with (
            patch.object(gallery, "fetch_listing", return_value={"state": "ready"}) as read,
            self.assertNoLogs(gallery.logger, level="INFO"),
        ):
            self.assertEqual(gallery.fetch_candidate_details(dict(ROW, item_id="999")), {})
            self.assertTrue(gallery.fetch_candidate_details(ROW)["available"])
        read.assert_called_once()

    def test_no_confusion_between_candidate_age_and_telegram_receipt(self):
        timing = PublicationTiming("123")
        timing.observe(listing("1 min ago"), HEADERS, NOW, NOW + 2)
        with self.assertLogs(gallery.logger, level="INFO") as logs:
            timing.log(gallery.logger)
            timing.log_candidate(gallery.logger, NOW + 1)
            timing.log_candidate(gallery.logger, NOW + 3)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("candidate timing: item=123 source=target_upload_date "
                      "min_seconds=61.000 max_seconds=123.000", logs.output[0])

    async def test_one_read_for_gallery_and_timing_with_no_payload_changes(self):
        page = listing("just now", created_at_ts=NOW - 20)
        response = MagicMock(status_code=200, headers=HEADERS)
        response.iter_content.return_value = [page.encode()]
        connection = MagicMock()
        connection.execute.return_value.fetchone.return_value = None
        details = {}
        with (
            patch.object(gallery, "connection", return_value=connection),
            patch.object(gallery, "listing_client", return_value=nullcontext(None)),
            patch.object(gallery, "listing_response", return_value=nullcontext(response)) as read,
            patch.object(buyer, "redirect_reason", return_value=None),
            patch.object(buyer, "security_challenge", return_value=False),
            patch.object(gallery, "time", wraps=time) as clock,
            self.assertLogs(gallery.logger, level="INFO") as logs,
        ):
            clock.time.side_effect = [NOW, NOW + 2, NOW + 2]
            await gallery.resolve(ROW, details, include_description=True)
            await gallery.resolve(ROW, details, include_description=True)
        read.assert_called_once()
        self.assertEqual(details["description"], "Fitted cotton top in very good condition.")
        self.assertNotIn("timing", details)
        lines = [s for s in logs.output if "publication timing" in s]
        self.assertEqual(len(lines), 1)
        self.assertIn("item=123 source=target_upload_timestamp min_seconds=14.000 max_seconds=15.000", lines[0])
        self.assertNotIn("private", lines[0])

    async def test_observer_failure_is_private_and_does_not_change_listing(self):
        page = listing("just now", created_at_ts=NOW - 20)
        response = MagicMock(status_code=200, headers=HEADERS)
        response.iter_content.return_value = [page.encode()]
        connection = MagicMock()
        connection.execute.return_value.fetchone.return_value = None
        timing = PublicationTiming.for_alert(ROW, {})
        with (
            patch.object(gallery, "connection", return_value=connection),
            patch.object(gallery, "listing_response", return_value=nullcontext(response)),
            patch.object(buyer, "redirect_reason", return_value=None),
            patch.object(buyer, "security_challenge", return_value=False),
            patch.object(gallery, "time", wraps=time) as clock,
            patch("vinted_home_feed.listing_age", side_effect=ValueError("private details")),
            self.assertLogs(gallery.logger, level="INFO") as logs,
        ):
            clock.time.side_effect = [NOW, NOW + 2]
            data = gallery.fetch_listing(ROW["url"], client=MagicMock(), timing=timing)
            timing.log(gallery.logger)
        self.assertEqual(data, dict(gallery.parse_listing(page, ROW["url"]), state="ready"))
        self.assertIn("source=unavailable reason=parser_error", logs.output[-1])
        self.assertNotIn("private", logs.output[-1])
