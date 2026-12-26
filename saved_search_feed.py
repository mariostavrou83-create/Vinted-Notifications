"""Use shared newest-first pages to prioritise real saved-search checks.

This module has no delivery, database or HTTP access. A card here is only
evidence to move an eligible check earlier. The original query must still
return the listing and pass the usual filtering and freshness checks.
"""

import os
from collections import Counter, deque
from dataclasses import dataclass
from itertools import pairwise
from urllib.parse import urlencode

from logger import get_logger
from saved_search_rules import STRONG_HINT, Card, compile_rule

logger = get_logger(__name__)

PAGE_SIZE = 96
SCREEN_SECONDS = 3.35  # Seven paced slots at two per second, four on warm-up.
HINT_SECONDS = 12
# Reserve time for the confirming catalogue response and the Telegram write.
FRESH_SECONDS = 2.25


def common_page(host, rules, *, wide=False):
    """A superset of every rule. Union values within a filter, never across
    filters. An unconstrained rule means that filter must be left off.
    """
    params = {"order": "newest_first"}
    upper = max(r.maximum for r in rules)
    if upper < 100000000:
        params.update(currency="GBP", price_to=f"{upper / 100:.2f}")
    for field in ("brand", "catalog", "size", "status"):
        key = f"attribute_ids[{field}]"
        rows = [r.brands if field == "brand" else dict(r.filters).get(key) for r in rules]
        if all(rows):
            accepted = set().union(*rows)
            if wide or len(accepted) <= 60:
                params[key] = ",".join(sorted(accepted))
    return f"https://{host}/catalog?" + urlencode(params)


def grouped_pages(host, rules):
    """Keep variants together and spread common brand/category sets over
    at most ten stable, filtered pages. One page uses one existing slot.
    Broad UK pages can turn over completely between provider updates.
    """
    by_brand, by_category = {}, {}
    for q, rule in rules.items():
        if rule.brands:
            by_brand.setdefault(tuple(sorted(rule.brands)), []).append(q)
        else:
            categories = dict(rule.filters).get("attribute_ids[catalog]", ())
            by_category.setdefault(tuple(sorted(categories)), []).append(q)

    pages = {}
    for groups, limit in ((by_brand, 8), (by_category, 2)):
        if not groups:
            continue
        # Split distinct filter sets evenly. Keyword counts do not give
        # individual parents extra frequency or change the resulting URLs.
        buckets = [[] for _ in range(min(limit, len(groups)))]
        for index, key in enumerate(sorted(groups)):
            buckets[index % len(buckets)].extend(groups[key])
        for group in buckets:
            page = common_page(host, [rules[q] for q in group])
            pages.setdefault(page, set()).update(group)
    return pages


def blended_pages(host, rules):
    """Cover each query once. Keep all brand IDs even for large unions.

    The second page is for searches unrestricted by brand. Including them
    in the first would remove its most selective common field. Do not drop
    filters to fit an oversized request. Fall back to smaller scopes instead.
    """
    pages = {}
    for branded in (True, False):
        keys = {q for q, r in rules.items() if bool(r.brands) == branded}
        if not keys:
            continue
        url = common_page(host, [rules[q] for q in keys], wide=True)
        if len(url) > 1800 or not compile_rule(url):
            return {}
        pages.setdefault(url, set()).update(keys)
    return pages


@dataclass(frozen=True)
class Hint:
    at: float
    score: int
    item_id: int
    url: str
    revision: int
    peer: bool = False
    home: bool = False
    evidence: int = 0

    def rank(self, now):
        return (now - self.at <= FRESH_SECONDS, self.evidence, self.score, self.at, self.item_id)


