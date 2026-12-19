"""Listing import and owner review: offline, real SQLite and Flask requests."""

import base64
import io
import os
import unittest
from contextlib import closing
from unittest.mock import patch

from PIL import Image
from test_search_controls import DatabaseFixture
from werkzeug.security import generate_password_hash

import listing_queue
import search_settings
from web_ui_plugin.web_ui import create_app

TOKEN = "t" * 40


def photo(colour="red", size=(1800, 2400)):
    stream = io.BytesIO()
    Image.new("RGB", size, colour).save(stream, "PNG")
    return base64.b64encode(stream.getvalue()).decode()


def payload(**extra):
    body = {
        "sku": "I20",
        "kind": "new",
        "title": "Vintage 90s floral midi skirt",
        "description": "Lovely skirt.\n#vintage #90s #i20 #skirt",
        "price_gbp": 14.5,
        "cost_gbp": "8.24",
        "vinted_category": "Women > Clothing > Skirts > Midi skirts",
        "brand": None,
        "uk_size": "10",
        "condition": "Very good",
        "colours": ["Green", "Pink"],
        "parcel_size": "Small",
        "notes_for_owner": "Check the waist measurement.",
        "photos": [
            {"name": "01_Front_AI.png", "data": photo("green")},
            {"name": "IMG_0001.HEIC.jpg", "data": photo("blue")},
            {"name": "IMG_0009 ruler.jpg", "data": photo("white")},
        ],
    }
    body.update(extra)
    return body


class QueueTests(DatabaseFixture, unittest.TestCase):
    def test_import_stores_listing_and_shrinks_photos_in_order(self):
        result = listing_queue.import_listing(payload(), now=10)
        self.assertEqual(result["status"], "review")
        [row] = listing_queue.listings()
        self.assertEqual(
            (row["sku"], row["price"], row["cost"], row["photo_count"]),
            ("i20", 1450, 824, 3),
        )
        self.assertEqual(row["colours"], ["Green", "Pink"])
        first = Image.open(io.BytesIO(listing_queue.photo(row["id"], 0)))
        self.assertEqual(first.format, "JPEG")
        self.assertLessEqual(max(first.size), listing_queue.MAX_EDGE)
        self.assertEqual(first.getpixel((10, 10))[1] > 100, True)  # green first

    def test_resending_same_sku_replaces_open_listing(self):
        first = listing_queue.import_listing(payload())
        listing_queue.set_status(first["id"], "approved")
        again = listing_queue.import_listing(
            payload(title="Better title", photos=[{"name": "a.png", "data": photo()}])
        )
        self.assertEqual((again["id"], again["replaced"]), (first["id"], True))
        [row] = listing_queue.listings()
        self.assertEqual(
            (row["title"], row["status"], row["photo_count"]),
            ("Better title", "review", 1),
        )

    def test_relist_needs_item_and_cannot_repeat_a_live_relist(self):
        with self.assertRaises(listing_queue.ImportRefused):
            listing_queue.import_listing(payload(kind="relist"))
        made = listing_queue.import_listing(
            payload(kind="relist", replaces_item_id="555")
        )
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE msj_listings SET status='live' WHERE id=?", (made["id"],)
            )
        with self.assertRaises(listing_queue.ImportRefused) as refused:
            listing_queue.import_listing(payload(kind="relist", replaces_item_id="555"))
        self.assertEqual(refused.exception.status, 409)

    def test_bad_input_is_refused(self):
        for bad in (
            {"sku": "../etc"},
            {"price_gbp": "free"},
            {"price_gbp": 0.5},
            {"condition": "Mint"},
            {"colours": ["a", "b", "c"]},
            {"photos": []},
            {"photos": [{"name": "x.png", "data": "not base64!"}]},
            {"photos": [{"name": "x.png", "data": base64.b64encode(b"text").decode()}]},
            {"title": ""},
        ):
            with self.subTest(bad=bad), self.assertRaises(listing_queue.ImportRefused):
                listing_queue.parse_listing(payload(**bad))

    def test_edits_and_status_only_on_open_listings(self):
        made = listing_queue.import_listing(payload())
        form = {
            "title": "Edited",
            "description": "New text",
            "price": "12",
            "condition": "Good",
            "parcel": "Medium",
            "colours": "Green",
        }
        listing_queue.save_edits(made["id"], form)
        listing_queue.set_status(made["id"], "approved")
        [row] = listing_queue.listings("approved")
        self.assertEqual(
            (row["title"], row["price"], row["parcel"]), ("Edited", 1200, "Medium")
        )
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE msj_listings SET status='live' WHERE id=?", (made["id"],)
            )
        with self.assertRaises(ValueError):
            listing_queue.save_edits(made["id"], form)
        with self.assertRaises(ValueError):
            listing_queue.set_status(made["id"], "review")


class ImportApiTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.app = create_app({"TESTING": True, "SESSION_COOKIE_SECURE": False})
        self.client = self.app.test_client()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE dashboard_auth SET password_hash=?",
                (generate_password_hash("offline test password"),),
            )

    def post(self, token=TOKEN, body=None):
        return self.client.post(
            "/api/listings",
            json=body if body is not None else payload(),
            headers={"Authorization": f"Bearer {token}"} if token else {},
        )

    def test_import_needs_configured_token(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(listing_queue.TOKEN_ENV, None)
            self.assertEqual(self.post().status_code, 503)
        with patch.dict(os.environ, {listing_queue.TOKEN_ENV: TOKEN}):
            self.assertEqual(self.post(token="wrong").status_code, 401)
            self.assertEqual(self.post(token=None).status_code, 401)
            response = self.post()
            self.assertEqual(response.status_code, 201)
            self.assertEqual(self.post(body=payload(price_gbp="x")).status_code, 400)
        self.assertEqual(len(listing_queue.listings()), 1)

    def test_owner_reviews_edits_and_approves(self):
        with patch.dict(os.environ, {listing_queue.TOKEN_ENV: TOKEN}):
            listing_id = self.post().get_json()["id"]
        self.assertEqual(self.client.get("/listings").status_code, 302)
        with self.client.session_transaction() as session:
            session["owner"] = True
            session["csrf"] = "offline-csrf"
        page = self.client.get("/listings")
        self.assertIn(b"Vintage 90s floral midi skirt", page.data)
        self.assertIn(b"Check the waist measurement.", page.data)
        image = self.client.get(f"/listings/{listing_id}/photo/0")
        self.assertEqual(image.mimetype, "image/jpeg")
        self.assertEqual(
            self.client.get(f"/listings/{listing_id}/photo/9").status_code, 404
        )
        response = self.client.post(
            "/listings",
            data={
                "csrf": "offline-csrf",
                "listing_id": listing_id,
                "action": "approved",
                "title": "Approved title",
                "description": "Text",
                "price": "15.00",
                "condition": "Very good",
                "parcel": "Small",
                "colours": "Green, Pink",
            },
            follow_redirects=True,
        )
        self.assertIn(b"goes live in the next 6:30pm", response.data)
        [row] = listing_queue.listings("approved")
        self.assertEqual((row["title"], row["price"]), ("Approved title", 1500))
        self.assertEqual(
            self.client.post(
                "/listings", data={"listing_id": listing_id, "action": "rejected"}
            ).status_code,
            400,
        )


if __name__ == "__main__":
    unittest.main()
