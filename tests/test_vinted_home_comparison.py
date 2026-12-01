from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from email.utils import formatdate
from pathlib import Path

from requests import Response
from requests.exceptions import HTTPError

from test_search_controls import DatabaseFixture
import vinted_home_comparison as trial


def card(item, amount):
    return {"id": item, "price": {"amount": amount, "currency_code": "GBP"}}


class HomeComparisonTests(DatabaseFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.now = 1800000000

    def observe(self, source, items, elapsed):
        trial.observe(source, items, seen_at=self.now + elapsed)

    def test_explicit_start_stop_and_persistent_request_spacing(self):
        self.assertEqual(trial.report(now=self.now)["state"], "idle")
        self.assertFalse(trial.needs_worker(now=self.now))
        self.observe("seller", [card(5, 3)], 1)
        initial = trial.start(now=self.now)
        self.assertEqual(initial["ends_at"] - initial["started_at"], trial.DURATION)
        self.assertEqual(trial.start(now=self.now + 1), initial)
        self.assertTrue(trial.needs_worker(now=self.now))
        self.assertEqual(trial._reserve(self.now), ("buyer", self.now))
        self.assertIsNone(trial._reserve(self.now + 59))
        self.assertEqual(trial._reserve(self.now + 60), ("jane_norman", self.now))
        trial._cooldown(self.now, self.now + 61, 900, 1200)
        self.assertIsNone(trial._reserve(self.now + 1260))
        self.assertEqual(trial._reserve(self.now + 1261)[0], "firetrap")
        self.assertEqual(trial.stop(now=self.now + 1262)["state"], "stopped")
        self.observe("seller", [card(5, 3)], 1300)
        self.assertEqual(trial.report(now=self.now + 1300)["sources"], {})
        self.assertEqual(trial.start(now=self.now + 1301)["state"], "running")
        self.assertIsNone(trial._reserve(self.now + 1320))

    def test_baseline_exact_overlap_and_only_real_telegram_alerts(self):
        trial.start(now=self.now)
        self.observe("seller", [card(101, 6), card(102, 8), card(103, 9)], 5)
        self.observe("buyer", [card(102, 8), card(105, 5)], 8)
        self.observe("jane_norman", [card(101, 6), card(106, 10)], 10)
        self.observe("jane_norman", [card(101, 6), card(102, 8), card(103, 9), card(105, 5)], 90)
        self.observe("jane_norman", [card(102, 8), card(103, 9)], 180)
        with trial._database() as conn:
            for item, content, status, found in (
                ("102", "🏠 Home", "sent", self.now + 19),
                ("103", "Saved search", "pending", self.now + 7),
                ("105", "Saved search", "sent", self.now + 11),
                ("101", "🏠 Old alert", "sent", self.now - 20),
            ):
                conn.execute(
                    """INSERT INTO alert_outbox
                    (platform,item_id,search_name,content,url,title,price,currency,found_at,status,sent_at)
                    VALUES('vinted', ?, '', ?, '', '', '9.00', 'GBP', ?, ?, ?)""",
                    (item, content, found, status, found + 1 if status == "sent" else None),
                )
        report = trial.report(now=self.now + 181)
        self.assertEqual(report["sources"]["jane_norman"]["pages"], 3)
        self.assertEqual(report["cohorts"]["jane_norman"], {
            "label": "Jane Norman under £10", "catalogue": 4, "newer": 3,
            "seller": 2, "buyer": 2, "home_alert": 1, "search_alert": 1, "median_price": 8,
        })
        self.assertEqual(report["cohorts"]["firetrap"]["catalogue"], 0)
        self.assertNotIn("firetrap", report["sources"])
        completed = self.now + trial.DURATION
        with patch.object(trial.LOGGER, "info") as logger:
            trial._finish(completed)
            trial._finish(completed + 1)
            logger.assert_called_once()
        self.assertFalse(trial.needs_worker(now=completed + 1))

    def test_buyer_permission_is_explicit_and_does_not_enable_live_source(self):
        from vinted_home_controls import source_selected

        trial.start(now=self.now)
        with patch.object(trial.time, "time", return_value=self.now + 5):
            self.assertFalse(source_selected("buyer"))
            self.assertTrue(trial.permits_buyer_read(self.now))
            self.assertFalse(trial.permits_buyer_read(self.now + 1))
            trial.stop()
            self.assertFalse(trial.permits_buyer_read(self.now))
            self.assertFalse(source_selected("buyer"))


    def test_new_buyer_cards_exclude_baseline_and_sanitise_public_only(self):
        trial.start(now=self.now)
        baseline = dict(card(404, 5), title="Baseline", url="/items/404-baseline")
        candidate = dict(
            card(405, 8), title=" Vintage   corset ", url="/items/405-corset?private=value",
            brand_title=" Jane Norman ", size_title=" S ", total_item_price=card(405, 9)["price"],
            photo={"url": "https://foreign.example/item"}, home_created_at=self.now + 5,
            internal={"session": "never persisted"},
        )
        self.observe("buyer", [baseline], 1)
        self.observe("buyer", [baseline, candidate], 10)
        self.observe("seller", [candidate], 12)
        self.assertEqual(trial.buyer_cards(), [{
            "item_id": "405", "title": "Vintage corset",
            "url": "https://www.vinted.co.uk/items/405-corset", "photo_url": None,
            "price": "8.00", "currency": "GBP", "total_price": "9.00",
            "brand": "Jane Norman", "size": "S", "condition": "",
            "first_at": self.now + 10, "created_at": self.now + 5, "available": None,
            "also_seen_on_msj": True, "already_alerted": False,
        }])
        self.observe("buyer", [dict(candidate, home_available=False)], 40)
        self.assertEqual(trial.buyer_cards(), [])

    def test_live_capture_reads_idle_state_at_most_every_five_seconds(self):
        clock = Mock(return_value=1)
        capture = trial.LiveHomeCapture(clock)
        with patch.object(trial, "_configuration", wraps=trial._configuration) as read:
            capture.capture("seller", [card(1, 5)], self.now)
            clock.return_value = 5
            capture.capture("seller", [card(1, 5)], self.now + 4)
            self.assertEqual(read.call_count, 1)
            clock.return_value = 6
            capture.capture("seller", [card(1, 5)], self.now + 5)
            self.assertEqual(read.call_count, 2)

    def test_live_capture_writes_changes_and_heartbeat_with_correct_coverage(self):
        trial.start(now=self.now)
        trial.observe("seller", [], seen_at=self.now + 1, error="unavailable")
        clock = Mock(return_value=2)
        capture = trial.LiveHomeCapture(clock)
        for elapsed, ids in (
            (2, (5, 10)), (3, (10, 5)), (4, (10, 20)), (18, (20, 10)), (19, (10, 20)),
        ):
            clock.return_value = elapsed
            capture.capture("seller", [card(item_id, 5) for item_id in ids], self.now + elapsed)
        seller = trial.report(now=self.now + 20)["sources"]["seller"]
        self.assertEqual((seller["pages"], seller["cards"]), (3, 6))
        self.assertEqual((seller["first_ok"], seller["last_ok"]), (self.now + 2, self.now + 19))

    def test_buyer_only_requires_seller_coverage_and_filters_before_the_limit(self):
        trial.start(now=self.now)
        first, second, third = [
            dict(card(item, 10), title="Example", url=f"/items/{item}-example")
            for item in (405, 406, 407)
        ]
        self.observe("buyer", [], 1)
        self.observe("buyer", [first], 2)
        self.observe("seller", [], 3)
        self.observe("buyer", [second], 4)
        self.observe("buyer", [third], 5)
        self.assertEqual(trial.buyer_cards(buyer_only=True), [])
        self.observe("seller", [third], 6)
        self.assertEqual([row["item_id"] for row in trial.buyer_cards(buyer_only=True, limit=1)], ["406"])


class PassiveBuyerReadTests(DatabaseFixture, TestCase):
    def setUp(self):
        super().setUp()
        import vinted_buyer as buyer
        from vinted_accounts import MARKER

        with trial._database() as conn:
            conn.execute("INSERT OR REPLACE INTO parameters VALUES (?, '1')", (MARKER,))
            conn.execute(
                "UPDATE vinted_buyer SET user_id='1',session=?,verified_at=123,enabled=1 WHERE id=1",
                (buyer.encrypt({"cookies": {"access_token_web": "synthetic"}}),),
            )
            conn.execute("UPDATE vinted_seller SET user_id='2' WHERE id=1")
        self.started_at = trial.start()["started_at"]

    def state(self):
        with trial._database() as conn:
            return tuple(
                tuple(tuple(row) for row in conn.execute(f"SELECT * FROM {table}"))
                for table in ("vinted_buyer", "vinted_buyer_access", "vinted_buyer_event")
            )

    def test_passive_success_and_refusal_never_write_live_connection_state(self):
        import vinted_buyer as buyer
        from vinted_home_transport import read_comparison_buyer_home

        before = self.state()
        for status in (200, 401):
            response = Response()
            response.status_code = status
            response.headers["Date"] = formatdate(usegmt=True)
            response._content = b"<html>Home</html>"
            response._content_consumed = True
            with (
                patch.object(buyer.BrowserSession, "get", return_value=response) as get,
                patch.object(buyer, "connected_client") as connected,
                patch.object(buyer.Client, "identity") as identity,
                patch.object(buyer.Client, "persist_session") as persist,
                patch.object(buyer.Client, "update_tokens") as update,
            ):
                if status == 401:
                    with self.assertRaises(buyer.BuyerError):
                        read_comparison_buyer_home(self.started_at)
                else:
                    self.assertIn("Home", read_comparison_buyer_home(self.started_at)[0])
                get.assert_called_once()
                self.assertEqual(get.call_args.args, ("https://www.vinted.co.uk/",))
                self.assertFalse(get.call_args.kwargs["allow_redirects"])
                for callback in (connected, identity, persist, update):
                    callback.assert_not_called()
            self.assertEqual(self.state(), before)

    def test_passive_read_cannot_create_a_missing_session_key(self):
        import db
        import vinted_buyer as buyer
        from vinted_home_transport import read_comparison_buyer_home

        key = Path(db.DB_PATH).parent / "vinted-buyer.key"
        key.unlink()
        with patch.object(buyer.BrowserSession, "get") as get:
            with self.assertRaises(buyer.BuyerError):
                read_comparison_buyer_home(self.started_at)
        get.assert_not_called()
        self.assertFalse(key.exists())


class HomeComparisonCatalogueTests(DatabaseFixture, TestCase):
    def test_cohorts_map_to_the_exact_uk_brand_and_size_filters(self):
        for source, brand, category in (
            ("jane_norman", "5415", "1904"), ("firetrap", "6801", "1908"),
            ("denim_co", "6719", "1908"),
        ):
            parsed = parse_qs(urlsplit(trial.catalogue_url(source)).query)
            self.assertEqual(parsed["brand_ids[]"], [brand])
            self.assertEqual(parsed["catalog[]"], [category])
            self.assertEqual(parsed["size_ids[]"], ["2", "3", "4"])
            self.assertEqual(parsed.get("price_to"), ["9.99"] if source == "jane_norman" else None)

    def test_catalogue_denial_or_rate_limit_does_not_renew_or_retry(self):
        from pyVintedVN.requester import Requester
        requester = Requester.__new__(Requester)
        requester.request_deadline = None
        requester.VINTED_AUTH_URL = "https://www.vinted.co.uk/"
        requester.session = Mock(cookies={"access_token_web": "synthetic"})
        response = Response()
        response.status_code = 403
        requester.session.get.return_value.__enter__ = Mock(return_value=response)
        requester.session.get.return_value.__exit__ = Mock(return_value=False)
        response = requester._get_once("https://api.vinted.co.uk/catalogue", {})
        requester.session.get.assert_called_once()
        requester.session.head.assert_not_called()
        self.assertFalse(requester.session.get.call_args.kwargs["allow_redirects"])
        self.assertEqual(trial._failure(HTTPError(response=response)), ("access_refused", trial.DURATION, 0))
        response.status_code = 429
        response.headers["Retry-After"] = "1800"
        self.assertEqual(trial._failure(HTTPError(response=response)), ("rate_limited", 900, 1800))
        response.status_code = 503
        self.assertEqual(trial._failure(HTTPError(response=response)), ("unavailable", 180, 1800))

    def test_recent_keyword_variant_cooldown_skips_catalogue_request(self):
        now = 1800000000
        client = Mock()
        with trial._database() as conn:
            conn.execute("""INSERT INTO vinted_keyword_variants
                (query_id,position,keyword,url,last_attempt,error)
                VALUES(1,1,'keywords','example',?,'HTTP 429')""", (now - 10,))
        self.assertEqual(trial._catalogue_sample(client, "jane_norman", now), ([], "live_catalogue_cooldown"))
        client.search.assert_not_called()

    def test_dynamic_proxy_configuration_never_probes_routes_for_catalogue_trial(self):
        import db
        from pyVintedVN.requester import CatalogueRouteUnavailable, Requester

        requester = Requester(single_attempt=True)
        with trial._database() as connection:
            connection.execute(
                """INSERT INTO parameters(key,value) VALUES ('proxy_list_link','https://proxy.example')
                ON CONFLICT(key) DO UPDATE SET value=excluded.value"""
            )
        with patch.object(requester.session, "get") as request, patch.object(requester.session, "head") as bootstrap, patch(
            "proxies.configure_proxy",
        ) as proxy_discovery:
            with self.assertRaises(CatalogueRouteUnavailable):
                requester.get("https://api.vinted.co.uk/catalogue")
        self.assertEqual(db.get_parameter("proxy_list_link"), "https://proxy.example")
        request.assert_not_called()
        bootstrap.assert_not_called()
        proxy_discovery.assert_not_called()
