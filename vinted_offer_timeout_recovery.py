"""Once-only local recovery of confirmed pre-inquiry browser timeouts.

Legacy 'shape' pauses do not record which stage failed. The operator supplies
only diagnosed job IDs and pause times through the private service setting.
The worker still performs every normal seller, listing and conversation check.
"""

import hashlib
import json
import os
import time
from contextlib import closing

from search_settings import connection
from vinted_accounts import seller_verified_after

VARIABLE = "MSJ_OFFERS_BROWSER_RECOVERY"


def _incidents(raw, now):
    if len(raw) > 512:
        return None
    try:
        pairs = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(pairs, list) or not 1 <= len(pairs) <= 8:
        return None
    for pair in pairs:
        if (not isinstance(pair, list) or len(pair) != 2
                or any(type(n) is not int or not 0 < n < 2**63 for n in pair)
                or not now - 86400 <= pair[1] <= now):
            return None
    if len({job for job, _ in pairs}) != len(pairs) or len({t for _, t in pairs}) != len(pairs):
        return None
    return sorted(pairs, key=lambda pair: pair[1])


def run_once(*, now=None):
    from vinted_offers import LIKE_DELAY, event, history_cutoff, retry_deadline

    raw = os.environ.get(VARIABLE, "")
    if not raw:
        return "not_requested"
    now = time.time() if now is None else now
    pairs = _incidents(raw, now)
    if not pairs:
        return "invalid_request"
    marker = "offer_browser_recovery_" + hashlib.sha256(
        json.dumps(pairs, separators=(",", ":")).encode("ascii")
    ).hexdigest()
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM parameters WHERE key=?", (marker,)).fetchone():
            return "already_applied"
        config = conn.execute("SELECT * FROM vinted_offer_settings WHERE id=1").fetchone()
        if not (config and config["mode"] == "paused" and config["pause_reason"] == "shape"
                and config["account_id"] and retry_deadline(config) <= now
                and seller_verified_after(conn, config["account_id"], 0, now)):
            return "state_changed_or_unverified"
        account = config["account_id"]
        # Every approved incident must match its own pause and prior live
        # control. A later manual pause or change of mode invalidates the batch.
        controls = iter(conn.execute(
            """SELECT id,action,reason,happened,job_id FROM vinted_offer_events
            WHERE action IN ('live','inbox','preview','paused') ORDER BY id DESC"""
        ))
        active_id = None
        for job, expected in reversed(pairs):
            paused = next(controls, None)
            # Redundant saves of the live settings between incidents are safe.
            # No intervening change to another mode can be ignored.
            while active_id is not None and paused and paused["action"] == "live":
                paused = next(controls, None)
            active = next(controls, None)
            if not (paused and active and paused["action"] == "paused" and paused["reason"] == "shape"
                    and paused["job_id"] in (None, job) and active["action"] == "live"
                    and abs(paused["happened"] - expected) <= 2
                    and now - 86400 <= paused["happened"] <= now):
                return "state_changed_or_unverified"
            if active_id is None:
                active_id = active["id"]
        # Older quarantines acknowledged by a live control remain untouched.
        # Any in-flight work or current/unrecorded uncertainty blocks recovery.
        if conn.execute(
            """SELECT 1 FROM vinted_offer_jobs j WHERE account_id=? AND (
            status IN ('checking','sending') OR (status='uncertain' AND COALESCE(
                (SELECT MAX(e.id) FROM vinted_offer_events e
                 WHERE e.job_id=j.id AND e.action='uncertain'), ?
            )>=?)) LIMIT 1""", (account, active_id, active_id)
        ).fetchone():
            return "uncertain_offer"
        cutoff = history_cutoff(dict(config), now)
        # Validate the whole batch before modifying anything.
        for job, expected in pairs:
            if not conn.execute(
                """SELECT 1 FROM vinted_offer_jobs j WHERE id=? AND account_id=?
                AND status='queued' AND reason='shape' AND lease_until<=?
                AND created<=? AND liked_at>=? AND liked_at<=? AND recipient_id<>account_id
                AND conversation_id IS NULL AND transaction_id IS NULL
                AND offer_id IS NULL AND sent_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM vinted_offer_events e
                    WHERE e.job_id=j.id AND e.action IN
                    ('sending','sent','uncertain','opened_on_vinted','browser_retry'))""",
                (job, account, now, expected + 2, cutoff, now - LIKE_DELAY),
            ).fetchone():
                return "queue_changed"
        for job, _ in pairs:
            conn.execute("UPDATE vinted_offer_jobs SET reason='browser_retry',lease_until=0 WHERE id=?", (job,))
            event(conn, "browser_retry", "browser_timeout", job, now)
        conn.execute(
            """UPDATE vinted_offer_settings SET mode='live',pause_reason='',revision=revision+1,
            next_scan=0,scan_page=1,scan_latest=0,scan_watermark=0 WHERE id=1"""
        )
        event(conn, "resumed", "browser_timeout", now=now)
        conn.execute("INSERT INTO parameters(key,value) VALUES (?,?)", (marker, "applied"))
    return "applied"
