"""Offline diagnostic tests: every HTTP call uses MockTransport."""
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import socket
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import httpx
import two_proxy_diagnostic as trial


def config(**overrides):
    value = {"routes": [{"proxy": f"http://private-user:private-password@proxy{route}.invalid:8080",
                         "searches": [{"id": route*40+n+1,
                                       "url": f"https://www.vinted.co.uk/catalog?search_text=term{route*40+n}&order=newest_first"}
                                      for n in range(40)]} for route in range(2)],
             "verify_exit_ips": False, "duration_seconds": 1, "max_requests": 100}
    value.update(overrides)
    return trial.parse_configuration(value)


class Fixtures:
    def __init__(self, catalogue=None, handshake=None, latency=0):
        self.calls, self.clients = [], []
        self.catalogue, self.handshake, self.latency = catalogue, handshake, latency

    def factory(self, route):
        async def respond(request):
            self.calls.append((route.name, request.method, str(request.url), dict(request.headers)))
            if self.latency:
                await asyncio.sleep(self.latency)
            if str(request.url) == trial.IP_CHECK:
                return httpx.Response(200, text="1.1.1.1" if route.name == "route-1" else "8.8.8.8")
            if request.method == "HEAD":
                if self.handshake:
                    custom = self.handshake(route.name)
                    if custom is not None:
                        return custom
                return httpx.Response(200, headers={"Set-Cookie": "access_token_web=anonymous-secret; Path=/; Secure"})
            if self.catalogue:
                custom = self.catalogue(route.name, request)
                if custom is not None:
                    return custom
            return httpx.Response(200, json={"items": []})
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=False, trust_env=False)
        self.clients.append(client)
        return client


