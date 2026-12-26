"""Offline checks for fresh-first verification, fair scheduling and rate recovery."""

import os
import unittest
from collections import deque
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import test_saved_search_fast_polling as fast
from saved_search_feed import Hint, SavedSearchFeed
from saved_search_rules import Card, compile_rule


class OpportunityTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, MSJ_SEARCH_OPPORTUNITY="1",
                                     MSJ_FAST_SAVED_ALERTS="1", MSJ_SEARCH_BLENDS="1"))
        self.feed = SavedSearchFeed()
        self.queries = {n: (n, fast.CATALOG + "search_text=" + words)
                        for n, words in enumerate(("ordinary", "blue+trim", "jacket", "blue"), 1)}
        self.states = {n: dict(primed=True, url=row[1], max_item_id=100, revision=1)
                       for n, row in self.queries.items()}
        self.feed.configure(self.queries)

    def hint(self, n, item, at=10, score=25, evidence=2):
        return Hint(at, score, item, self.queries[n][1], 1, evidence=evidence)

    def select(self, now, urgent=False, failures=None):
        eligible = [(0, 0, n) for n in self.queries]
        chosen = self.feed.prioritise(eligible, self.queries, self.states, failures or {}, now,
                                     urgent_only=urgent, rapid=True)
        return eligible[0][2] if chosen else None

    def test_literal_seller_text_outranks_brand_scrambled_or_joined_terms(self):
        rule = compile_rule(self.queries[2][1])
        def evidence(title, description="", brand=""):
            return rule.evidence(Card(dict(id=110, title=title, description=description, brand_title=brand)))
        self.assertEqual(evidence("Bright blue-trim shirt"), 2)
        self.assertEqual(evidence("shirt", "Blue trim"), 1)
        for title, description, brand in (
            ("trim blue", "", ""), ("", "", "Blue Trim"), ("Blue", "Trim", ""),
            ("Blue", "", "Trim"), ("Blue trimmed", "", ""),
        ):
            self.assertEqual(evidence(title, description, brand), 0)
        self.feed.hints = {2: self.hint(2, 201, score=45, evidence=0),
                           3: self.hint(3, 202, score=8), 4: self.hint(4, 203, score=25, evidence=1)}
        self.assertEqual(self.select(10.5, urgent=True), 3)

    def test_old_or_ineligible_hint_cannot_take_early_slot_or_hide_new_listing(self):
        self.feed.hints = {2: self.hint(2, 201, at=4, score=50),
                           3: self.hint(3, 202), 4: self.hint(4, 203)}
        self.states[3]["revision"] += 1
        self.assertIsNone(self.select(10, urgent=True, failures={4: 1}))
        self.assertEqual(self.feed.fifo_left, 0)
        self.feed._match([Card(fast.listing(211, "Blue Trim"))], self.queries, self.states, 10.5)
        self.assertEqual(self.feed.hints[2].item_id, 211)
        self.assertEqual(self.select(10.5, urgent=True), 2)

    def test_home_snapshot_age_is_not_reset_when_read(self):
        card = Card(fast.listing(204, "jacket"))
        card.first_seen_at = 93
        self.feed.home = SimpleNamespace(last_page=1, read=Mock(return_value=[card]))
        self.feed.screen_home(self.queries, self.states, 10, 100)
        self.assertEqual(self.feed.hints[3].at, 3)
        self.assertIsNone(self.select(10, urgent=True))

    def test_literal_flood_reserves_half_the_slots_for_ordinary_checks(self):
        reads = []
        for index in range(18):
            self.feed.hints[2] = self.hint(2, 300 + index, at=index)
            reads.append(self.select(index) or 1)
            self.feed.dispatched([reads[-1]], index)
        self.assertEqual(reads, ([2] * 3 + [1] * 3) * 3)

    def test_quiet_window_requires_two_consistent_intervals_and_ends_early(self):
        self.feed.configure({1: self.queries[1], 2: (2, self.queries[2][1] + "&brand_ids[]=11")})
        self.assertEqual(len(self.feed.scopes), 2)
        times = self.feed.change_times[self.feed.url] = deque([100, 220], maxlen=3)
        for now, slots in [(221, 1), (341, 3), (431, 1), (450, 1)]:
            if now == 341:
                times.append(340)
            if now == 450:
                times.append(441)
            self.feed.start(now, 2)
            self.assertEqual(self.feed.exact_left, slots)
        times.append(460)
        self.feed.start(461, 2)
        self.assertEqual(self.feed.exact_left, 1)
        self.feed.reset()
        self.assertFalse(self.feed.change_times)

    def test_repeated_successful_pages_do_not_hide_first_match_after_a_lull(self):
        for at in range(0, 161, 4):
            self.feed.screen([fast.listing(170, "plain")], self.queries, self.states, at)
        self.assertTrue(self.feed.stalled)
        self.assertEqual(self.feed.stats["stalls"], 1)
        self.assertEqual(self.feed.retry_at, 0)
        self.feed.screen([fast.listing(171, "blue trim")], self.queries, self.states, 164)
        self.assertFalse(self.feed.stalled)
        self.assertEqual(self.feed.hints[2].item_id, 171)


class OpportunitySchedulerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, MSJ_SEARCH_OPPORTUNITY="1",
                                     MSJ_FAST_SAVED_ALERTS="1", MSJ_SEARCH_BLENDS="1"))
        self.case = case = fast.FastPollingTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        case.budget.auth_rate = 2

    def test_fresh_literal_uses_next_slot_early_then_repays_it(self):
        c = self.case
        c.feed_items = [fast.listing(101, "other")]
        c.wait_for_feed()
        c.advance(5)  # All 531 initial query deadlines have elapsed.
        c.feed_items = [fast.listing(102, "term531"), *c.feed_items]
        c.advance(10)
        i = next(i for i, (_, q) in enumerate(c.starts) if q == 531)
        self.assertEqual(c.starts[i-1][1], 0)
        self.assertAlmostEqual(c.starts[i][0] - c.starts[i-1][0], 0.25)
        self.assertAlmostEqual(c.starts[i+1][0] - c.starts[i-1][0], 1.0)
        self.assertTrue(all(not q or t - c.starts[n-1][0] >= .5
                            for n, (t, q) in enumerate(c.starts) if n and q != 531))
        self.assertNotIn(102, [item.id for batch in list(c.queue.queue) for item in batch[0]])

    def test_limits_hold_every_read_and_only_healthy_exact_probes_restore_discovery(self):
        c = self.case
        c.hold_feed = True
        c.wait_for_feed()
        c.hold_feed = False
        response = requests.Response()
        response.status_code = 429
        for hold in (80, 150):
            start = c.now
            before = len(c.starts)
            c.budget.pause(hold, rate_limited=True)
            c.inflight.set_exception(requests.HTTPError(response=response))
            c.poller.tick()
            c.advance(hold - .25)
            self.assertEqual(len(c.starts), before)
            c.advance(6)
            resumed = c.starts[before:]
            self.assertTrue(resumed)
            self.assertGreaterEqual(resumed[0][0] - start, hold)
            self.assertTrue(all(q for _, q in resumed))
            if hold == 80:
                c.hold_feed = True
                c.advance(5)
                self.assertEqual(c.starts[-1][1], 0)
                self.assertGreaterEqual(c.starts[-1][0] - start, hold + 5)
                self.assertTrue(all(b-a >= 1 for (a,_),(b,_) in pairwise(c.starts[before:])))
                c.hold_feed = False
            else:
                c.advance(30)
                self.assertTrue(all(q for _, q in c.starts[before:]))
                self.assertTrue(all(b-a >= 2 for (a,_),(b,_) in pairwise(c.starts[before:])))
