"""Ten-client split: exact searches kept, five clients retained on any problem."""

import json
import os
import sqlite3
import unittest
from collections import defaultdict
from contextlib import closing
from unittest.mock import Mock, patch

import db
import fixed_catalogue_requester as fixed
import polling
import search_route_expansion as expansion
from search_cohort_activation import BLOCKED_ENV, PreflightFailed
from search_proxy_routes import ENVIRONMENT_KEY, HOLD_KEY, parse_routes
from test_fixed_search_routes import FixedSchedulerFixture, configuration
from test_search_controls import DatabaseFixture

EXTRAS = "\n".join(f"203.0.113.{i}:8000:new-user:p@ss/{i}" for i in range(1, 6))


class ExpansionTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.raw = json.dumps(configuration(5, expanded=True))
        self.environ = {ENVIRONMENT_KEY: self.raw, expansion.EXTRA_ENV: EXTRAS}
        self.check = Mock()

    def put(self, **values):
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.executemany("INSERT OR REPLACE INTO parameters(key,value) VALUES(?,?)", values.items())

    def get(self, key):
        with closing(sqlite3.connect(db.DB_PATH)) as conn:
            row = conn.execute("SELECT value FROM parameters WHERE key=?", (key,)).fetchone()
        return row and row[0]

    def start(self):
        return expansion.startup(environ=self.environ, check=self.check)

    def test_split_keeps_every_search_and_half_of_each_current_client(self):
        self.put(query_refresh_delay="10", vinted_requests_per_second="10",
                 **{HOLD_KEY: json.dumps({f"route-{i}": i for i in range(1, 6)})})
        self.assertEqual(self.start(), {"state": "expanded", "routes": 10})
        before, after = parse_routes(self.raw), parse_routes(self.environ[ENVIRONMENT_KEY])
        self.assertEqual({q for r in after for q in r.searches}, {q for r in before for q in r.searches})
        for old, kept, new in zip(before, after, after[5:]):
            self.assertEqual((kept.name, kept.proxy, kept.searches + new.searches), (old.name, old.proxy, old.searches))
        self.assertIn("p%40ss%2F1@203.0.113.1:8000", after[5].proxy)
        holds = json.loads(self.get(HOLD_KEY))
        self.assertEqual((set(holds), holds["route-3"], holds["extra1"]), ({r.name for r in after}, 3, 0))
        self.assertEqual((self.get("query_refresh_delay"), self.get("vinted_requests_per_second")), ("5", "20"))
        self.assertNotIn("p@ss", self.get(expansion.COMMIT_KEY))
        self.assertNotIn("p%40ss", self.get(expansion.COMMIT_KEY))

    def test_restart_is_identical_without_new_checks_or_overriding_later_settings(self):
        self.start()
        first = self.environ[ENVIRONMENT_KEY]
        self.put(query_refresh_delay="30", vinted_requests_per_second="4")
        self.environ[ENVIRONMENT_KEY] = self.raw
        self.assertEqual(self.start()["state"], "expanded")
        self.assertEqual(self.environ[ENVIRONMENT_KEY], first)
        self.check.assert_called_once()
        self.assertEqual((self.get("query_refresh_delay"), self.get("vinted_requests_per_second")), ("30", "4"))
        self.environ.update({ENVIRONMENT_KEY: self.raw,
                             expansion.EXTRA_ENV: EXTRAS.replace("203.0.113.5", "203.0.113.9")})
        self.assertEqual(self.start()["state"], "expanded")
        self.assertEqual(self.check.call_count, 2)

    def test_fast_and_uncapped_settings_are_left_alone(self):
        self.put(query_refresh_delay="1", vinted_requests_per_second="0")
        self.start()
        self.assertEqual((self.get("query_refresh_delay"), self.get("vinted_requests_per_second")), ("1", "0"))

    def test_whole_provider_list_and_full_urls_are_accepted(self):
        current = "\n".join(f"proxy-{i}.invalid:8080:private-user:private-password" for i in range(1, 6))
        self.environ[expansion.EXTRA_ENV] = f"{current}\r\n{EXTRAS}\n".replace(
            "203.0.113.1:8000:new-user:p@ss/1", "http://new-user:pw@203.0.113.1:8000")
        self.assertEqual(self.start()["state"], "expanded")

    def test_any_problem_keeps_the_working_five_and_repairs_saved_waits(self):
        self.put(query_refresh_delay="10")
        cases = [("four", "\n".join(EXTRAS.split("\n")[:4]), None), ("junk", "secret-value", None),
                 ("six", EXTRAS + "\n203.0.113.7:1:u:p", None),
                 ("refused", EXTRAS, expansion.ExpansionDeferred("vinted_check_failed")),
                 ("unexpected", EXTRAS, RuntimeError("secret-value"))]
        for name, extras, error in cases:
            with self.subTest(name):
                self.put(**{HOLD_KEY: json.dumps({r: 7 for r in [f"route-{i}" for i in range(1, 6)] + ["extra1"]})})
                self.environ[expansion.EXTRA_ENV] = extras
                self.check.side_effect = error
                result = self.start()
                self.assertEqual((result["state"], result["routes"]), ("kept_five", 5))
                self.assertNotIn("secret", str(result))
                self.assertEqual(self.environ[ENVIRONMENT_KEY], self.raw)
                self.assertEqual(json.loads(self.get(HOLD_KEY)), {f"route-{i}": 7 for i in range(1, 6)})
                self.assertIsNone(self.get(expansion.COMMIT_KEY))
                self.assertEqual(self.get("query_refresh_delay"), "10")

    def test_waits_for_a_vinted_hold_and_ignores_other_setups(self):
        self.put(**{expansion.COOLDOWN_KEY: "4000000000"})
        self.assertEqual(self.start()["reason_code"], "vinted_wait_in_progress")
        self.check.assert_not_called()
        for environ in ({}, {ENVIRONMENT_KEY: self.raw}, {**self.environ, BLOCKED_ENV: "1"},
                        {**self.environ, ENVIRONMENT_KEY: json.dumps(configuration(2))}):
            self.assertEqual(expansion.startup(environ=dict(environ), check=self.check), {"state": "not_requested"})

    def test_new_client_check_needs_distinct_addresses_and_real_vinted_results(self):
        _, ten = expansion.split(parse_routes(self.raw), expansion.extra_proxies(EXTRAS, parse_routes(self.raw)))
        with patch.object(expansion, "preflight") as pre, patch.object(expansion, "_vinted_check") as vinted:
            vinted.return_value = True
            expansion.check_new(ten)
            self.assertEqual([c.args[0].name for c in vinted.call_args_list], [f"extra{i}" for i in range(1, 6)])
            for result in (False, OSError("private")):
                vinted.side_effect = lambda r, result=result: (_ for _ in ()).throw(result) if isinstance(
                    result, Exception) and r.name == "extra2" else result is not False
                with self.assertRaisesRegex(expansion.ExpansionDeferred, "^vinted_check_failed$"):
                    expansion.check_new(ten)
            vinted.reset_mock()
            pre.side_effect = PreflightFailed()
            with self.assertRaisesRegex(expansion.ExpansionDeferred, "^proxy_connection_check_failed$"):
                expansion.check_new(ten)
            vinted.assert_not_called()

    def test_a_refused_new_proxy_does_not_pause_the_working_clients(self):
        import httpx
        live, private = polling.RequestBudget(), polling.RequestBudget()

        def client(**kwargs):
            kwargs.pop("proxy")
            return httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(403)), **kwargs)

        requester = fixed.FixedGuestRequester("http://mock.invalid:8080", client_factory=client, private_budget=private)
        self.addCleanup(requester.close)
        with patch.object(fixed, "budget", live), self.assertRaises(fixed.HTTPError):
            requester.get(fixed.CATALOGUE)
        self.assertEqual(live.remaining(), 0)
        self.assertGreater(private.remaining(), 50)


class TenClientSchedulerTests(FixedSchedulerFixture, unittest.TestCase):
    route_count, expanded = 10, True
    tick_step = .01

    def test_all_hundred_repeat_about_every_five_seconds_at_two_a_second_per_client(self):
        self.tick(self.now)
        self.advance(31)
        by_key, by_route = defaultdict(list), defaultdict(list)
        for at, key, index in self.starts:
            by_key[key].append(at)
            by_route[index].append(at)
        self.assertEqual(set(by_key), set(range(-100, 0)))
        gaps = [b - a for v in by_key.values() for a, b in zip(v, v[1:])]
        self.assertGreaterEqual(min(gaps), 5 - 1e-6)
        self.assertLess(max(gaps), 6.5)
        for stamps in by_route.values():
            self.assertTrue(all(b - a >= .5 - 1e-6 for a, b in zip(stamps, stamps[1:])))


if __name__ == "__main__":
    unittest.main()