class PureTests(unittest.TestCase):
    def test_retry_floor_and_long_numeric_or_http_date(self):
        now = 1700000000
        self.assertEqual(trial.retry_delay("1", now), 60)
        self.assertEqual(trial.retry_delay("0", now), 60)
        self.assertEqual(trial.retry_delay("120", now), 120)
        value = datetime.fromtimestamp(now+180, timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        self.assertEqual(trial.retry_delay(value, now), 180)
        for value in (None, "nan", "inf", "-1", "invalid"):
            self.assertEqual(trial.retry_delay(value, now), 60)

    def test_configuration_secret_redaction_and_uniqueness(self):
        valid = config()
        self.assertNotIn("private-password", repr(valid))
        for raw in ('private-password', '{}', '{"routes":[]}'):
            with self.assertRaises(trial.ConfigurationError) as caught:
                trial.parse_configuration(raw)
            self.assertNotIn("private-password", str(caught.exception))
        self.assertEqual(len(valid.routes[0].searches), 40)

    def test_mapping_preserves_existing_filter_semantics(self):
        params = trial.catalogue_parameters("https://www.vinted.co.uk/catalog?brand_ids[]=3&attribute_ids[brand]=4,3&size_ids[]=8&price_to=12&search_text=foo&order=newest_first")
        self.assertEqual(params["attribute_ids[brand]"], "3,4")
        self.assertEqual(params["attribute_ids[size]"], "8")
        self.assertEqual(params["per_page"], 20)
        self.assertEqual(params["search_text"], "foo")

    def test_explicit_shared_or_challenge_restrictions(self):
        self.assertEqual(trial.restriction_reason(429, {}, b'{"scope":"global"}'), "shared_restriction")
        self.assertEqual(trial.restriction_reason(429, {}, b'{"error":{"scope":"account"}}'), "shared_restriction")
        self.assertEqual(trial.restriction_reason(200, {}, b'{"message_code":"captcha_required"}'), "challenge_or_account_restriction")
        self.assertIsNone(trial.restriction_reason(200, {}, b'{"message_code":[]}'))


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.guard = patch.object(socket.socket, "connect", side_effect=AssertionError("Real network forbidden"))
        self.guard.start()

    async def asyncTearDown(self):
        self.guard.stop()

    async def test_preflight_checks_both_exits_before_guest_requests_and_redacts(self):
        fixture = Fixtures()
        runner = trial.Diagnostic(config(verify_exit_ips=True), client_factory=fixture.factory)
        report = await runner.run(preflight=True)
        self.assertEqual([c[2] for c in fixture.calls[:2]], [trial.IP_CHECK, trial.IP_CHECK])
        self.assertEqual(report["stop_reason"], "preflight_complete")
        self.assertEqual(report["requests_started"], 6)
        self.assertEqual(report["exit_ip_evidence"], "two_distinct_exit_ips_observed")
        self.assertFalse(report["independent_limits_proven"])
        for secret in ("private-password", "private-user", "anonymous-secret", "proxy0.invalid", "1.1.1.1"):
            self.assertNotIn(secret, json.dumps(report))
        self.assertTrue(all(client.is_closed for client in fixture.clients))
        self.assertNotIn("authorization", fixture.calls[0][3])

    async def test_concurrent_handshake_refusals_stop_before_catalogue(self):
        fixture = Fixtures(handshake=lambda name: httpx.Response(403), latency=0.01)
        report = await trial.Diagnostic(config(), client_factory=fixture.factory).run()
        self.assertEqual(report["stop_reason"], "access_refused")
        self.assertEqual(len(fixture.calls), 2)
        self.assertTrue(all(call[1] == "HEAD" for call in fixture.calls))

    async def test_inflight_second_handshake_finishes_after_first_refusal(self):
        seen, clients = [], []
        both_started = asyncio.Event()
        def factory(route):
            async def respond(request):
                seen.append((route.name, request.method))
                if len(seen) == 2:
                    both_started.set()
                await both_started.wait()
                if route.name == "route-1":
                    return httpx.Response(403)
                await asyncio.sleep(0.01)
                return httpx.Response(200, headers={"Set-Cookie":"access_token_web=guest; Path=/; Secure"})
            client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            clients.append(client)
            return client
        report = await trial.Diagnostic(config(), client_factory=factory).run()
        self.assertEqual(report["stop_reason"], "access_refused")
        self.assertEqual(seen, [("route-1", "HEAD"), ("route-2", "HEAD")])
        self.assertEqual(report["routes"][0]["statuses"], {"403":1})
        self.assertEqual(report["routes"][1]["statuses"], {"200":1})
        self.assertTrue(all(client.is_closed for client in clients))

    async def test_catalogue_403_stops_all_without_replacement(self):
        fixture = Fixtures(catalogue=lambda name, request: httpx.Response(403) if name == "route-1" else None)
        report = await trial.Diagnostic(config(), client_factory=fixture.factory).run()
        self.assertEqual(report["stop_reason"], "access_refused")
        self.assertEqual(sum(c[1] == "GET" for c in fixture.calls), 1)
        self.assertEqual(len(fixture.clients), 2)

    async def test_429_uses_same_route_and_honours_long_wait(self):
        fixture = Fixtures(catalogue=lambda name, request: httpx.Response(429, headers={"Retry-After": "120"}) if name == "route-1" else None)
        now = [100.0]
        runner = trial.Diagnostic(config(), client_factory=fixture.factory, clock=lambda: now[0])
        runner.started, runner.deadline = 100, 400
        for state in runner.states:
            state.client = fixture.factory(state.route)
            state.token = "guest"
        try:
            first, second = runner.states
            await runner._search(first, first.route.searches[0])
            self.assertEqual(first.cooldown_until, 220)
            await runner._search(first, first.route.searches[1])
            self.assertEqual(len(fixture.calls), 1)
            await runner._search(second, second.route.searches[0])
            self.assertEqual(second.successes, 1)
            self.assertEqual([c[0] for c in fixture.calls], ["route-1", "route-2"])
            self.assertNotIn("term0", fixture.calls[1][2])
            now[0] = 219.99
            await runner._search(first, first.route.searches[2])
            self.assertEqual(len(fixture.calls), 2)
            now[0] = 220
            await runner._search(first, first.route.searches[1])
            self.assertEqual(fixture.calls[-1][0], "route-1")
            self.assertEqual(first.cooldown_until, 340)
        finally:
            for client in fixture.clients:
                await client.aclose()

    async def test_bad_preflight_does_not_start_load_test(self):
        fixture = Fixtures(catalogue=lambda name, request: httpx.Response(429))
        report = await trial.Diagnostic(config(), client_factory=fixture.factory).run(preflight=True)
        self.assertEqual(report["stop_reason"], "preflight_not_healthy")
        self.assertEqual(sum(c[1] == "GET" for c in fixture.calls), 2)

    async def test_deadline_cancels_bounded_work(self):
        fixture = Fixtures()
        start = time.monotonic()
        report = await trial.Diagnostic(config(), client_factory=fixture.factory).run()
        self.assertEqual(report["stop_reason"], "deadline")
        self.assertLess(time.monotonic() - start, 1.4)
        self.assertLessEqual(report["requests_started"], 22)
        for state in report["routes"]:
            ids = [entry["search_id"] for entry in state["observations"] if entry["phase"] == "catalogue"]
            self.assertEqual(len(ids), len(set(ids)))

    async def test_headers_apply_hold_before_slow_body_is_read(self):
        gate = asyncio.Event()
        class DelayedBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                await gate.wait()
                yield b'{"message_code":"rate_limited"}'
        async def respond(request):
            return httpx.Response(429, headers={"Retry-After": "180"}, stream=DelayedBody())
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        runner = trial.Diagnostic(config(), clock=lambda:100)
        runner.started, runner.deadline = 100, 400
        state = runner.states[0]
        state.client, state.token = client, "guest"
        task = asyncio.create_task(runner._search(state, state.route.searches[0]))
        try:
            await asyncio.sleep(0.01)
            self.assertEqual(state.cooldown_until, 280)
            self.assertFalse(task.done())
            gate.set()
            await task
        finally:
            gate.set()
            task.cancel()
            await client.aclose()

    async def test_403_headers_stop_without_consuming_body(self):
        class ForbiddenBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                raise AssertionError("403 body must not be read")
                yield b""
        client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(403, stream=ForbiddenBody())))
        runner = trial.Diagnostic(config(), clock=lambda:100)
        runner.started, runner.deadline = 100, 400
        state = runner.states[0]
        state.client, state.token = client, "guest"
        try:
            await runner._search(state, state.route.searches[0])
            self.assertEqual(runner.stop_reason, "access_refused")
            self.assertEqual(state.statuses["403"], 1)
        finally:
            await client.aclose()

    async def test_total_response_byte_cap_stops_all(self):
        fixture = Fixtures(catalogue=lambda name, request: httpx.Response(200, json={"items": [], "padding":"x"*100}))
        with patch.object(trial, "MAX_TOTAL_BYTES", 64):
            report = await trial.Diagnostic(config(), client_factory=fixture.factory).run()
        self.assertEqual(report["stop_reason"], "response_byte_cap")
        self.assertGreaterEqual(report["total_decoded_response_bytes"], 64)
        self.assertEqual(sum(c[1] == "GET" for c in fixture.calls), 1)

    async def test_request_cap_and_absolute_expiry(self):
        fixture = Fixtures()
        report = await trial.Diagnostic(config(max_requests=4), client_factory=fixture.factory).run()
        self.assertEqual(report["stop_reason"], "request_cap")
        self.assertEqual(report["requests_started"], 4)
        fixture = Fixtures()
        report = await trial.Diagnostic(config(), client_factory=fixture.factory, expires_at=time.time()-1).run()
        self.assertEqual(report["stop_reason"], "absolute_expiry")
        self.assertFalse(fixture.calls)


if __name__ == "__main__":
    unittest.main()