class SavedSearchFeed:
    def __init__(self):
        self.url = None
        self.scopes = {}
        self.rotate = deque()
        self.previous = {}
        self.rules = {}
        self.parents = 0
        self.labels = {}
        self.size_labels = {}
        self.hints = {}
        self.history = deque(maxlen=64)
        self.last_page = None
        self.next_page = 0.0
        self.retry_at = 0.0
        self.last_change = None
        self.stalled = False
        self.fifo_left = 0
        self.fast_confirm = os.environ.get("MSJ_FAST_SAVED_ALERTS") == "1"
        self.opportunity = os.environ.get("MSJ_SEARCH_OPPORTUNITY") == "1"
        self.sprint = self.opportunity and os.environ.get("MSJ_SEARCH_SPRINT") == "1"
        self.five_seconds = False
        self.adaptive = False
        self.paired = False
        self.rise_floor = 0
        self.rise_starts = {}
        self.rises = deque(maxlen=60)
        self.change_times = {}
        self.batch_ids = set()
        self.needs_exact = True
        self.stats = Counter()
        self.intervals = []
        self.gaps = 0
        self.peer_history = deque(maxlen=128)
        self.last_signal = None
        self.signal_intervals = []
        self.config = None
        self.try_blends = os.environ.get("MSJ_SEARCH_BLENDS") == "1"
        self.blended = False
        self.exact_left = 0
        self.cycles = []
        self.home = None
        self.home_retry_at = 0
        self.unsupported = set()

    def configure(self, queries):
        config = {q: (row[0], row[1]) for q, row in queries.items()}
        if config == self.config:
            return
        self.config = config
        rules = {q: compile_rule(row[1]) for q, row in queries.items()}
        hosts = Counter(rule.host for rule in rules.values() if rule)
        host = hosts.most_common(1)[0][0] if hosts else None
        self.rules = {q: r for q, r in rules.items() if r and r.host == host}
        scopes = blended_pages(host, self.rules) if host and self.try_blends else {}
        self.blended = bool(scopes)
        if host and not scopes:
            scopes = grouped_pages(host, self.rules)
        if scopes != self.scopes:
            self.reset()
            self.scopes = scopes
            self.rotate = deque(scopes)
            self.url = self.rotate[0] if scopes else None
            self.labels.clear()
            self.size_labels.clear()
            self.peer_history.clear()
            self.last_signal = None
            self.home = None
            self.retry_at = float("inf") if self.unsupported.intersection(scopes) else 0
            if scopes:
                logger.info(
                    "Saved-search scope: pages=%s grouped_rules=%s with_price=%s "
                    "with_category=%s with_brand=%s with_size=%s",
                    len(scopes), sum(map(len, scopes.values())),
                    sum(r.maximum < 100000000 for r in self.rules.values()),
                    sum("attribute_ids[catalog]" in dict(r.filters) for r in self.rules.values()),
                    sum(bool(r.brands) for r in self.rules.values()),
                    sum("attribute_ids[size]" in dict(r.filters) for r in self.rules.values()),
                )
        self.parents = len({queries[q][0] for q in self.rules})
        self.hints = {q: h for q, h in self.hints.items()
                      if q in self.rules and h.url == queries[q][1]}

    def reset(self):
        self.hints.clear()
        self.adaptive = self.paired = False
        self.rise_floor = 0
        self.rise_starts.clear()
        self.rises.clear()
        self.change_times.clear()
        self.batch_ids.clear()
        self.fifo_left = 0
        self.history.clear()
        self.previous.clear()
        self.last_page = self.last_change = None
        self.stalled = False
        self.gaps = 0
        self.exact_left = 0

    def due(self, now):
        # Budget for the next dispatch and network latency before the
        # five-second deadline. Do not wait out a predicted quiet window.
        previous = self.previous.get(self.url)
        urgent = self.five_seconds and (not previous or now - previous[0] >= 3.25)
        return (bool(self.url) and not self.needs_exact and (self.exact_left == 0 or urgent)
                and now >= max(self.next_page, self.retry_at))

    def start(self, now, rate, *, recovering=False):
        # Count actual exact starts between shared pages, never timer credits.
        self.adaptive = False
        if self.blended:
            if self.opportunity and (recovering or self.stalled):
                # Keep a probe even when the provider returns identical IDs.
                self.exact_left = 3
            elif self.opportunity and rate >= 2:
                times = self.change_times.get(self.url, ())
                # Only predict a quiet interval after two consistent updates
                # on this same page. Keep sampling so a shift is reversible.
                periodic = len(times) == 3 and all(
                    105 <= b - a <= 135 for a, b in pairwise(times)
                )
                if periodic and now - times[-1] < 90:
                    self.exact_left = 3
                    self.stats["quiet"] += 1
                else:
                    # Two scopes alternate with exact checks. A one-scope
                    # installation needs only one shared read in four.
                    self.exact_left = 1 if len(self.scopes) > 1 else 3
                    self.adaptive = self.sprint and rate == 2 and len(self.scopes) == 2
            elif len(self.scopes) == 1:
                self.exact_left = 4
            else:
                self.exact_left = 1 if self.url == next(iter(self.scopes)) else 2
            if self.five_seconds and rate < 2:
                # At one read per second two scopes plus two exact reads
                # fit in four seconds, even during reduced-rate recovery.
                self.exact_left = 1
            interval = 0.0
        else:
            interval = 1.9 if self.gaps >= 2 and rate >= 2 else SCREEN_SECONDS
        self.next_page = now + interval
        self.needs_exact = True
        return (0, self.url), PAGE_SIZE

    def failed(self, now, status, *, transport=False):
        # Stop unsupported queries. Otherwise leave the budget to exact reads
        # for a while. Requester also enforces the shared provider deadline.
        transient = self.five_seconds and (transport or status in (429, 500, 502, 503, 504))
        if transient:
            self.hints.clear()
            self.rises.clear()
            self.rise_starts.clear()
            self.paired = False
        else:
            self.reset()
        self.stats["errors"] += 1
        unsupported = status in (400, 404, 405, 410, 414, 422)
        if self.blended and status in (400, 414, 422):
            # Revert the experiment for this worker, never replay the failed
            # address or work around an access refusal or Retry-After.
            self.unsupported.add(self.url)
            self.try_blends = False
            self.config = None
            self.retry_at = float("inf")
            logger.warning("Combined search unavailable, returning to smaller groups")
            return
        self.retry_at = float("inf") if unsupported else now + (0 if transient else 60)

    def screen(self, page, queries, states, now, *, wall_start=None):
        ids = {int(item.id) for item in page}
        previous = self.last_page
        if previous is not None:
            self.intervals.append(now - previous)
            if now - previous > HINT_SECONDS:
                if self.five_seconds and now - previous < 1200:
                    # The catalogue may move while Retry-After is in effect.
                    # Preserve same-scope IDs to detect the first new batch,
                    # without carrying stale promotion or restart evidence.
                    self.hints.clear()
                    self.rises.clear()
                    self.rise_starts.clear()
                    self.change_times.clear()
                    self.batch_ids.clear()
                    self.fifo_left = 0
                else:
                    self.reset()
        self.last_page = now
        self.stats["pages"] += 1
        self.stats["cards"] += len(ids)
        fresh = ids.difference(*self.history)
        if fresh or self.last_change is None:
            self.last_change = now
            self.stalled = False
        elif now - self.last_change >= 150:
            if not self.stalled:
                self.stats["stalls"] += 1
            if self.opportunity and self.blended:
                # Do not discard the next fresh batch as a new baseline.
                self.stalled = True
            else:
                self.retry_at = now + 120
                self.reset()
                return

        # The initial page and the first after a pause establish a baseline.
        source_url = self.url
        prior = self.previous.get(source_url)
        if self.sprint and self.blended and wall_start is not None:
            # After a long pause, the first exact page for each keyword
            # may still be establishing its own baseline. Remember only
            # IDs that rose beyond every preceding live scope's high mark.
            # The timestamp belongs to the *prior* read, before the rise.
            before = self.rise_starts.get(source_url)
            if (prior and prior[1] and self.rise_floor and before is not None
                    and len(self.rise_starts) == len(self.scopes)
                    and 0 < wall_start - before <= HINT_SECONDS):
                risen = {i for i in fresh if i > self.rise_floor}
                if risen:
                    self.rises.append((source_url, before, risen))
            if ids:
                self.rise_floor = max(self.rise_floor, max(ids))
                self.rise_starts[source_url] = wall_start
        self.previous[source_url] = (now, ids)
        self.rotate.rotate(-1)
        self.url = self.rotate[0]
        if prior is not None:
            self.cycles.append(now - prior[0])
            self.stats["cycle_max"] = max(self.stats["cycle_max"], self.cycles[-1])
        if prior is not None and ids and prior[1] and ids != prior[1]:
            gap = ids.isdisjoint(prior[1])
            self.stats["gaps"] += int(gap)
            self.gaps = min(4, self.gaps + 1) if gap else max(0, self.gaps - 1)
        self.history.append(ids)
        if prior is None:
            return
        if self.opportunity and ids - prior[1]:
            self.change_times.setdefault(source_url, deque(maxlen=3)).append(now)
        unscreened = fresh.difference(*self.peer_history)
        cards = [Card(item) for item in page if int(item.id) in unscreened]
        self.stats["new"] += len(fresh)
        self.stats["changed"] += int(bool(fresh))
        self.stats["brand_ids"] += sum(bool(card.brand_id) for card in cards)
        self._match(cards, queries, states, now, group_url=source_url)
        if self.adaptive and not self.stalled:
            # Borrow just one normal slot to see the other scope sooner
            # when there is no verification waiting. Always follow the pair
            # with an exact read, even if both pages were unchanged.
            if not self.hints and not self.paired:
                self.needs_exact = False
                self.exact_left = 0
                self.paired = True
                self.stats["pairs"] += 1
            elif self.hints:
                # Several simultaneous hits can use consecutive slots.
                # prioritise() still enforces verification and FIFO quotas.
                fresh_ids = {h.item_id for h in self.hints.values()
                             if h.evidence and now - h.at <= FRESH_SECONDS}
                if len(fresh_ids) > 1:
                    self.exact_left = min(3, len(fresh_ids))
                    self.stats["bursts"] += 1

    def mark_rises(self, query_id, url, items, wall_start):
        """Attach recent shared observations only to the exact matching scope."""
        if not self.rises or not items or self.config.get(query_id, (None, None))[1] != url:
            return
        for scope, before, ids in reversed(self.rises):
            if 0 <= wall_start - before <= 30 and query_id in self.scopes[scope]:
                for item in items:
                    if str(item.id).isdigit() and int(item.id) in ids:
                        item.shared_rise_at = before

    def screen_home(self, queries, states, now, wall):
        if not self.url or now < self.home_retry_at:
            return
        try:
            if self.home is None:
                from saved_search_home import HomeHints
                self.home = HomeHints()
            page = self.home.last_page
            cards = self.home.read(wall)
            self.stats["home_pages"] += int(self.home.last_page != page)
            if cards:
                self.stats["home_new"] += len(cards)
                self._match(cards, queries, states, now, home=True, wall=wall)
        except Exception as exc:  # noqa: BLE001
            self.home_retry_at = now + 60
            self.home = None
            logger.warning("Home search hints unavailable (%s)", type(exc).__name__)

    def peers(self, source, url, page, queries, states, now):
        """Share only genuinely new candidates from another exact fetch.

        An initial baseline, edited query or a resurfaced listing cannot
        promote dozens of searches. Keep the broad feed's clock independent.
        """
        state = states.get(source)
        if (not page or source not in self.rules or not state or not state["primed"]
                or state["url"] != url or queries[source][1] != url):
            return
        ids = {int(item.id) for item in page if int(item.id) > state["max_item_id"]}
        fresh = ids.difference(*self.peer_history, *self.history)
        if not fresh:
            return
        self.peer_history.append(fresh)
        cards = [Card(item) for item in page if int(item.id) in fresh]
        self.stats["peer_new"] += len(fresh)
        self._match(cards, queries, states, now, source_url=url)

    def _match(self, cards, queries, states, now, source_url=None, group_url=None, home=False, wall=None):
        origin = compile_rule(group_url or source_url)
        if cards:
            if self.last_signal is not None:
                self.signal_intervals.append(now - self.last_signal)
            self.last_signal = now
        for q, rule in self.rules.items():
            state = states.get(q)
            if not state or not state["primed"] or state["url"] != queries[q][1]:
                continue
            if state["url"] == source_url:
                continue
            if cards:
                self.stats["checks"] += 1
            # The grouped API response can prove a negative even when cards
            # expose a human-readable brand but omit the numeric brand ID.
            if origin and origin.brands and rule.brands and origin.brands.isdisjoint(rule.brands):
                continue
            best = self.hints.get(q)
            if best and not self.current(best, state, now):
                self.hints.pop(q)
                best = None
            for card in cards:
                if card.id <= state["max_item_id"]:
                    continue
                score = rule.score(card, self.labels, self.size_labels if self.sprint else None)
                if score and group_url and q in self.scopes[group_url]:
                    score += 3
                if not score:
                    continue
                at = now
                if self.opportunity and wall is not None:
                    at -= max(0.0, wall - getattr(card, "first_seen_at", wall))
                hint = Hint(at, score, card.id, state["url"], state["revision"],
                            peer=bool(source_url), home=home,
                            evidence=rule.evidence(card) if self.opportunity else 0)
                if best and best.item_id == hint.item_id:
                    continue  # Never reset the clock for a second sighting.
                if not best or (hint.rank(now) > best.rank(now) if self.opportunity
                                else (score, card.id) > (best.score, best.item_id)):
                    best = hint
                    self.hints[q] = best
                    self.stats["hints"] += 1

    def lifetime(self, hint):
        # A single catalogue update can expose dozens of hits. Keep its
        # literal matches behind newer evidence between normal FIFO turns.
        # These timestamps influence scheduling only, never listing age.
        if self.sprint and hint.evidence and not hint.peer and not hint.home:
            return 60
        return HINT_SECONDS

    def current(self, hint, state, now):
        return (
            state and state["primed"] and state["url"] == hint.url
            and state["revision"] == hint.revision and hint.item_id > state["max_item_id"]
            and now - hint.at <= self.lifetime(hint)
        )

    def prioritise(self, eligible, queries, states, failures, now, *, urgent_only=False, rapid=False):
        # A provider update often contains multiple new listings at once.
        # Up to three different strong candidates may take consecutive *existing*
        # slots, then repay one ordinary read for a literal match at full speed,
        # two otherwise. This function never sends or retries a request.
        if not self.fifo_left:
            self.batch_ids.clear()
        if self.fifo_left and (
            not self.fast_confirm or len(self.batch_ids) >= 3 or not self.hints
        ):
            if not urgent_only:
                self.fifo_left -= 1
            return False
        if not self.hints:
            return False
        candidates = []
        for index, (_, _, q) in enumerate(eligible):
            hint = self.hints.get(q)
            if not hint:
                continue
            if (q not in self.rules or failures.get(q) or queries[q][1] != hint.url
                    or not self.current(hint, states.get(q), now)):
                del self.hints[q]
                continue
            if urgent_only and (not hint.evidence or now - hint.at > FRESH_SECONDS):
                continue
            if self.fifo_left and ((hint.score < STRONG_HINT and not hint.evidence)
                                   or hint.item_id in self.batch_ids or now - hint.at > 2.5):
                continue
            key = (tuple(-x for x in hint.rank(now)) if self.opportunity
                   else (-hint.score, hint.at))
            candidates.append((key, index))
        if candidates:
            index = min(candidates)[1]
            if index:
                eligible.insert(0, eligible.pop(index))
                winner = self.hints[eligible[0][2]]
                self.batch_ids.add(winner.item_id)
                self.fifo_left += 1 if rapid and winner.evidence else 2
                self.stats["promoted"] += 1
                return True
            if self.fifo_left:
                self.fifo_left -= 1
            return True
        if not urgent_only:
            self.fifo_left = max(0, self.fifo_left - 1)
        return False

    def dispatched(self, group, now):
        self.paired = False
        hints = [self.hints.pop(q) for q in group if q in self.hints]
        self.needs_exact = False
        self.exact_left = max(0, self.exact_left - 1)
        return [h for h in hints if now - h.at <= self.lifetime(h)]

    def observe(self, query_id, url, page, hints, now):
        if hints:
            ids = set(page.catalogue_ids) if hasattr(page, "catalogue_ids") else {
                str(item.id) for item in page
            }
            for hint in hints:
                self.stats["verified"] += 1
                if str(hint.item_id) in ids:
                    logger.info(
                        "Saved search verification timing: item=%s source=%s seen_to_verified=%.3f",
                        hint.item_id, "home" if hint.home else "peer" if hint.peer else "shared",
                        max(0.0, now - hint.at),
                    )
                    self.stats["confirmed"] += 1
                    self.stats["within3"] += int(now - hint.at <= 3)
                    self.stats["within5"] += int(now - hint.at <= 5)
                    self.stats["peer_confirmed"] += int(hint.peer)
                    self.stats["home_confirmed"] += int(hint.home)
        rule = compile_rule(url) if query_id in self.rules else None
        if not rule:
            return
        brand = next(iter(rule.brands)) if len(rule.brands) == 1 else None
        sizes = dict(rule.filters).get("attribute_ids[size]", ()) if self.sprint else ()
        size = next(iter(sizes)) if len(sizes) == 1 else None
        learn_brand = brand and brand not in self.labels
        learn_size = size and size not in self.size_labels and self.config[query_id][1] == url
        if not (learn_brand or learn_size):
            return
        # Some markets provide display labels but no IDs. Learn each field
        # independently, only from an exact query constraining it to one ID.
        examples = page
        if len(page) < 2 and getattr(page, "catalogue_page", None) is not None:
            examples = page.catalogue_page.complete()
        cards = [Card(item) for item in examples[:12]]
        if learn_size:
            sized = [card for card in cards if card.id and card.size_label]
            if (len({card.id for card in sized}) >= 2
                    and len({card.size_label for card in sized}) == 1
                    and all(card.fields.get("attribute_ids[size]", sizes) == sizes for card in sized)):
                self.size_labels[size] = sized[0].size_label
        if learn_brand:
            labels = Counter(card.label for card in cards if card.label)
            if labels:
                label, count = labels.most_common(1)[0]
                if count >= 2 and count * 2 > sum(labels.values()):
                    self.labels[brand] = label

    def report(self, total, now):
        s = self.stats
        if self.five_seconds:
            refreshed = set().union(*(self.scopes[url] for url, (t, _) in self.previous.items()
                                      if now - t <= 5))
            logger.info(
                "Five-second shared coverage: rules=%s/%s parents=%s/%s late_cycles=%s/%s",
                len(refreshed), total, len({self.config[q][0] for q in refreshed}),
                self.parents, sum(c > 5 for c in self.cycles), len(self.cycles),
            )
        logger.info(
            "Fast saved searches: rules=%s/%s parents=%s keywords=%s labels=%s "
            "pages=%s changed=%s cards=%s new=%s brand_ids=%s checks=%s "
            "intervals=%s mean=%.3fs max=%.3fs over_5s=%s gaps=%s stalls=%s "
            "hints=%s promoted=%s verified=%s confirmed=%s within_5s=%s errors=%s "
            "peer_new=%s peer_confirmed=%s fresh_gap_max=%.2fs last_new=%.2fs groups=%s "
            "cycle_max=%.3fs cycles=%s cycle_mean=%.3fs over_3s=%s within_3s=%s "
            "home_pages=%s home_new=%s home_confirmed=%s early=%s quiet=%s recovery_pages=%s "
            "sprint=%s pairs=%s bursts=%s sizes=%s",
            len(self.rules), total, self.parents, sum(bool(r.words) for r in self.rules.values()),
            len(self.labels), s["pages"], s["changed"], s["cards"], s["new"],
            s["brand_ids"], s["checks"], len(self.intervals),
            sum(self.intervals) / max(1, len(self.intervals)), max(self.intervals, default=0),
            sum(i > 5 for i in self.intervals), s["gaps"], s["stalls"],
            s["hints"], s["promoted"], s["verified"], s["confirmed"], s["within5"], s["errors"],
            s["peer_new"], s["peer_confirmed"], max(self.signal_intervals, default=0),
            now - self.last_signal if self.last_signal is not None else -1, len(self.scopes),
            s["cycle_max"], len(self.cycles), sum(self.cycles) / max(1, len(self.cycles)),
            sum(c > 3 for c in self.cycles), s["within3"], s["home_pages"],
            s["home_new"], s["home_confirmed"],
            s["early"], s["quiet"], s["recovery_pages"],
            int(self.sprint), s["pairs"], s["bursts"], len(self.size_labels),
        )
        self.cycles.clear()
        self.intervals.clear()
        self.signal_intervals.clear()
        self.stats.clear()
