"""Offline hints only. An ordinary saved-search page must confirm each alert."""

import unittest
from types import SimpleNamespace

from pyVintedVN.items.item import Item
from saved_search_rules import Card, compile_rule


BASE = "https://www.vinted.co.uk/catalog?"


def card(**changes):
    raw = {
        "id": 123,
        "title": "Y2K fur-trim jacket",
        "item_box": {"first_line": "River Island"},
        "url": "/items/123",
        "price": {"amount": "10.50", "currency_code": "GBP"},
    }
    return Card(Item(dict(raw, **changes), "www.vinted.co.uk"))


class RuleTests(unittest.TestCase):
    def test_actual_url_parser_merges_direct_legacy_and_repeated_filters(self):
        url = BASE + "brand_ids[]=12&brand_ids[]=13&attribute_ids%5Bbrand%5D=12,15&search_text=Fur+trim"
        rule = compile_rule(url)
        self.assertIs(rule, compile_rule(url))
        self.assertEqual(rule.host, "www.vinted.co.uk")
        self.assertEqual(rule.brands, frozenset({"12", "13", "15"}))
        self.assertEqual(rule.words, frozenset({"fur", "trim"}))
        self.assertGreater(rule.score(card(brand_id=15), {}), 0)
        self.assertEqual(rule.score(card(brand_id=14), {}), 0)

    def test_whole_words_and_description(self):
        rule = compile_rule(BASE + "search_text=fur+trim")
        title = rule.score(card(), {})
        description = rule.score(card(title="Jacket", description="Fur TRIM"), {})
        self.assertGreater(title, description)
        self.assertGreater(description, 0)
        self.assertEqual(rule.score(card(title="Furry trim"), {}), 0)
        self.assertEqual(rule.score(card(title="Fur", description="Trim"), {}), 0)

    def test_brand_only_needs_id_or_exact_learned_label(self):
        rule = compile_rule(BASE + "brand_ids[]=83")
        sample = card()
        self.assertEqual((sample.id, sample.label, sample.brand_id), (123, "river island", ""))
        self.assertEqual(rule.score(sample, {}), 0)
        self.assertEqual(rule.score(sample, {"83": "river"}), 0)
        self.assertGreater(rule.score(sample, {"83": "river island"}), 0)
        self.assertEqual(rule.score(card(brand_id=55), {"83": "river island"}), 0)
        self.assertGreater(rule.score(card(brand_id="83"), {}), 0)

    def test_price_currency_and_no_broad_promotions(self):
        rule = compile_rule(BASE + "search_text=fur&price_to=10.50&price_from=10")
        self.assertGreater(rule.score(card(), {}), 0)
        for value, code in (("10.51", "GBP"), ("9.99", "GBP"), ("10", "EUR"), ("nan", "GBP")):
            self.assertEqual(rule.score(card(price={"amount": value, "currency_code": code}), {}), 0)
        self.assertEqual(compile_rule(BASE + "price_to=20").score(card(), {}), 0)
        self.assertEqual(compile_rule(BASE + "size_ids[]=2").score(card(size_id=2), {}), 0)

    def test_known_structural_conflicts_block_hints(self):
        rule = compile_rule(BASE + "search_text=fur&catalog[]=12&size_ids[]=2,3&color_ids[]=7"
                            "&status_ids[]=5&material_ids[]=3&country_ids[]=33&city_ids[]=4")
        self.assertGreater(rule.score(card(category_ids=[12, 82], size_id=2, color_ids=[7]), {}), 0)
        self.assertEqual(rule.score(card(category_ids=[99]), {}), 0)
        for key in ("size_id", "color_ids", "condition_id", "material_ids", "country_id", "city_id"):
            self.assertEqual(rule.score(card(**{key: 99}), {}), 0)
        category = compile_rule(BASE + "catalog[]=12")
        self.assertGreater(category.score(card(catalog_id=12), {}), 0)
        self.assertEqual(category.score(card(), {}), 0)

    def test_specific_matches_outrank_generic_words_even_on_sparse_cards(self):
        generic = compile_rule(BASE + "search_text=jacket&catalog[]=12&size_ids[]=3")
        score = generic.score(card(category_ids=[12], size_id=3), {})
        self.assertGreater(score, 0)
        phrase = compile_rule(BASE + "search_text=fur+trim")
        self.assertGreater(phrase.score(card(), {}), score)
        self.assertGreater(phrase.score(card(title="Jacket", description="fur trim"), {}), score)
        brand = compile_rule(BASE + "brand_ids[]=83")
        self.assertGreater(brand.score(card(), {"83": "river island"}), score)
        self.assertGreater(brand.score(card(brand_id=83), {}), score)

    def test_leaf_is_inconclusive_only_with_independent_strong_evidence(self):
        leaf = card(catalog_id=99)
        for query in ("search_text=fur+trim", "brand_ids[]=83"):
            rule = compile_rule(BASE + "catalog[]=12&size_ids[]=3&" + query)
            labels = {"83": "river island"}
            self.assertGreater(rule.score(leaf, labels), 0)
            self.assertEqual(rule.score(card(category_ids=[99], catalog_id=12), labels), 0)
            self.assertEqual(rule.score(card(catalog_id=99, size_id=4), labels), 0)
        self.assertEqual(compile_rule(BASE + "catalog[]=12&search_text=fur").score(leaf, {}), 0)
        self.assertEqual(compile_rule(BASE + "catalog[]=12").score(leaf, {}), 0)

    def test_invalid_input_and_missing_card_data(self):
        for url in (
            None, [], "offline", "https://[bad", BASE.replace(".co.uk", ".fr"),
            BASE.replace(".co.uk", ".co.uk.example.org"), BASE.replace("https:", "http:"),
            BASE + "price_from=20&price_to=2", BASE + "price_to=nan",
            BASE + "brand_ids[]=x", BASE + "currency=EUR", BASE + "size_ids[]=3,a",
        ):
            self.assertIsNone(compile_rule(url))
        rule = compile_rule(BASE + "search_text=fur")
        for item in (None, {}, SimpleNamespace(id=False), SimpleNamespace(raw_data=[])):
            self.assertEqual(rule.score(Card(item), {}), 0)
