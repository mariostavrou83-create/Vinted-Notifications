"""Rank exact saved searches for an earlier fetch. No alert or state changes."""

import re
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlsplit

from search_settings import tokens
from vinted_budget import money


# Outbound catalogue filters and corresponding fields on a listing card.
_FIELDS = {
    "attribute_ids[catalog]": ("category_ids", "catalog_id", "category_id"),
    "attribute_ids[size]": ("size_id",),
    "attribute_ids[color]": ("color_ids", "color_id"),
    "attribute_ids[material]": ("material_ids", "material_id"),
    "attribute_ids[status]": ("condition_id", "status_id"),
    "attribute_ids[video_game_platform]": ("video_game_platform_ids",),
    "country_ids": ("country_id",),
    "city_ids": ("city_id",),
}
# Keep brand and multiword evidence ahead of a single word even when the
# latter happens to have every optional structural field on its card.
STRONG_HINT = 16


def _id(value):
    if type(value) is int:
        return str(value) if 0 < value < 10**20 else ""
    return value if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value) else ""


def _ids(value):
    values = value if isinstance(value, (list, tuple)) else [value]
    parts = frozenset(_id(part.strip()) for v in values for part in str(v).split(","))
    return frozenset() if "" in parts else parts


def _tokens(value):
    return tokens(value[:6000]) if isinstance(value, str) else []


class Card:
    """Parse the shared page once per item, independently of the rule count."""

    def __init__(self, item):
        raw = item if isinstance(item, dict) else getattr(item, "raw_data", None)
        raw = raw if isinstance(raw, dict) else {}
        self.id = int(_id(getattr(item, "id", raw.get("id"))) or 0)
        self.brand_id = _id(getattr(item, "brand_id", raw.get("brand_id")))
        self.label = " ".join(_tokens(getattr(item, "brand_title", raw.get("brand_title"))))
        # Preserve punctuation and ranges. A displayed size is a ranking
        # hint only, never a substitute for a numeric catalogue attribute.
        size = getattr(item, "size_title", raw.get("size_title"))
        self.size_label = (
            " ".join(size.casefold().split()) if isinstance(size, str) and len(size) <= 100 else ""
        )
        brand = frozenset(self.label.split())
        title = _tokens(getattr(item, "title", raw.get("title")))
        description = _tokens(raw.get("description"))
        self.seller_title = " " + " ".join(title) + " "
        self.seller_description = " " + " ".join(description) + " "
        self.title = brand.union(title)
        self.description = brand.union(description)
        self.words = self.title | self.description
        price = raw.get("price")
        if not isinstance(price, dict):
            price = {
                "amount": getattr(item, "price", price),
                "currency_code": getattr(item, "currency", raw.get("currency")),
            }
        self.price = money(price)
        self.leaf_only = raw.get("catalog_id") is not None and raw.get("category_ids") is None
        self.fields = {}
        for key, names in _FIELDS.items():
            ids = set()
            for name in names:
                if raw.get(name) is not None:
                    ids.update(_ids(raw[name]))
                    if name == "category_ids" and ids:
                        break  # The explicit taxonomy takes precedence over a leaf.
            if ids:
                self.fields[key] = ids


@dataclass(frozen=True)
class _Rule:
    host: str
    brands: frozenset[str]
    words: frozenset[str]
    minimum: int
    maximum: int
    filters: tuple
    phrase: str

    def evidence(self, card):
        """Literal matches use the same word boundaries as the seller-text check."""
        if not self.phrase:
            return 0
        if self.phrase in card.seller_title:
            return 2
        if self.phrase in card.seller_description:
            return 1
        return 0

    def score(self, card, labels, size_labels=None):
        """Missing card fields never establish a match. Exact checks decide."""
        if not card.id or not card.price or not self.minimum <= card.price <= self.maximum:
            return 0
        score = 0
        if self.words:
            if self.words <= card.title:
                score = 8
            elif self.words <= card.description:
                score = 5
            else:
                return 0
            if len(self.words) > 1:
                score += STRONG_HINT
        if self.brands:
            if card.brand_id:
                if card.brand_id not in self.brands:
                    return 0
                score += STRONG_HINT + 6
            elif card.label and any(labels.get(b) == card.label for b in self.brands):
                score += STRONG_HINT + 4
            elif not score or (card.label and all(labels.get(b) for b in self.brands)):
                return 0
        for key, allowed in self.filters:
            observed = card.fields.get(key)
            if observed:
                if allowed.isdisjoint(observed):
                    # A lone leaf cannot rule out an ancestor selected in the
                    # search. Only strong independent evidence merits a fetch.
                    if key == "attribute_ids[catalog]" and card.leaf_only and score >= STRONG_HINT:
                        continue
                    return 0
                if key == "attribute_ids[catalog]" or score:
                    score += 1
            elif (key == "attribute_ids[size]" and score and size_labels and card.size_label
                  and any(size_labels.get(size) == card.size_label for size in allowed)):
                score += 2
        return score


def compile_rule(url):
    if not isinstance(url, str) or len(url) > 12000:
        return None
    return _compile(url)


@lru_cache(maxsize=2048)
def _compile(url):
    # The requester imports polling, so defer this import until the first use.
    from pyVintedVN.items.items import Items

    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.netloc not in {"www.vinted.co.uk", "vinted.co.uk"}
            or parts.fragment
            or not re.fullmatch(r"/catalog(?:/[0-9]+(?:-[\w-]+)?)?/?", parts.path)
        ):
            return None
        params = dict(Items._query_parameters(url, 96, 1, None))
    except ValueError:
        return None
    if params.get("currency", "GBP") != "GBP" or "is_for_swap" in params:
        return None
    low = money({"amount": params.get("price_from", 0), "currency_code": "GBP"})
    high = money({"amount": params.get("price_to", 1000000), "currency_code": "GBP"})
    if low is None or high is None or low > high:
        return None
    filters = {key: _ids(params[key]) for key in _FIELDS if key in params}
    brands = _ids(params.get("attribute_ids[brand]"))
    if not all(filters.values()) or ("attribute_ids[brand]" in params and not brands):
        return None
    sequence = _tokens(params.get("search_text"))
    phrase = " " + " ".join(sequence) + " " if sequence else ""
    return _Rule(parts.netloc, brands, frozenset(sequence), low, high, tuple(filters.items()), phrase)
