"""Offline scheduling tests. All pages and clocks are local fixtures."""
import os
import unittest
from unittest.mock import patch

import polling
from saved_search_feed import SavedSearchFeed
from test_saved_search_fast_polling import CATALOG, listing


class SprintTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, MSJ_SEARCH_OPPORTUNITY="1",
                                     MSJ_SEARCH_BLENDS="1", MSJ_FAST_SAVED_ALERTS="1",
                                     MSJ_SEARCH_SPRINT="1"))
        self.feed = SavedSearchFeed()
        self.queries = {1: (1, CATALOG + "search_text=hat&brand_ids[]=3"),
                        2: (2, CATALOG + "search_text=scarf"),
                        3: (3, CATALOG + "search_text=coat")}
        self.states = {n: dict(url=row[1], primed=True, revision=1, max_item_id=10)
                       for n, row in self.queries.items()}
        self.feed.configure(self.queries)
        self.page(0, [listing(50, "plain")])
        self.page(1, [listing(40, "plain")])

    def page(self, at, cards, rate=2, recovery=False):
        self.feed.start(at, rate, recovering=recovery)
        self.feed.screen(cards, self.queries, self.states, at+.25, wall_start=1000+at)

    def test_empty_turns_allow_a_pair_then_require_exact(self):
        self.page(2, [listing(50, "plain")])
        self.assertTrue(self.feed.due(2.5))
        self.page(2.5, [listing(40, "plain")])
        self.assertFalse(self.feed.due(3))
        self.feed.dispatched([2], 3)
        self.assertTrue(self.feed.due(3.5))
        self.assertEqual(self.feed.stats["pairs"], 1)

    def test_no_pair_during_slow_or_recovery_slots(self):
        for n, rate, recovery in ((2, 1, False), (3, 2, True)):
            self.page(n, [listing(40, "plain")], rate, recovery)
            self.assertFalse(self.feed.due(n+.5))
        self.assertEqual(self.feed.stats["pairs"], 0)

    def test_two_distinct_literals_get_two_confirmations_before_next_page(self):
        self.page(2, [listing(50, "plain")])
        self.page(2.5, [listing(51, "scarf"), listing(52, "coat")])
        self.assertEqual(self.feed.exact_left, 2)
        self.assertFalse(self.feed.due(3))
        self.feed.dispatched([2], 3)
        self.assertFalse(self.feed.due(3.5))
        self.feed.dispatched([3], 3.5)
        self.assertTrue(self.feed.due(4))

    def test_only_rising_id_in_the_corresponding_scope_gets_prior_read_time(self):
        self.page(2, [listing(50, "plain")])
        self.page(2.5, [listing(46, "coat"), listing(52, "scarf")])
        def stamp(n, ident, wall=1003, url=None):
            item = listing(ident, "scarf")
            self.feed.mark_rises(n, url or self.queries[n][1], [item], wall)
            return getattr(item, "shared_rise_at", None)
        self.assertEqual(stamp(2, 52), 1001)
        self.assertIsNone(stamp(2, 46))
        self.assertIsNone(stamp(1, 52))
        self.assertIsNone(stamp(2, 52, url="changed"))
        self.assertIsNone(stamp(2, 52, wall=1032))
        self.assertIsNone(stamp(2, 40))
        self.feed.reset()
        self.assertIsNone(stamp(2, 52))

    def test_new_baseline_after_pause_cannot_label_existing_items_as_new(self):
        self.page(40, [listing(1600, "hat")])
        item = listing(1600, "hat")
        self.feed.mark_rises(1, self.queries[1][1], [item], 1041)
        self.assertFalse(hasattr(item, "shared_rise_at"))

    def test_literal_matches_survive_a_large_batch_but_are_not_urgent_forever(self):
        self.page(2, [listing(50, "plain")])
        self.page(2.5, [listing(52, "scarf")])
        hint = self.feed.hints[2]
        self.assertTrue(self.feed.current(hint, self.states[2], 30))
        self.assertFalse(self.feed.current(hint, self.states[2], 65))
        eligible = [(0, 0, 1), (0, 0, 2)]
        self.assertFalse(self.feed.prioritise(eligible, self.queries, self.states, {}, 30,
                                             urgent_only=True, rapid=True))
        self.assertTrue(self.feed.prioritise(eligible, self.queries, self.states, {}, 30))
        self.assertEqual(eligible[0][2], 2)

    def test_sprint_requires_healthy_reads_in_addition_to_elapsed_time(self):
        budget = polling.RequestBudget()
        budget.start_gradually()
        for t in range(100, 161, 3):
            budget.server_success(t)
        self.assertFalse(budget.finish_startup(160))
        budget.server_success(170)
        self.assertFalse(budget.finish_startup(170))

    def test_warmup_requires_valid_continuous_fetches_and_no_rate_restriction(self):
        budget = polling.RequestBudget()
        budget.start_gradually()
        for t in range(100, 130):
            budget.server_success(t)
            self.assertFalse(budget.finish_startup(t))
        budget.failed_fetch(130)
        for t in range(131, 161):
            budget.server_success(t)
            self.assertFalse(budget.finish_startup(t))
        budget.server_success(161)
        self.assertTrue(budget.finish_startup(161))
        self.assertEqual(budget.dispatch_rate(2, 161), 2)
        with patch.object(polling.time, "monotonic", return_value=162):
            budget.pause_auth_refusal(100)
            budget.pause(135, rate_limited=True)
            self.assertEqual(budget.remaining(), 135)
        for t in range(297, 340):
            budget.server_success(t)
        self.assertFalse(budget.finish_startup(339))
        self.assertLessEqual(budget.dispatch_rate(2, 339), 1)


class FiveSecondCoverageTests(unittest.TestCase):
    def test_every_scope_continues_immediately_after_a_server_hold(self):
        from test_saved_search_blends import BlendPollingTests
        self.enterContext(patch.dict(os.environ, MSJ_SEARCH_OPPORTUNITY="1",
                                     MSJ_FAST_SAVED_ALERTS="1", MSJ_SEARCH_SPRINT="1"))
        fixture = BlendPollingTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.reject = 429
        c = fixture.case
        c.wait_for_feed()
        self.assertTrue(c.poller.feed.five_seconds)
        c.budget.pause(75, rate_limited=True)
        before = len(c.starts)
        at = c.now
        c.advance(74.75)
        self.assertEqual(len(c.starts), before)
        c.advance(20)
        self.assertEqual(c.starts[before][0], at + 75)
        self.assertTrue(c.starts[before][1])  # Successful exact probe first
        self.assertEqual(len(fixture.pages), 2)
        self.assertEqual(set.union(*c.poller.feed.scopes.values()), set(range(1, 532)))
        for reads in fixture.pages.values():
            self.assertLessEqual(reads[0] - (at + 75), 5)
            self.assertTrue(all(b-a <= 5 for a, b in zip(reads, reads[1:])))
        self.assertEqual(c.poller.target, 5)
