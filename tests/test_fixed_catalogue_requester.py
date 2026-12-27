"""Fixed anonymous transport tests; all HTTP goes through MockTransport."""

import os
import unittest
from email.utils import formatdate
from unittest.mock import patch

import httpx
import requests

import fixed_catalogue_requester as fixed
import polling
from individual_catalogue import GuestCatalogue
from pyVintedVN.items.items import Items


class FixedCatalogueTests(unittest.TestCase):
    def setUp(self):
        self.budget = polling.RequestBudget()
        self.enterContext(patch.object(fixed, "budget", self.budget))
        self.enterContext(patch.dict(os.environ, MSJ_INDIVIDUAL_SEARCHES="1",
                                     HTTPS_PROXY="http://wrong:secret@wrong.invalid:1234"))
        self.requests, self.options, self.clients = [], [], []
        self.head_status, self.get_status = 200, 200
        self.extra_headers = {}
        self.body = b'{"items":[]}'

    def handler(self, request):
        self.requests.append(request)
        if request.method == "HEAD":
            return httpx.Response(self.head_status, headers={
                "Set-Cookie": "access_token_web=guest; Path=/; Domain=.vinted.co.uk",
                **self.extra_headers,
            })
        return httpx.Response(self.get_status, headers=self.extra_headers, content=self.body)

    def factory(self, **kwargs):
        self.options.append(dict(kwargs))
        kwargs.pop("proxy")  # The mock transport, never a live proxy, handles every request.
        client = httpx.Client(transport=httpx.MockTransport(self.handler), **kwargs)
        self.clients.append(client)
        self.addCleanup(client.close)
        return client

    def requester(self):
        return fixed.FixedGuestRequester("http://user:secret@fixed.invalid:1234", client_factory=self.factory)

    def test_exact_guest_protocol_pinned_route_and_client_reuse(self):
        requester = self.requester()
        requester.get(fixed.CATALOGUE, {"search_text": "one"})
        requester.set_locale("vinted.co.uk")
        requester.get(fixed.CATALOGUE, {"search_text": "two"})
        self.assertEqual([r.method for r in self.requests], ["HEAD", "GET", "GET"])
        self.assertEqual(str(self.requests[0].url), fixed.ORIGIN)
        first, second = self.requests[1:]
        for request in (first, second):
            self.assertEqual(request.url.host, "api.vinted.co.uk")
            self.assertEqual(request.headers["User-Agent"], "Mozilla/5.0")
            self.assertEqual(request.headers["Accept-Language"], "en-GB,en;q=0.9")
            self.assertEqual(request.headers["Authorization"], "Bearer guest")
            self.assertEqual(request.headers["Origin"], fixed.ORIGIN.rstrip("/"))
            self.assertEqual(request.headers["Referer"], fixed.ORIGIN)
            self.assertEqual(request.headers["Accept"], "application/json")
            self.assertIn("access_token_web=guest", request.headers["Cookie"])
        self.assertNotIn("Authorization", self.requests[0].headers)
        self.assertFalse(self.options[0]["trust_env"])
        self.assertFalse(self.options[0]["follow_redirects"])
        self.assertEqual(self.options[0]["proxy"], "http://user:secret@fixed.invalid:1234")
        self.assertEqual(self.options[0]["timeout"].connect, 2)
        self.assertEqual(self.options[0]["limits"].max_connections, 8)
        self.assertEqual(len(self.clients), 1)

    def test_two_or_five_catalogues_keep_one_separate_client_each_and_close_them(self):
        real_client = httpx.Client
        def factory(**kwargs):
            self.options.append(dict(kwargs))
            kwargs.pop("proxy")
            client = real_client(transport=httpx.MockTransport(self.handler), **kwargs)
            self.clients.append(client)
            self.addCleanup(client.close)
            return client
        for count in (2, 5):
            with self.subTest(count=count), patch.object(fixed.httpx, "Client", side_effect=factory):
                before = len(self.clients)
                routes = [GuestCatalogue(fixed_proxy=f"http://route{i}.invalid:1234") for i in range(count)]
                requesters = [route.requester() for route in routes]
                for route, requester in zip(routes, requesters):
                    self.assertIs(requester, route.requester())
                self.assertEqual(len({id(requester.session) for requester in requesters}), count)
                requesters[0].session.cookies.set("local", "only-first-route")
                for requester in requesters[1:]:
                    self.assertNotIn("local", requester.session.cookies)
                self.assertEqual(len(self.clients) - before, count)
                for route in routes:
                    route.close()
                self.assertTrue(all(c.is_closed for c in self.clients))
        self.assertEqual(self.requests, [])

    def test_guest_anonymous_id_forwarded_and_missing_token_stops_before_catalogue(self):
        requester = self.requester()
        requester.session.cookies.set("access_token_web", "guest")
        requester.session.cookies.set("anon_id", "guest-anon")
        requester.get(fixed.CATALOGUE)
        self.assertEqual(self.requests[0].headers["x-anon-id"], "guest-anon")
        self.extra_headers = {"Set-Cookie": "irrelevant=value"}
        requester.session.cookies.clear()
        with self.assertRaises(fixed.FixedGuestSessionUnavailable):
            requester.get(fixed.CATALOGUE)
        self.assertEqual([r.method for r in self.requests], ["GET", "HEAD"])
        self.assertGreater(self.budget.remaining(), 59)

    def test_bootstrap_refusals_never_follow_redirect_or_send_catalogue(self):
        for status in (301, 307, 401, 403, 429, 503):
            with self.subTest(status=status):
                self.budget = polling.RequestBudget()
                with patch.object(fixed, "budget", self.budget):
                    self.requests.clear()
                    self.head_status = status
                    self.extra_headers = {"Location": "https://private.invalid/secret", "Retry-After": "123"}
                    with self.assertRaises(requests.HTTPError):
                        self.requester().get(fixed.CATALOGUE)
                    self.assertEqual([r.method for r in self.requests], ["HEAD"])
                    self.assertGreater(self.budget.remaining(), 122)

    def test_upstream_hold_blocks_other_route_and_honours_http_date(self):
        first, second = self.requester(), self.requester()
        self.get_status = 429
        self.extra_headers = {"Retry-After": formatdate(1400, usegmt=True)}
        with patch.object(polling.time, "time", return_value=1000), patch.object(
                polling.time, "monotonic", return_value=100):
            with self.assertRaises(requests.HTTPError):
                first.get(fixed.CATALOGUE)
            self.assertEqual(self.budget.remaining(), 400)
            with self.assertRaises(polling.CoolingDown):
                second.get(fixed.CATALOGUE)
        self.assertEqual([r.method for r in self.requests], ["HEAD", "GET"])

    def test_quota_scope_alone_is_not_a_refusal_and_429_still_holds_every_route(self):
        self.extra_headers = {"RateLimit-Scope": "global"}
        first, second = self.requester(), self.requester()
        self.assertEqual(first.get(fixed.CATALOGUE).status_code, 200)
        self.assertEqual(self.budget.remaining(), 0)
        self.get_status = 429
        with self.assertRaises(requests.HTTPError):
            first.get(fixed.CATALOGUE)
        with self.assertRaises(polling.CoolingDown):
            second.get(fixed.CATALOGUE)
        self.assertEqual([r.method for r in self.requests], ["HEAD", "GET", "GET"])

    def test_fixed_mode_keeps_benchmark_minimum_wait_and_longer_numeric_waits(self):
        for status in (429, 503):
            for retry, expected in (("0", 60), ("7", 60), ("123", 123)):
                with self.subTest(status=status, retry=retry):
                    budget = polling.RequestBudget()
                    with patch.object(fixed, "budget", budget), patch.object(
                            polling.time, "monotonic", return_value=100):
                        self.get_status = status
                        self.extra_headers = {"Retry-After": retry}
                        with self.assertRaises(requests.HTTPError):
                            self.requester().get(fixed.CATALOGUE)
                        self.assertEqual(budget.remaining(), expected)

    def test_get_refusal_challenge_or_redirect_is_not_refreshed_or_replayed(self):
        cases = ((401, b""), (403, b""), (307, b""), (200, b'{"message_code":"captcha_required"}'))
        for status, body in cases:
            with self.subTest(status=status, body=body):
                with patch.object(fixed, "budget", polling.RequestBudget()):
                    self.requests.clear()
                    self.get_status, self.body = status, body
                    with self.assertRaises(requests.HTTPError):
                        self.requester().get(fixed.CATALOGUE)
                    self.assertEqual([r.method for r in self.requests], ["HEAD", "GET"])

    def test_proxy_authentication_failure_remains_route_local_and_sanitized(self):
        self.head_status = 407
        with self.assertRaises(requests.HTTPError) as caught:
            self.requester().get(fixed.CATALOGUE)
        self.assertEqual(caught.exception.response.status_code, 407)
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(self.budget.remaining(), 0)

    def test_transport_errors_are_sanitized_without_replay(self):
        for error, expected in ((httpx.ProxyError, requests.exceptions.ProxyError),
                                (httpx.ConnectError, requests.ConnectionError),
                                (httpx.RemoteProtocolError, requests.ConnectionError),
                                (httpx.ReadError, requests.ConnectionError),
                                (httpx.ConnectTimeout, requests.Timeout),
                                (httpx.ReadTimeout, requests.Timeout),
                                (httpx.WriteTimeout, requests.Timeout),
                                (httpx.PoolTimeout, requests.Timeout)):
            with self.subTest(error=error):
                budget = polling.RequestBudget()
                with patch.object(fixed, "budget", budget):
                    requester = self.requester()
                    with patch.object(requester.session, "stream", side_effect=error("user:secret@proxy")) as stream, self.assertLogs(
                            fixed.logger, level="WARNING") as logs:
                        with self.assertRaises(expected) as caught:
                            requester.get(fixed.CATALOGUE)
                    self.assertNotIn("secret", str(caught.exception))
                    self.assertIn(f"kind={error.__name__}", " ".join(logs.output))
                    self.assertNotIn("secret", " ".join(logs.output))
                    self.assertEqual(stream.call_count, 1)
                    self.assertEqual(budget.remaining(), 0)

    def test_mid_body_timeout_or_disconnect_does_not_turn_success_headers_into_shared_hold(self):
        for error, expected in ((httpx.ReadTimeout, requests.Timeout),
                                (httpx.ReadError, requests.ConnectionError)):
            class InterruptedBody(httpx.SyncByteStream):
                def __iter__(self):
                    yield b'{"items":['
                    raise error("private transport details")

            with self.subTest(error=error), patch.object(
                    self, "handler", return_value=httpx.Response(200, stream=InterruptedBody())):
                requester = self.requester()
                requester.session.cookies.set("access_token_web", "guest")
                with self.assertRaises(expected) as caught:
                    requester.get(fixed.CATALOGUE)
                self.assertNotIn("private", str(caught.exception))
                self.handler.assert_called_once()
                self.assertEqual(self.budget.remaining(), 0)
                self.assertEqual(self.budget.rate_percent, 100)

    def test_late_refusal_headers_keep_provider_wait_and_late_success_does_not_start_get(self):
        for status in (401, 403, 429, 500, 503, 200):
            with self.subTest(status=status):
                now = [100]
                budget = polling.RequestBudget()
                self.head_status = status
                self.extra_headers = {"Retry-After": "123"}
                original = self.handler
                def late(request):
                    now[0] += 6
                    return original(request)
                with patch.object(fixed, "budget", budget), patch.object(
                        fixed.time, "monotonic", side_effect=lambda: now[0]), patch.object(self, "handler", late):
                    self.requests.clear()
                    with self.assertRaises(requests.HTTPError if status != 200 else requests.Timeout):
                        self.requester().get(fixed.CATALOGUE)
                    self.assertEqual(budget.remaining(), 123 if status != 200 else 0)
                    self.assertEqual([r.method for r in self.requests], ["HEAD"])

    def test_fixed_route_cannot_receive_account_or_other_market_requests(self):
        requester = self.requester()
        for url in (fixed.ORIGIN, "https://www.vinted.co.uk/api/v2/users/current",
                    fixed.CATALOGUE + "?secret=x", "https://api.vinted.fr/svc-catalogue/items"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                requester.get(url)
        with self.assertRaises(ValueError):
            requester.set_locale("www.vinted.fr")
        self.assertFalse(self.requests)

    def test_items_parser_and_committed_frontier_stay_in_existing_pipeline(self):
        self.body = b'{"items":[{"id":7,"title":"top","url":"/items/7-top","price":{"amount":"5","currency_code":"GBP"},"size_title":"S"}]}'
        items = Items(client=self.requester())
        query = "https://www.vinted.co.uk/catalog?search_text=top&order=newest_first"
        page = items.search(query)
        self.assertEqual([item.id for item in page], [7])
        self.assertEqual(page[0].url, "https://www.vinted.co.uk/items/7-top")
        omitted = items.search(query, after_id=7)
        self.assertEqual(omitted.catalogue_ids, ("7",))
        self.assertEqual(omitted.omitted, 1)
        self.assertEqual([item.id for item in omitted.complete()], [7])
        self.assertEqual(len(self.requests), 3)

    def test_response_size_limit_and_malformed_proxy_never_leak_input(self):
        with patch.object(fixed, "MAX_BYTES", 8), self.assertRaises(ValueError):
            self.requester().get(fixed.CATALOGUE)
        self.assertGreater(self.budget.remaining(), 59)
        for proxy in ("secret", "http://secret@host", "http://secret@host:1/private", "socks5://secret@host:1"):
            with self.subTest(proxy=proxy), self.assertRaises(ValueError) as caught:
                fixed.validate_fixed_proxy(proxy)
            self.assertNotIn("secret", str(caught.exception))
