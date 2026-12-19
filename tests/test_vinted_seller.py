"""Read-only seller wardrobe review: offline, with a fake Vinted client."""

import unittest
from contextlib import closing
from unittest.mock import Mock, patch

from test_search_controls import DatabaseFixture
from werkzeug.security import generate_password_hash

import search_settings
import vinted_buyer
import vinted_seller
from web_ui_plugin.web_ui import create_app


def raw(item_id, favourites=0, price="12.0", **extra):
    return {
        "id": item_id,
        "title": f"Vintage skirt {item_id}",
        "price": {"amount": price, "currency_code": "GBP"},
        "favourite_count": favourites,
        "view_count": 30,
        **extra,
    }


class FakeClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []
        self._verified_session = ("555", "sealed", {})
        self.session = Mock()

    def request(self, method, path, body=None, **kwargs):
        self.calls.append((method, path, body))
        page = int(path.split("page=")[1].split("&")[0])
        return {
            "items": self.pages[page - 1],
            "pagination": {"current_page": page, "total_pages": len(self.pages)},
        }


class ParsingTests(unittest.TestCase):
    def test_price_shapes(self):
        self.assertEqual(vinted_seller.price_pennies("12.5"), 1250)
        self.assertEqual(vinted_seller.price_pennies({"amount": "8.0"}), 800)
        self.assertEqual(vinted_seller.price_pennies(7), 700)
        self.assertIsNone(
            vinted_seller.price_pennies({"amount": "8.0", "currency_code": "EUR"})
        )
        self.assertIsNone(vinted_seller.price_pennies("free"))
        self.assertIsNone(vinted_seller.price_pennies(True))

    def test_states_and_sku_hashtag(self):
        item = vinted_seller.parse_item(
            raw(5, description="Lovely skirt #vintage #i20 #y2k")
        )
        self.assertEqual((item["state"], item["sku"]), ("live", "i20"))
        older = vinted_seller.parse_item(raw(6, description="Old copy #womens #B12"))
        self.assertEqual(older["sku"], "b12")
        self.assertEqual(
            vinted_seller.parse_item(raw(7, is_draft=True))["state"], "draft"
        )
        self.assertEqual(
            vinted_seller.parse_item(raw(8, is_closed=True))["state"], "sold"
        )
        self.assertEqual(
            vinted_seller.parse_item(raw(9, is_reserved=True))["state"], "reserved"
        )
        self.assertIsNone(vinted_seller.parse_item({"id": "x"}))

    def test_thursday_rules(self):
        def action(favourites, price=1200):
            return vinted_seller.thursday_action(
                {"favourites": favourites, "price": price}
            )

        self.assertEqual(action(10)["action"], "bump")
        self.assertEqual(action(9)["action"], "drop")
        self.assertEqual(action(5)["new_price"], 1100)
        self.assertEqual(action(4)["action"], "relist")
        self.assertEqual(action(6, price=150)["action"], "check")

    def test_review_takes_oldest_live_items_by_id(self):
        items = [
            vinted_seller.parse_item(raw(i, favourites=i % 12)) for i in range(100, 160)
        ]
        items.append(vinted_seller.parse_item(raw(1, is_closed=True)))
        review = vinted_seller.build_review(items, now=1)
        self.assertEqual(len(review["oldest"]), 40)
        self.assertEqual(review["oldest"][0]["id"], 100)
        self.assertEqual(review["counts"], {"live": 60, "sold": 1})


class WardrobeTests(DatabaseFixture, unittest.TestCase):
    def test_reads_pages_with_pauses_and_only_get_requests(self):
        client = FakeClient([[raw(3)], [raw(2)], [raw(1)]])
        sleep = Mock()
        items, truncated = vinted_seller.wardrobe_items(client, "555", sleep=sleep)
        self.assertEqual([i["id"] for i in items], [3, 2, 1])
        self.assertFalse(truncated)
        self.assertEqual(sleep.call_count, 2)
        for seconds in (call.args[0] for call in sleep.call_args_list):
            self.assertGreaterEqual(seconds, vinted_seller.PAGE_PAUSE[0])
        self.assertTrue(all(method == "GET" for method, _, _ in client.calls))
        self.assertTrue(
            all(
                path.startswith("/api/v2/wardrobe/555/items?")
                for _, path, _ in client.calls
            )
        )

    def test_page_limit_marks_review_truncated(self):
        client = FakeClient([[raw(i)] for i in range(20, 0, -1)])
        items, truncated = vinted_seller.wardrobe_items(
            client, "555", max_pages=3, sleep=Mock()
        )
        self.assertEqual(len(items), 3)
        self.assertTrue(truncated)

    def test_unreadable_page_stops(self):
        client = FakeClient([])
        client.request = Mock(return_value={"items": "nope"})
        with self.assertRaises(vinted_seller.SellerError):
            vinted_seller.wardrobe_items(client, "555", sleep=Mock())

    def test_check_saves_review_closes_session_and_enforces_cooldown(self):
        client = FakeClient([[raw(2, favourites=12), raw(1, favourites=1)]])
        with patch("vinted_buyer.connected_client", return_value=client):
            message = vinted_seller.check_wardrobe(sleep=Mock())
            self.assertIn("Nothing on Vinted was changed", message)
            client.session.close.assert_called_once()
            review = vinted_seller.latest_review()
            self.assertEqual(
                [(i["id"], i["action"]) for i in review["oldest"]],
                [(1, "relist"), (2, "bump")],
            )
            with self.assertRaises(vinted_seller.SellerError):
                vinted_seller.check_wardrobe(sleep=Mock())
        self.assertEqual(len(client.calls), 1)

    def test_buyer_error_is_reported_without_saving(self):
        error = vinted_buyer.BuyerError("Vinted requires a security check.")
        with patch(
            "vinted_buyer.connected_client", side_effect=error
        ), self.assertRaises(vinted_buyer.BuyerError):
            vinted_seller.check_wardrobe(sleep=Mock())
        self.assertIsNone(vinted_seller.latest_review())


class SellingPageTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.app = create_app({"TESTING": True, "SESSION_COOKIE_SECURE": False})
        self.client = self.app.test_client()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE dashboard_auth SET password_hash=?",
                (generate_password_hash("offline test password"),),
            )
        with self.client.session_transaction() as session:
            session["owner"] = True
            session["csrf"] = "offline-csrf"

    def test_page_runs_review_and_shows_suggestions(self):
        page = self.client.get("/selling")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Read my wardrobe", page.data)
        client = FakeClient([[raw(1, favourites=6, description="x #a1 #msj")]])
        with patch("vinted_buyer.connected_client", return_value=client):
            response = self.client.post(
                "/selling",
                data={"csrf": "offline-csrf", "action": "wardrobe_review"},
                follow_redirects=True,
            )
        self.assertIn(b"Nothing on Vinted was changed", response.data)
        self.assertIn("Drop £1 to £11.00".encode(), response.data)
        self.assertIn(b"a1", response.data)

    def test_unknown_action_and_missing_csrf_are_refused(self):
        response = self.client.post(
            "/selling",
            data={"csrf": "offline-csrf", "action": "delete_everything"},
            follow_redirects=True,
        )
        self.assertIn(b"Unknown selling action", response.data)
        self.assertEqual(
            self.client.post(
                "/selling", data={"action": "wardrobe_review"}
            ).status_code,
            400,
        )

    def test_signed_out_visitor_is_redirected(self):
        with self.client.session_transaction() as session:
            session.clear()
        self.assertEqual(self.client.get("/selling").status_code, 302)


if __name__ == "__main__":
    unittest.main()
