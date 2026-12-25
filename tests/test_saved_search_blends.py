"""Offline checks for opt-in grouped reads inside the existing request budget."""

import os
import unittest
from collections import defaultdict
from contextlib import closing
from itertools import pairwise
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

import search_settings
import test_saved_search_fast_polling as fast


def values(params, name):
    return {part for row in params.get(f"attribute_ids[{name}]", ()) for part in row.split(",")}


class BlendPollingTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, MSJ_SEARCH_BLENDS="1", MSJ_SAVED_SEARCH_FEED="1"))
        # Reuse the mock worker, clock and real SQLite fixture without inheriting
        # the single-page test cases or collecting them a second time.
        self.case = case = fast.FastPollingTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        case.budget.auth_rate = 2
        self.pages = defaultdict(list)
        self.reject = None
        self.rejected = None
        case.poller.executor.submit = self.submit

        queries = search_settings.active_queries()
        states = search_settings.processing_states()
        for i, row in enumerate(queries):
            q = row[0]
            scope = f"brand_ids[]={q % 77 + 1}" if q <= 497 else f"catalog[]={q % 3 + 1}"
            url = row[1] + f"&{scope}&size_ids[]={q % 4 + 1}&price_to={15 + q % 3}"
            queries[i] = case.exact[q] = (q, url, *row[2:])
            states[q]["url"] = url
        with closing(search_settings.connection()) as conn, conn:
            conn.executemany("UPDATE queries SET query=? WHERE id=?", [(r[1], r[0]) for r in queries])

    def submit(self, fetch, query, count):
        case = self.case
        if query[0]:
            return case.submit(fetch, query, count)
        url = query[1]
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(count, 96)
        if self.reject and not self.rejected and len(values(params, "brand")) == 77:
            self.rejected = url
            case.hold_feed = True
        else:
            self.pages[url].append(case.now)
            # Model repeated versions with overlapping IDs and no keyword matches.
            latest = 1000 * (list(self.pages).index(url) + 1) + int(case.now // 120)
            case.feed_items = [fast.listing(latest, "other"), fast.listing(latest - 1, "other")]
        with patch.object(fast, "FEED", query):
            future = case.submit(fetch, query, count)
        if case.hold_feed:
            case.hold_feed = False
            response = requests.Response()
            response.status_code = self.reject
            future.set_exception(requests.HTTPError(response=response))
        return future

    def run_slots(self, count):
        case = self.case
        for _ in range(count):
            case.poller.tick()
            case.now += 0.5
        self.assertEqual(len(case.starts), count)
        for (before, first), (after, second) in pairwise(case.starts):
            self.assertGreaterEqual(after - before, 0.5)
            self.assertTrue(first or second, "Two group requests without an exact search")

    def test_two_blends_keep_every_filter_and_share_five_slots(self):
        self.run_slots(900)
        self.assertEqual(self.case.assert_exact_results_only(), set(range(1, 532)))
        self.assertEqual(len(self.pages), 2)
        brands, categories = set(), set()
        for url, times in self.pages.items():
            params = parse_qs(urlsplit(url).query)
            self.assertEqual(params["order"], ["newest_first"])
            self.assertEqual(params["currency"], ["GBP"])
            self.assertEqual(float(params["price_to"][0]), 17)
            self.assertEqual(values(params, "size"), {"1", "2", "3", "4"})
            self.assertNotEqual(bool(values(params, "brand")), bool(values(params, "catalog")))
            brands.update(values(params, "brand"))
            categories.update(values(params, "catalog"))
            self.assertGreaterEqual(len(times), 179)
            for a, b in pairwise(times):
                self.assertLessEqual(b - a, 3)
                self.assertEqual(b - a, 5 * 0.5)
        self.assertEqual(brands, set(map(str, range(1, 78))))
        self.assertEqual(categories, {"1", "2", "3"})

    def check_rejected_blend(self, status):
        self.reject = status
        self.run_slots(720)
        self.assertIsNotNone(self.rejected)
        self.assertNotIn(self.rejected, self.pages)
        self.assertEqual(self.case.assert_exact_results_only(), set(range(1, 532)))
        # Ignore a category blend that may have succeeded before the rejection.
        recent = [parse_qs(urlsplit(url).query) for url, times in self.pages.items()
                  if times[-1] >= self.case.now - 90]
        self.assertEqual(len(recent), 10)
        self.assertEqual(sum(bool(values(p, "brand")) for p in recent), 8)
        self.assertEqual(set.union(*(values(p, "brand") for p in recent)), set(map(str, range(1, 78))))
        self.assertEqual(set.union(*(values(p, "catalog") for p in recent)), {"1", "2", "3"})

    def test_invalid_blend_restores_narrow_groups(self):
        self.check_rejected_blend(400)

    def test_uri_too_long_restores_narrow_groups(self):
        self.check_rejected_blend(414)

    def test_rate_limit_blocks_every_scope_and_resumes_with_exact_checks(self):
        self.reject = 429
        case = self.case
        case.wait_for_feed()
        self.assertIsNotNone(self.rejected)
        case.budget.pause(120, rate_limited=True)
        before = list(case.starts)
        case.advance(119.75)
        self.assertEqual(case.starts, before)
        case.advance(3)
        resumed = case.starts[len(before):]
        self.assertTrue(resumed)
        self.assertGreaterEqual(resumed[0][0], before[-1][0] + 120)
        self.assertTrue(all(query_id for _, query_id in resumed))
        case.assert_exact_results_only()
