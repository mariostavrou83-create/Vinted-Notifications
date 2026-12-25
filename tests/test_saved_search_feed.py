"""No live calls. Shared pages can change order only."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from pyVintedVN.items.item import Item
from saved_search_feed import Hint, SavedSearchFeed, common_page
from saved_search_rules import compile_rule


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
        for _ in self.feed.scopes:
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

    def test_three_strong_hits_can_use_existing_slots_then_repay_ordinary_reads(self):
        self.feed.fast_confirm = True
        # Refill with new strong matches even during repayment, as on a busy feed.
        reads = []
        for i in range(18):
            now = 3 + i * 0.5
            self.feed.hints[-2] = Hint(now, 24, 1000+i, self.queries[-2][1], 1)
            reads.append(self.dispatch(now)[0])
        self.assertEqual(reads, ([-2] * 3 + [1] * 6) * 2)

    def test_second_early_slot_needs_a_distinct_fresh_strong_match(self):
        self.feed.fast_confirm = True
        for item, score, age in ((401, 28, 0), (402, 10, 0), (403, 30, 3)):
            self.feed.fifo_left = 0
            self.feed.hints.clear()
            self.feed.hints[-2] = Hint(5, 28, 401, self.queries[-2][1], 1)
            self.assertEqual(self.dispatch(5)[0], -2)
            self.feed.hints[-3] = Hint(5, score, item, self.queries[-3][1], 1)
            self.assertEqual(self.dispatch(5 + age)[0], 1)
            self.assertEqual(self.feed.fifo_left, 1)
            self.assertIn(-3, self.feed.hints)

    def test_verification_clock_records_only_an_actual_returned_item(self):
        hints = [Hint(4, 25, n, self.queries[-2][1], 1) for n in (230, 231)]
        with self.assertLogs("saved_search_feed", level="INFO") as lines:
            self.feed.observe(-2, self.queries[-2][1], [card(230)], hints, 5.25)
        self.assertEqual(len(lines.output), 1)
        self.assertIn("item=230 source=shared seen_to_verified=1.250", lines.output[0])

    def test_learn_label_and_measure_confirmations_only_on_original_query(self):
        self.feed.observe(-3, self.queries[-3][1], [card(96), card(95)], [], 1)
        self.screen(4, 105)
        self.assertIn(-3, self.feed.hints)
        key, hints = self.dispatch(5)
        self.assertEqual(key, -3)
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
        for t in range(12, 161, 4):
            self.screen(t, 103)
        self.assertFalse(self.feed.due(170))
        self.assertTrue(self.feed.due(281))
        self.screen(281, 104)
        self.assertFalse(self.feed.hints)

    def test_exact_page_can_advance_other_searches_without_changing_feed_clock(self):
        def observed(*ids):
            self.feed.peers(1, self.queries[1][1], [card(i, "tie shirt") for i in ids],
                            self.queries, self.states, 4)

        observed(99, 101, 102)
        self.assertEqual(self.feed.stats["peer_new"], 1)
        self.assertEqual(set(self.feed.hints), {-2})
        self.assertEqual(self.feed.last_page, 0)
        self.assertEqual(self.dispatch(5)[0], -2)
        observed(102)
        self.assertFalse(self.feed.hints)
        self.states[1]["primed"] = False
        observed(103)
        self.assertFalse(self.feed.hints)

    def test_coarse_page_never_tightens_a_shared_filter(self):
        from urllib.parse import parse_qs, urlsplit

        url = common_page("www.vinted.co.uk", [
            compile_rule(BASE + "catalog[]=121&size_ids[]=3&price_to=18&search_text=fur"),
            compile_rule(BASE + "catalog[]=12&price_to=12&search_text=trim"),
        ])
        self.assertEqual(parse_qs(urlsplit(url).query), {
            "attribute_ids[catalog]": ["12,121"], "order": ["newest_first"],
            "price_to": ["18.00"], "currency": ["GBP"],
        })

    def test_large_rotation_covers_each_keyword_and_compares_only_like_pages(self):
        queries = {}
        for i in range(531):
            filters = f"brand_ids[]={i % 43 + 1}" if i < 497 else f"catalog[]={i % 3 + 1}"
            queries[-i] = (i // 3, BASE + filters + f"&search_text=term{i}&price_to=15")
        feed = SavedSearchFeed()
        feed.configure(queries)
        self.assertEqual(len(feed.scopes), 10)
        self.assertEqual(set.union(*feed.scopes.values()), set(queries))
        self.assertEqual(sum(map(len, feed.scopes.values())), len(queries))
        for url, grouped in feed.scopes.items():
            combined = compile_rule(url)
            for key in grouped:
                rule = feed.rules[key]
                self.assertTrue(rule.brands <= combined.brands)
                self.assertGreaterEqual(combined.maximum, rule.maximum)
                for field, values in combined.filters:
                    self.assertTrue(dict(rule.filters)[field] <= values)
        visited = []
        for i in range(20):
            visited.append(feed.url)
            feed.screen([card(200+i%10), card(800+i)], queries, {}, 4*i)
        self.assertEqual(len(set(visited)), 10)
        self.assertEqual(visited[:10], visited[10:])
        self.assertEqual(feed.stats["gaps"], 0)
        self.assertEqual(feed.stats["cycle_max"], 40)
        self.assertEqual(feed.stats["new"], 10)

    def test_hard_error_does_not_loop(self):
        self.feed.failed(1, 400)
        self.feed.dispatched([1], 2)
        self.assertFalse(self.feed.due(6000))

    def test_one_rejected_brand_union_keeps_the_small_groups(self):
        feed = SavedSearchFeed()
        feed.try_blends = True
        queries = {i: (i, BASE + f"brand_ids[]={i}&search_text=shirt") for i in range(1, 78)}
        feed.configure(queries)
        rejected = feed.url
        self.assertEqual(len(feed.scopes), 1)
        feed.failed(1, 414)
        feed.configure(queries)
        self.assertNotIn(rejected, feed.scopes)
        self.assertEqual(len(feed.scopes), 8)
        self.assertFalse(feed.blended)

    def test_local_home_hints_do_not_touch_group_clock_or_exact_history(self):
        from saved_search_rules import Card
        self.feed.home = SimpleNamespace(last_page=1, read=Mock(return_value=[Card(card(106))]))
        self.feed.screen_home(self.queries, self.states, 4, 100)
        self.assertEqual(self.feed.last_page, 0)
        self.assertFalse(self.feed.peer_history)
        key, hints = self.dispatch(5)
        self.assertEqual(key, -2)
        self.assertTrue(hints[0].home)
        self.assertEqual(self.feed.stats["confirmed"], 0)
        self.feed.observe(key, self.queries[key][1], [card(106)], hints, 5.1)
        self.assertEqual(self.feed.stats["home_confirmed"], 1)
        self.assertEqual(self.feed.stats["within3"], 1)
        self.feed.configure({})
        self.assertIsNone(self.feed.home)
