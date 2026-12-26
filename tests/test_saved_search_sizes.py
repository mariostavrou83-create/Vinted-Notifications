"""Offline ranking of sparse UK cards using observed, exact size labels."""

import os
import unittest
from unittest.mock import patch

from polling import FetchedPage
from pyVintedVN.items.item import Item
from pyVintedVN.items.items import _parsed_items
from saved_search_feed import SavedSearchFeed
from saved_search_home import _card
from saved_search_rules import Card, compile_rule


BASE = "https://www.vinted.co.uk/catalog?"


def listing(number, size="UK 10", **changes):
    raw = {
        "id": number, "url": f"/items/{number}", "title": "Vintage jacket",
        "price": {"amount": "5.00", "currency_code": "GBP"},
        "item_box": {"first_line": "Studio", "second_line": f"{size} · Good"},
    }
    return Item(dict(raw, **changes), "www.vinted.co.uk")


class SizeHintTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, MSJ_SEARCH_OPPORTUNITY="1", MSJ_SEARCH_SPRINT="1"))
        self.feed = SavedSearchFeed()
        self.queries = {
            -1: (1, BASE + "search_text=jacket&size_ids[]=2"),
            -2: (2, BASE + "search_text=jacket&size_ids[]=3"),
            -3: (3, BASE + "search_text=jacket&size_ids[]=2,3&brand_ids[]=5"),
            -4: (4, BASE + "search_text=jacket&size_ids[]=4&brand_ids[]=5"),
        }
        self.feed.configure(self.queries)

    def learn(self, query, page):
        self.feed.observe(query, self.queries[query][1], page, [], 1)

    def test_only_consistent_distinct_examples_from_live_single_size_exact_queries(self):
        pair = [listing(1), listing(2)]
        for page in (pair[:1], pair[:1] * 2, [*pair, listing(3, "UK 12")],
                     [listing(1), listing(2, size_id=3)]):
            self.learn(-1, page)
        self.learn(-3, pair)
        self.feed.observe(-2, self.queries[-1][1], pair, [], 1)
        self.assertFalse(self.feed.size_labels)
        self.assertEqual(self.feed.labels, {"5": "studio"})
        # A known brand should not suppress learning a new display size.
        self.learn(-4, [listing(1), listing(2, "uk   10")])
        self.assertEqual(self.feed.size_labels, {"4": "uk 10"})
        self.feed.configure({})
        self.assertFalse(self.feed.size_labels)

    def test_trimmed_exact_page_can_supply_examples_without_changing_the_batch(self):
        raw = [listing(n).raw_data for n in (21, 22)]
        page = FetchedPage(_parsed_items(raw, "www.vinted.co.uk", 100), 0, 1)
        self.learn(-1, page)
        self.assertEqual(self.feed.size_labels, {"2": "uk 10"})
        self.assertEqual(list(page), [])
        self.assertEqual(page.catalogue_ids, ("21", "22"))

    def test_only_a_bonus_without_numeric_size_and_already_matching_other_fields(self):
        labels = {"2": "uk 10"}
        rule = compile_rule(BASE + "search_text=jacket&size_ids[]=2,3")
        for size in ("", "UK 10-12", "UK 12", [], "x" * 101):
            unknown = Card(listing(1, size_title=size, item_box={}))
            self.assertEqual(rule.score(unknown, {}, labels), rule.score(unknown, {}))
            self.assertGreater(rule.score(unknown, {}, labels), 0)
        numeric = Card(listing(1, size_id=3))
        self.assertEqual(rule.score(numeric, {}, labels), rule.score(numeric, {}))
        self.assertEqual(rule.score(Card(listing(1, size_id=4)), {}, labels), 0)
        self.assertEqual(rule.score(Card(listing(1, title="boots")), {}, labels), 0)
        self.assertEqual(compile_rule(BASE + "size_ids[]=2").score(Card(listing(1)), {}, labels), 0)
        home = _card(dict(id="123", first_seen_at=10, url="https://www.vinted.co.uk/items/123",
                          title="Vintage jacket", brand="Studio", price="5", size="UK 10"), 9, 10)
        self.assertEqual(rule.score(home, {}, labels), rule.score(home, {}) + 2)

    def test_priority_changes_only_with_sprint_and_never_confirms_by_itself(self):
        queries = {q: self.queries[q] for q in (-1, -2)}
        states = {q: dict(primed=True, url=row[1], revision=1, max_item_id=100)
                  for q, row in queries.items()}
        for enabled, expected in (("0", -1), ("1", -2)):
            with patch.dict(os.environ, MSJ_SEARCH_SPRINT=enabled):
                self.feed = SavedSearchFeed()
            self.feed.configure(queries)
            self.learn(-2, [listing(1), listing(2)])
            self.feed._match([Card(listing(103))], queries, states, 2)
            self.assertEqual(set(self.feed.hints), set(queries))
            eligible = [(0, 0, q) for q in queries]
            self.feed.prioritise(eligible, queries, states, {}, 2)
            self.assertEqual(eligible[0][2], expected)
            hints = self.feed.dispatched([expected], 2)
            self.feed.observe(expected, queries[expected][1], [], hints, 2.2)
            self.assertEqual(self.feed.stats["confirmed"], 0)
            self.assertEqual(states[expected]["max_item_id"], 100)
