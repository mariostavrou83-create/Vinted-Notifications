"""Estimate publication to Telegram acceptance from an existing listing read.

Only a saved search's detached photo job supplies an outbox receipt. Earlier
candidate reads report age at logging, before a decision to alert. This
observer never fetches a page or contributes data to matching or delivery.
"""

import math
import re
from email.utils import parsedate_to_datetime


def _generation_window(headers, started, received):
    """Bound the origin time, allowing for a cached page and the full transfer."""
    try:
        date = parsedate_to_datetime(headers.get("Date", ""))
        age = headers.get("Age", "0")
        if date.tzinfo is None or not re.fullmatch(r"[0-9]{1,8}", age):
            return None
        generated = date.timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    if not 0 < generated <= received + 5:
        return None
    # As on the Home path, use the older of HTTP Date and the Age-adjusted
    # request start. An integer Age may omit a further fraction of a second.
    reference = min(generated, started - int(age))
    earliest = min(generated, started - int(age) - int("Age" in headers))
    if earliest > 0:
        return earliest, reference, received
    return None


class PublicationTiming:
    def __init__(self, item_id, sent_at=None):
        self.item_id = item_id
        self.sent_at = sent_at
        self.received = None
        self.reason = "page_unavailable"
        self.interval = None

    @classmethod
    def for_alert(cls, row, details):
        # claim() returns the accepted listing's full outbox row for this job.
        if (
            not isinstance(row, dict)
            or row.get("kind") != "photo"
            or row.get("platform") != "vinted"
            or row.get("status") != "sent"
            or not isinstance(row.get("content"), str)
            or row["content"].startswith("🏠")
            or "home_discovery" in details
            or details.get("platform", "vinted") != "vinted"
        ):
            return None
        item_id = str(row.get("item_id"))
        sent = row.get("sent_at")
        if re.fullmatch(r"[0-9]{1,20}", item_id) and type(sent) in (int, float) and 0 < sent < 4102444800:
            return cls(item_id, sent)
        return None

    def observe(self, body, headers, started, received):
        try:
            from vinted_home_feed import _native_attributes, listing_age

            window = _generation_window(headers, started, received)
            if (not window or not 0 < started <= received < math.inf
                    or (self.sent_at is not None and self.sent_at > started)):
                self.reason = "response_time_unverified"
                return
            self.received = received
            measured = received if self.sent_at is None else self.sent_at
            earliest, reference, latest = window
            attrs = _native_attributes(body, self.item_id)
            age = listing_age(body, self.item_id, reference, attrs=attrs)
            if not age.get("verified"):
                self.reason = "upload_age_unverified"
                return
            source = age["evidence"]
            if source == "target_upload_timestamp":
                # The verified epoch is absolute. Undo the parser's reference
                # time, allowing one second for whole-second creation stamps.
                earliest, latest = reference, reference + 1
            low = age["min_age_seconds"] + (measured - latest)
            high = age["max_age_seconds"] + (measured - earliest)
            if high < 0:
                self.reason = "publication_after_acceptance"
                return
            self.interval = (source, max(0, low), high)
        except Exception:  # A measurement failure must never change the gallery.
            self.reason = "parser_error"

    def log_candidate(self, logger, now):
        # A candidate is not a receipt. Only an eventual matching Telegram
        # acceptance log can establish the remaining elapsed time.
        if self.sent_at is not None or not self.interval or not self.received <= now < math.inf:
            return
        source, low, high = self.interval
        elapsed = now - self.received
        logger.info(
            "Saved search candidate timing: item=%s source=%s min_seconds=%.3f max_seconds=%.3f",
            self.item_id, source, low + elapsed, high + elapsed,
        )

    def log(self, logger):
        if self.sent_at is None:
            return
        if self.interval is None:
            logger.info(
                "Saved search publication timing: item=%s source=unavailable reason=%s",
                self.item_id, self.reason,
            )
        else:
            logger.info(
                "Saved search publication timing: item=%s source=%s min_seconds=%.3f max_seconds=%.3f",
                self.item_id, *self.interval,
            )
