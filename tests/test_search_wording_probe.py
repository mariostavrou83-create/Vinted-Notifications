"""The wording probe is opt-in, bounded, paced and never blocks startup."""

import json
import os
import unittest
from unittest.mock import Mock, patch

import search_wording_probe as probe
from search_proxy_routes import ENVIRONMENT_KEY

ROUTES = json.dumps([{"name": n, "proxy": f"http://u:secret@{n}.example:80", "searches": "assign-once"}
                     for n in ("one", "two")])


class ProbeTests(unittest.TestCase):
    def run_probe(self, value, clients):
        env = {probe.SETTING: value, ENVIRONMENT_KEY: ROUTES}
        with patch.dict(os.environ, env), patch.object(probe, "_items") as items:
            items.return_value = [{"id": 90_000_000, "title": "Babydoll top"}, {"id": 89_000_000, "title": "Shirt"},
                                  {"id": 70_000_000, "title": "Old babydoll"}]
            probe.startup(client_factory=clients, sleep=lambda _: None)
            return items.call_args_list

    def test_counts_only_and_no_credentials(self):
        clients = Mock()
        with self.assertLogs(probe.logger, "INFO") as logs:
            calls = self.run_probe(json.dumps([["1,2", "12", "10", "babydoll"], ["1", "", "", ""]]), clients)
        self.assertEqual((len(calls), clients.call_count, clients.return_value.close.call_count), (2, 2, 2))
        text = " ".join(logs.output)
        self.assertIn('["1,2", "12", "10", "babydoll", 3, 2, 2, 1]', text)
        self.assertNotIn("secret", text)
        self.assertNotIn("Shirt", text)

    def test_off_invalid_or_failing_probe_never_raises(self):
        clients = Mock()
        self.assertEqual(self.run_probe("", clients), [])
        for bad in ("x", "[]", json.dumps([["1"]]), json.dumps([["1", "", "", "x"]] * 31)):
            with self.assertLogs(probe.logger, "WARNING"):
                self.assertEqual(self.run_probe(bad, clients), [])
        clients.assert_not_called()
        with self.assertLogs(probe.logger, "WARNING") as logs:
            self.run_probe(json.dumps([["1", "", "", "x"]]), Mock(side_effect=ValueError("secret")))
        self.assertNotIn("secret", " ".join(logs.output))


if __name__ == "__main__":
    unittest.main()
