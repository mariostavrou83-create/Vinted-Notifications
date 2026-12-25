"""No live calls. Shared pages can change order only."""

import unittest

from pyVintedVN.items.item import Item
from saved_search_feed import SavedSearchFeed


BASE = "https://www.vinted.co.uk/catalog?"


def card(number, title="vintage shirt", brand="A Brand"):
    return Item({
        "id": number, "title": title, "url": f"/items/{number}",
        "item_box": {"first_line": brand},
        "price": {"amount": "5.00", "currency_code": "GBP"},
    })


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.feed = SavedSearchFeed()
        self.queries = {
            1: (1, BASE + "search_text=tie"),
            -2: (2, BASE + "search_text=shirt"),
            -3: (2, BASE + "brand_ids[]=4"),
        }
        self.states = {q: dict(primed=True, url=row[1], max_item_id=100, revision=1)
                       for q, row in self.queries.items()}
        self.feed.configure(self.queries)
        self.assertEqual(self.feed.parents, 2)
        self.screen(0, 101)

    def screen(self, now, *numbers):
        self.feed.screen([card(i) for i in numbers], self.queries, self.states, now)

    def dispatch(self, now, failures=None):
        eligible = [(0, 0, q) for q in self.queries]
        self.feed.prioritise(eligible, self.queries, self.states, failures or {}, now)
        key = eligible[0][2]
        return key, self.feed.dispatched([key], now)

    def test_baseline_duplicates_frontier_and_edit(self):
        self.screen(4, 101, 90)
        self.assertFalse(self.feed.hints)
        self.screen(8, 102, 101)
        self.assertIn(-2, self.feed.hints)
        self.states[-2]["revision"] += 1
        self.assertEqual(self.dispatch(9)[0], 1)
        self.screen(12, 102, 101)
        self.assertFalse(self.feed.hints)
        self.states[-2]["primed"] = False
        self.screen(16, 103)
        self.assertFalse(self.feed.hints)

    def test_persistent_matches_cannot_starve_fifo(self):
        reads = []
        for i in range(10):
            self.screen(4 * (i + 1), 102 + i)
            reads.append(self.dispatch(4 * (i + 1) + 0.5)[0])
        self.assertEqual(reads, [-2, 1, 1] * 3 + [-2])

    def test_learn_label_and_measure_confirmations_only_on_original_query(self):
        self.feed.observe(-3, self.queries[-3][1], [card(96), card(95)], [], 1)
        self.screen(4, 105)
        self.assertIn(-3, self.feed.hints)
        key, hints = self.dispatch(5)
        self.assertEqual(key, -2)
        self.feed.observe(key, self.queries[key][1], [card(105)], hints, 5.4)
        self.assertEqual(self.feed.stats["within5"], 1)
        self.assertEqual(self.feed.stats["confirmed"], 1)
        self.assertEqual(self.feed.stats["verified"], 1)

    def test_expired_failed_and_changed_searches_stay_in_rotation(self):
        self.screen(4, 102)
        self.assertEqual(self.dispatch(5, {-2: 1})[0], 1)
        self.screen(8, 103)
        self.assertEqual(self.dispatch(22)[0], 1)
        self.screen(24, 104)
        self.screen(28, 105)
        self.queries[-2] = (2, BASE + "search_text=scarf")
        self.feed.configure(self.queries)
        self.assertFalse(self.feed.hints)

    def test_missing_overlap_increases_sampling_but_frozen_page_yields_slots(self):
        self.feed.dispatched([1], 1)
        self.screen(4, 102)
        self.screen(8, 103)
        self.feed.start(8, 2)
        self.assertFalse(self.feed.due(14))  # Must still let an exact read run.
        self.feed.dispatched([1], 9)
        self.assertTrue(self.feed.due(10))
        for t in range(12, 129, 4):
            self.screen(t, 103)
        self.assertFalse(self.feed.due(135))
        self.assertTrue(self.feed.due(249))
        self.screen(249, 104)
        self.assertFalse(self.feed.hints)

    def test_hard_error_does_not_loop(self):
        self.feed.failed(1, 400)
        self.feed.dispatched([1], 2)
        self.assertFalse(self.feed.due(6000))
