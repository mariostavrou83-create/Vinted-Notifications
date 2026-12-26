"""One-second polling of legacy URLs, including recovery from a shared 429."""

import os
import unittest
from collections import defaultdict
from concurrent.futures import Future
from queue import Queue
from unittest.mock import Mock, patch

import requests

import polling
import resource_controls
from test_search_controls import DatabaseFixture


class FastestIndividualTests(DatabaseFixture, unittest.TestCase):
    def test_44_legacy_urls_resume_at_full_speed_after_one_minute(self):
        self.enterContext(patch.dict(os.environ, MSJ_INDIVIDUAL_SEARCHES="1"))
        resource_controls.save_rate("0", interval=1)
        budget = polling.RequestBudget()
        now = 100.0
        deadline = None
        pending = {}
        before, after = defaultdict(list), defaultdict(list)

        def submit(fetch, query, count):
            key, url, _, _ = query
            self.assertIn("search_text=", url)
            self.assertNotIn(key, pending)
            self.assertEqual(budget.remaining(), 0)
            (after if deadline else before)[key].append(now)
            future = Future()
            pending[key] = (now, future)
            return future

        def sleep(delay):
            nonlocal now, deadline
            now += delay
            if now >= 168:
                raise StopIteration
            for key, (started, future) in list(pending.items()):
                if now - started < 0.08:
                    continue
                del pending[key]
                if not deadline and now >= 103.5:
                    budget.pause(60, rate_limited=True)
                    deadline = now + 60
                    response = requests.Response()
                    response.status_code = 429
                    future.set_exception(requests.HTTPError(response=response))
                else:
                    budget.server_success(started)
                    future.set_result(polling.FetchedPage([], started, now))

        self.enterContext(patch.object(polling, "budget", budget))
        self.enterContext(patch.object(polling.time, "monotonic", lambda: now))
        self.enterContext(patch.object(polling.time, "time", lambda: 1700000000 + now))
        self.enterContext(patch.object(polling.time, "sleep", sleep))
        self.enterContext(patch.object(polling, "ThreadPoolExecutor", return_value=Mock(submit=submit)))
        worker = polling.Poller(Queue())
        with self.assertRaises(StopIteration):
            worker.run()
        self.assertEqual(worker.coalesced, 0)
        self.assertIsNotNone(deadline)
        for phase in (before, after):
            self.assertEqual(set(phase), set(range(1, 45)))
            for times in phase.values():
                self.assertGreaterEqual(len(times), 3)
                self.assertAlmostEqual(times[2] - times[1], 1, delta=0.025)
        self.assertAlmostEqual(min(times[0] for times in after.values()), deadline, delta=0.001)
