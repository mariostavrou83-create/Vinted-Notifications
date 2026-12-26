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
    """One fixed grace deadline per due send slot, including busy/skipped jobs."""

    def __init__(self, clock=time.monotonic, sleep=time.sleep):
        self.clock = clock
        self.sleep = sleep
        self.key = None
        self.until = None
        self.logged = False

    def select(self, key):
        if key != self.key:
            self.key, self.until = key, None
            self.logged = False

    def remaining(self, account_id):
        if self.key is None or self.key[0] != account_id:
            return 0
        now = self.clock()
        if self.until is not None and now >= self.until:
            return 0
        if not active(account_id):
            return 0
        if self.until is None:
            self.until = now + GRACE_SECONDS
        return max(0, self.until - now)

    def wait(self, account_id, checkpoint):
        started, waited = self.clock(), False
        try:
            checkpoint()  # Owner purchases always take precedence over this grace.
            while remaining := self.remaining(account_id):
                waited = True
                self.sleep(min(0.05, remaining))
                checkpoint()
        finally:
            if waited and not self.logged:
                self.logged = True
                try:
                    logger.info("Vinted offer Home handoff: wait_seconds=%.3f maximum_seconds=3",
                                self.clock() - started)
                except Exception:
                    pass
