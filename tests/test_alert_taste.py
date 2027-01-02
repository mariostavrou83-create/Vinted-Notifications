import json
import os
import time
import unittest
from contextlib import closing
from unittest.mock import patch

from test_search_controls import DatabaseFixture
from werkzeug.security import generate_password_hash

import alert_taste
import dashboard_store
import db
import search_settings
from web_ui_plugin.web_ui import create_app

# Made-up figures. Real ones stay in a private setting.
GUIDE = {"*|jacket|*": 2300, "*|jacket|leather": 3000, "*|top|*": 1200, "hollister|jumper|*": 1300,
         "hollister|jacket|fur": 3200}


class TasteTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"MSJ_ALERT_TASTE": "1", "MSJ_TASTE_GUIDE": json.dumps(GUIDE)})
        env.start()
        self.addCleanup(env.stop)

    def judge(self, title, price="8.00", size="M / UK 10", brand="", **extra):
        return alert_taste.judge(title, brand, size, price, **extra)

    def add(self, item_id, title, price="8.00", size="M / UK 10", query=1):
        details = {"brand": "", "size_title": size}
        if query is None:
            details["home_discovery"] = {"reason": "recommendation", "observed_at": time.time()}
        return db.add_item_to_db(item_id, title, query, price, int(time.time()), "", "GBP", {
            "search_name": "Test", "content": "x", "url": f"https://www.vinted.co.uk/items/{item_id}",
            "vinted_details": details}, alert_observed_at=time.time())

    def status(self, item_id):
        with closing(search_settings.connection()) as conn:
            return conn.execute("SELECT status FROM alert_outbox WHERE item_id=?", (str(item_id),)).fetchone()[0]

    def test_needs_ten_pounds_profit(self):
        self.assertTrue(self.judge("Brown leather jacket")["good"])
        self.assertFalse(self.judge("Brown leather jacket", "18.00")["good"])
        self.assertFalse(self.judge("Hollister jumper", "4.00")["good"])

    def test_xl_is_never_shown(self):
        for title, size in (("Leather jacket", "XL / UK 16"), ("Leather jacket size XL", ""), ("Leather jacket", "XXL")):
            self.assertFalse(self.judge(title, "1.00", size)["good"], (title, size))

    def test_junk_titles_but_not_size_ranges(self):
        self.assertFalse(self.judge("Reserved leather jacket", "1.00")["good"])
        self.assertFalse(self.judge("Girls leather jacket", "1.00")["good"])
        self.assertTrue(self.judge("Leather jacket size 12 14")["good"])

    def test_search_supplies_a_missing_garment(self):
        self.assertTrue(self.judge("Hollister fur zip up", search="Hollister — jackets and coats")["good"])

    def test_gate_holds_only_weak_alerts(self):
        self.assertTrue(self.add(1, "Brown leather jacket"))
        self.assertTrue(self.add(2, "Hollister jumper"))
        self.assertEqual((self.status(1), self.status(2)), ("pending", "held"))

    def test_off_switch_missing_prices_and_faults_send_everything(self):
        with patch.dict(os.environ, {"MSJ_ALERT_TASTE": "0"}):
            self.add(3, "Hollister jumper")
        with patch.dict(os.environ, {"MSJ_TASTE_GUIDE": "broken"}):
            self.add(4, "Hollister jumper")
        with patch("alert_taste._judge_row", side_effect=ValueError), self.assertLogs("alert_taste"):
            self.add(5, "Hollister jumper")
        self.assertEqual({self.status(i) for i in (3, 4, 5)}, {"pending"})

    def test_answers_change_future_picks_both_ways(self):
        with closing(search_settings.connection()) as conn, conn:
            for i in range(6):
                conn.execute("INSERT INTO alert_outbox(item_id,search_name,content,title,price,currency,url,found_at,platform)"
                             " VALUES (?,'T','x',?,'8.00','GBP','u',?,'vinted')",
                             (str(100 + i), "Floral top" if i < 3 else "Padded ski jacket", time.time()))
                self.assertTrue(alert_taste.answer(conn, 100 + i, i < 3))
            learned = alert_taste.weights(conn)
            good, bad = alert_taste.lessons(conn)
        self.assertFalse(self.judge("Floral top", "1.00")["good"])
        self.assertTrue(self.judge("Floral top", "1.00", learned=learned)["good"])
        self.assertTrue(self.judge("Padded ski jacket")["good"])
        self.assertFalse(self.judge("Padded ski jacket", learned=learned)["good"])
        self.assertIn("floral", good)
        self.assertIn("padded", bad)
        self.assertFalse(self.judge("Floral top", "1.00", "XL", learned=learned)["good"])

    def test_page_is_private_and_saves_answers(self):
        self.add(11, "Brown leather jacket")
        self.add(12, "Hollister jumper")
        client = create_app({"TESTING": True, "SESSION_COOKIE_SECURE": False}).test_client()
        self.assertEqual(client.get("/good-or-bad").status_code, 302)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE dashboard_auth SET password_hash=?", (generate_password_hash("offline test only"),))
        with client.session_transaction() as session:
            session.update(owner=True, csrf="offline")
        buy, skip = client.get("/good-or-bad").text, client.get("/good-or-bad?view=skip").text
        self.assertIn("Brown leather jacket", buy)
        self.assertNotIn("Hollister jumper", buy)
        self.assertIn("Hollister jumper", skip)
        self.assertEqual(client.post("/good-or-bad", data={"item-11": "no"}).status_code, 400)
        saved = client.post("/good-or-bad", data={"csrf": "offline", "item-11": "no", "item-999": "yes"},
                            follow_redirects=True).text
        self.assertIn("Saved 1 answer.", saved)
        self.assertNotIn("Brown leather jacket", saved)

    def test_recent_finds_choices_also_teach(self):
        self.add(21, "Brown leather jacket")
        dashboard_store.set_find_status("21", "bought")
        with closing(search_settings.connection()) as conn:
            self.assertEqual(conn.execute("SELECT answer FROM alert_taste_feedback").fetchall()[0][0], 1)


if __name__ == "__main__":
    unittest.main()
