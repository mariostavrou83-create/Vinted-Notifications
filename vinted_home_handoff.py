"""Short advisory Home handoffs; authenticated and purchase locks stay separate."""

import fcntl
import logging
import os
import re
import time
from pathlib import Path

import db

GRACE_SECONDS = 3.0
logger = logging.getLogger(__name__)


def _path(account_id):
    if not isinstance(account_id, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", account_id):
        raise ValueError("Invalid Home handoff account")
    return Path(db.DB_PATH).resolve().parent / ("vinted-home-handoff-" + account_id + ".lock")


def active(account_id):
    """Observe another process's advisory marker without waiting or creating it."""
    fd = None
    try:
        fd = os.open(_path(account_id), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    except (OSError, ValueError):
        return False  # Advisory failure must never block normal account work.
    finally:
        if fd is not None:
            os.close(fd)


class HomeHandoff:
    """Keep a read/parse/detail handoff across ticks, with no credentials on disk."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.fd = None
        self.account_id = None
        self.until = 0

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
        self.fd = None
        self.account_id = None
        self.until = 0

    def remaining(self):
        remaining = self.until - self.clock() if self.fd is not None else 0
        if remaining <= 0:
            self.close()
            return 0
        return remaining

    def begin(self, account_id):
        if self.remaining() and self.account_id == account_id:
            return  # A repeated Home poll cannot extend the handoff.
        self.close()
        try:
            self.fd = os.open(_path(account_id), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except (OSError, ValueError):
            self.close()
            return
        self.account_id = account_id
        self.until = self.clock() + GRACE_SECONDS

    def __del__(self):
        self.close()


class InquiryGrace:
    """One actual-wait budget per due send slot, including busy/skipped jobs."""

    def __init__(self, clock=time.monotonic, sleep=time.sleep):
        self.clock = clock
        self.sleep = sleep
        self.key = None
        self.waited_seconds = 0.0
        self.wait_started = None

    def select(self, key):
        if key != self.key:
            self.key = key
            self.waited_seconds = 0.0
            self.wait_started = None

    def remaining(self, account_id):
        if self.key is None or self.key[0] != account_id:
            return 0
        elapsed = max(0, self.clock() - self.wait_started) if self.wait_started is not None else 0
        remaining = GRACE_SECONDS - self.waited_seconds - elapsed
        if remaining <= 1e-6:
            return 0
        if not active(account_id):
            return 0
        return remaining

    def wait(self, account_id, checkpoint):
        waited = False
        try:
            checkpoint()  # Owner purchases always take precedence over this grace.
            if not self.remaining(account_id):
                return
            # A scan-only turn may be minutes before the real inquiry. Charge
            # only time yielded here, not unrelated work or idle/busy ticks.
            self.wait_started = self.clock()
            while remaining := self.remaining(account_id):
                waited = True
                self.sleep(min(0.05, remaining))
                checkpoint()
        finally:
            if self.wait_started is not None:
                elapsed = max(0, self.clock() - self.wait_started)
                self.waited_seconds += elapsed
                self.wait_started = None
            else:
                elapsed = 0
            if waited:
                try:
                    logger.info("Vinted offer Home handoff: wait_seconds=%.3f total_wait_seconds=%.3f maximum_seconds=3",
                                elapsed, self.waited_seconds)
                except Exception:
                    pass
