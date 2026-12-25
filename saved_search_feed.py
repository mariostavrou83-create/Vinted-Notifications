"""Use a single newest-first page to prioritise real saved-search checks.

This module has no delivery, database or HTTP access. A card here is only
evidence to move an eligible check earlier. The original query must still
return the listing and pass the usual filtering and freshness checks.
"""

from collections import Counter, deque
from dataclasses import dataclass

from logger import get_logger
from saved_search_rules import Card, compile_rule

logger = get_logger(__name__)

PAGE_SIZE = 96
SCREEN_SECONDS = 3.35  # Seven paced slots at two per second, four on warm-up.
HINT_SECONDS = 12


@dataclass(frozen=True)
class Hint:
    at: float
    score: int
    item_id: int
    url: str
    revision: int


class SavedSearchFeed:
    def __init__(self):
        self.url = None
        self.rules = {}
        self.parents = 0
        self.labels = {}
        self.hints = {}
        self.history = deque(maxlen=32)
        self.last_page = None
        self.next_page = 0.0
        self.retry_at = 0.0
        self.last_change = None
        self.fifo_left = 0
        self.needs_exact = True
        self.stats = Counter()
        self.intervals = []
        self.gaps = 0

    def configure(self, queries):
        rules = {q: compile_rule(row[1]) for q, row in queries.items()}
        hosts = Counter(rule.host for rule in rules.values() if rule)
        host = hosts.most_common(1)[0][0] if hosts else None
        url = f"https://{host}/catalog?order=newest_first" if host else None
        if url != self.url:
            self.reset()
            self.labels.clear()
            self.url = url
        self.rules = {q: r for q, r in rules.items() if r and r.host == host}
        self.parents = len({queries[q][0] for q in self.rules})
        self.hints = {q: h for q, h in self.hints.items()
                      if q in self.rules and h.url == queries[q][1]}

    def reset(self):
        self.hints.clear()
        self.history.clear()
        self.last_page = self.last_change = None
        self.gaps = 0

    def due(self, now):
        return bool(self.url) and not self.needs_exact and now >= max(self.next_page, self.retry_at)

    def start(self, now, rate):
        # When consecutive pages repeatedly fail to overlap, sample more
        # frequently within the same budget. Leave at least three exact slots.
        interval = 1.9 if self.gaps >= 2 and rate >= 2 else SCREEN_SECONDS
        self.next_page = now + interval
        self.needs_exact = True
        return (0, self.url), PAGE_SIZE

    def failed(self, now, status):
        # Stop unsupported queries. Otherwise leave the budget to exact reads
        # for a while. Requester also enforces the shared provider deadline.
        self.reset()
        self.stats["errors"] += 1
        unsupported = status in (400, 404, 405, 410, 422)
        self.retry_at = float("inf") if unsupported else now + 60

    def screen(self, page, queries, states, now):
        ids = {int(item.id) for item in page}
        previous = self.last_page
        if previous is not None:
            self.intervals.append(now - previous)
            if now - previous > HINT_SECONDS:
                self.reset()
        self.last_page = now
        self.stats["pages"] += 1
        self.stats["cards"] += len(ids)
        fresh = ids.difference(*self.history)
        if fresh or self.last_change is None:
            self.last_change = now
        elif now - self.last_change >= 120:
            # An empty or frozen feed is wasting checks. Probe again later.
            self.retry_at = now + 120
            self.stats["stalls"] += 1
            self.reset()
            return

        # The initial page and the first after a pause establish a baseline.
        baseline = not self.history
        if not baseline and ids and self.history[-1]:
            gap = ids.isdisjoint(self.history[-1])
            self.stats["gaps"] += int(gap)
            self.gaps = min(4, self.gaps + 1) if gap else max(0, self.gaps - 1)
        self.history.append(ids)
        if baseline:
            return
        cards = [Card(item) for item in page if int(item.id) in fresh]
        self.stats["new"] += len(fresh)
        self.stats["changed"] += int(bool(fresh))
        self.stats["brand_ids"] += sum(bool(card.brand_id) for card in cards)
        for q, rule in self.rules.items():
            state = states.get(q)
            if not state or not state["primed"] or state["url"] != queries[q][1]:
                continue
            self.stats["checks"] += 1
            best = self.hints.get(q)
            if best and not self.current(best, state, now):
                self.hints.pop(q)
                best = None
            for card in cards:
                if card.id <= state["max_item_id"]:
                    continue
                score = rule.score(card, self.labels)
                if score and (not best or (score, card.id) > (best.score, best.item_id)):
                    best = Hint(now, score, card.id, state["url"], state["revision"])
                    self.hints[q] = best
                    self.stats["hints"] += 1

    @staticmethod
    def current(hint, state, now):
        return (
            state and state["primed"] and state["url"] == hint.url
            and state["revision"] == hint.revision and hint.item_id > state["max_item_id"]
            and now - hint.at <= HINT_SECONDS
        )

    def prioritise(self, eligible, queries, states, failures, now):
        # At least two ordinary reads per priority read, even during a flood.
        if self.fifo_left:
            self.fifo_left -= 1
            return
        if not self.hints:
            return
        candidates = []
        for index, (_, _, q) in enumerate(eligible):
            hint = self.hints.get(q)
            if not hint:
                continue
            if (q not in self.rules or failures.get(q) or queries[q][1] != hint.url
                    or not self.current(hint, states.get(q), now)):
                del self.hints[q]
                continue
            candidates.append((-hint.score, hint.at, index))
        if candidates:
            index = min(candidates)[2]
            if index:
                eligible.insert(0, eligible.pop(index))
                self.fifo_left = 2
                self.stats["promoted"] += 1

    def dispatched(self, group, now):
        hints = [self.hints.pop(q) for q in group if q in self.hints]
        self.needs_exact = False
        return [h for h in hints if now - h.at <= HINT_SECONDS]

    def observe(self, query_id, url, page, hints, now):
        if hints:
            ids = set(page.catalogue_ids) if hasattr(page, "catalogue_ids") else {
                str(item.id) for item in page
            }
            for hint in hints:
                self.stats["verified"] += 1
                if str(hint.item_id) in ids:
                    self.stats["confirmed"] += 1
                    self.stats["within5"] += int(now - hint.at <= 5)
        rule = compile_rule(url) if query_id in self.rules else None
        if not rule or len(rule.brands) != 1:
            return
        brand = next(iter(rule.brands))
        if brand in self.labels:
            return
        # Some markets provide a display label but no ID. Learn it only from
        # consistent examples returned by a single-brand exact query.
        examples = page
        if len(page) < 2 and getattr(page, "catalogue_page", None) is not None:
            examples = page.catalogue_page.complete()
        labels = Counter(filter(None, (Card(item).label for item in examples[:12])))
        if labels:
            label, count = labels.most_common(1)[0]
            if count >= 2 and count * 2 > sum(labels.values()):
                self.labels[brand] = label

    def report(self, total):
        s = self.stats
        logger.info(
            "Fast saved searches: rules=%s/%s parents=%s keywords=%s labels=%s "
            "pages=%s changed=%s cards=%s new=%s brand_ids=%s checks=%s "
            "intervals=%s mean=%.3fs max=%.3fs over_5s=%s gaps=%s stalls=%s "
            "hints=%s promoted=%s verified=%s confirmed=%s within_5s=%s errors=%s",
            len(self.rules), total, self.parents, sum(bool(r.words) for r in self.rules.values()),
            len(self.labels), s["pages"], s["changed"], s["cards"], s["new"],
            s["brand_ids"], s["checks"], len(self.intervals),
            sum(self.intervals) / max(1, len(self.intervals)), max(self.intervals, default=0),
            sum(i > 5 for i in self.intervals), s["gaps"], s["stalls"],
            s["hints"], s["promoted"], s["verified"], s["confirmed"], s["within5"], s["errors"],
        )
        self.intervals.clear()
        self.stats.clear()
