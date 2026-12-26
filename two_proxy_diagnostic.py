"""Bounded anonymous catalogue observations; never import or run the live bot.

Run --preflight first. Config and credentials remain private; reports contain
only fixed labels, numeric observations, and an explicitly limited conclusion.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import ipaddress
import json
import math
import os
from pathlib import Path
import time
from urllib.parse import parse_qsl, urlsplit

import httpx

ORIGIN = "https://www.vinted.co.uk/"
CATALOGUE = "https://api.vinted.co.uk/svc-catalogue/items"
IP_CHECK = "https://ipv4.webshare.io/"
CONNECTIONS = 8
SPACING = 0.125
SEARCH_INTERVAL = 5.0
MAX_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
USER_AGENT = "Mozilla/5.0"


class ConfigurationError(ValueError):
    pass


class TrialStopped(Exception):
    pass


@dataclass(frozen=True)
class Search:
    id: int
    url: str = field(repr=False)


@dataclass(frozen=True)
class Route:
    name: str
    proxy: str = field(repr=False)
    searches: tuple[Search, ...] = field(repr=False)
    expected_exit_ip: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Configuration:
    routes: tuple[Route, Route]
    duration_seconds: float = 180
    max_requests: int = 3000
    verify_exit_ips: bool = True


def parse_configuration(raw):
    """Strict shape checks; errors must never interpolate private input."""
    try:
        obj = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(obj, dict) or set(obj) - {
            "routes", "duration_seconds", "max_requests", "verify_exit_ips"
        }:
            raise ValueError
        entries = obj["routes"]
        if not isinstance(entries, list) or len(entries) != 2:
            raise ValueError
        routes, seen_proxies, seen_ids, seen_urls = [], set(), set(), set()
        declared_ips = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict) or set(entry) - {"proxy", "searches", "expected_exit_ip"}:
                raise ValueError
            proxy = entry["proxy"]
            if not isinstance(proxy, str) or any(c.isspace() for c in proxy):
                raise ValueError
            p = urlsplit(proxy)
            if (p.scheme not in ("http", "https") or not p.hostname
                    or not p.port or not 1 <= p.port <= 65535
                    or p.path not in ("", "/") or p.query or p.fragment
                    or proxy in seen_proxies):
                raise ValueError
            seen_proxies.add(proxy)
            searches = entry["searches"]
            if not isinstance(searches, list) or len(searches) != 40:
                raise ValueError
            selected = []
            for search in searches:
                if not isinstance(search, dict) or set(search) != {"id", "url"}:
                    raise ValueError
                key, url = search["id"], search["url"]
                if type(key) is not int or key == 0 or key in seen_ids or not isinstance(url, str):
                    raise ValueError
                parsed = urlsplit(url)
                if (parsed.scheme != "https" or parsed.hostname != "www.vinted.co.uk"
                        or parsed.port is not None or parsed.username or parsed.password
                        or parsed.path not in ("/catalog", "/catalog/") or parsed.fragment
                        or len(url) > 8192 or any(c.isspace() for c in url)):
                    raise ValueError
                canonical = tuple(sorted(parse_qsl(parsed.query, keep_blank_values=True)))
                if not canonical or canonical in seen_urls:
                    raise ValueError
                seen_ids.add(key)
                seen_urls.add(canonical)
                selected.append(Search(key, url))
            declared = entry.get("expected_exit_ip")
            if declared is not None:
                ip = ipaddress.ip_address(declared)
                if not ip.is_global:
                    raise ValueError
                declared = str(ip)
                declared_ips.append(declared)
            routes.append(Route(f"route-{index + 1}", proxy, tuple(selected), declared))
        if len(declared_ips) == 2 and len(set(declared_ips)) != 2:
            raise ValueError
        duration = obj.get("duration_seconds", 180)
        maximum = obj.get("max_requests", 3000)
        verify = obj.get("verify_exit_ips", True)
        if (type(duration) not in (float, int) or not math.isfinite(duration)
                or not 1 <= duration <= 300 or type(maximum) is not int
                or not 4 <= maximum <= 5000 or type(verify) is not bool):
            raise ValueError
        return Configuration(tuple(routes), float(duration), maximum, verify)
    except (KeyError, TypeError, ValueError, OverflowError, json.JSONDecodeError):
        raise ConfigurationError(
            "Use exactly two different fixed HTTP proxies and 40 distinct saved-search URLs each; "
            "duration must be 1–300 seconds and request cap 4–5000."
        ) from None


def catalogue_parameters(url, count=20):
    """Same URL mapping as Items._query_parameters; no app imports or DB access."""
    pairs = parse_qsl(urlsplit(url).query)

    def values(key):
        return [value for name, value in pairs if name == key]

    def attribute(name, legacy):
        old, direct = values(legacy), values(f"attribute_ids[{name}]")
        return ",".join(dict.fromkeys(
            part.strip() for value in (*old, *direct) for part in value.split(",") if part.strip()
        )) if direct else ",".join(old)

    params = {f"attribute_ids[{name}]": attribute(name, legacy) for name, legacy in (
        ("video_game_platform", "video_game_platform_ids[]"), ("catalog", "catalog[]"),
        ("color", "color_ids[]"), ("brand", "brand_ids[]"), ("size", "size_ids[]"),
        ("material", "material_ids[]"), ("status", "status_ids[]"),
    )}
    params.update({"search_text": "+".join(values("search_text")),
                   "country_ids": ",".join(values("country_ids[]")),
                   "city_ids": ",".join(values("city_ids[]")),
                   "is_for_swap": ",".join("1" for _ in values("disposal[]")),
                   "currency": ",".join(values("currency")),
                   "price_to": ",".join(values("price_to")),
                   "price_from": ",".join(values("price_from")),
                   "page": 1, "per_page": count, "order": ",".join(values("order"))})
    return {key: value for key, value in params.items() if value not in ("", None)}


def retry_delay(value, now=None):
    """Always wait at least60seconds; preserve longer numeric or HTTP-date waits."""
    now = time.time() if now is None else now
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                return 60.0
            seconds = parsed.timestamp() - now
        except (TypeError, ValueError, OverflowError, AttributeError):
            return 60.0
    return max(60.0, seconds) if math.isfinite(seconds) and seconds >= 0 else 60.0


def restriction_reason(status, headers, body):
    if status in (401, 403):
        return "access_refused"
    if 300 <= status < 400:
        return "redirect_refused"
    try:
        content = json.loads(body)
    except (ValueError, TypeError):
        content = {}
    if isinstance(content, dict):
        code = content.get("message_code", content.get("error_code", ""))
        if isinstance(code, str) and code in {"captcha_required", "verification_required", "security_challenge",
                    "account_blocked", "account_restricted", "user_blocked"}:
            return "challenge_or_account_restriction"
        scope = str(content.get("rate_limit_scope", content.get("scope", ""))).lower()
        error = content.get("error")
        if isinstance(error, dict):
            scope = str(error.get("rate_limit_scope", error.get("scope", scope))).lower()
        if status == 429 and scope in {"account", "global", "user"}:
            return "shared_restriction"
    for key in ("ratelimit-scope", "x-ratelimit-scope", "x-rate-limit-scope"):
        if str(headers.get(key, "")).lower() in {"account", "global", "user"}:
            return "shared_restriction"
    lower = body[:65536].lower()
    if any(marker in lower for marker in (b"captcha-delivery.com", b"cf-chl-", b"g-recaptcha")):
        return "challenge_or_account_restriction"
    return None


@dataclass
class RouteState:
    route: Route = field(repr=False)
    client: object = field(default=None, repr=False)
    token: str | None = field(default=None, repr=False)
    anonymous_id: str | None = field(default=None, repr=False)
    cooldown_until: float = 0
    statuses: Counter = field(default_factory=Counter)
    phases: Counter = field(default_factory=Counter)
    latencies: list = field(default_factory=list)
    intervals: list = field(default_factory=list)
    previous_start: dict = field(default_factory=dict)
    next_due: dict = field(default_factory=dict)
    inflight: set = field(default_factory=set)
    cooldowns: list = field(default_factory=list)
    successes: int = 0
    bytes_received: int = 0
    transport_errors: int = 0
    exit_ip: str | None = field(default=None, repr=False)
    events: list = field(default_factory=list)


class Diagnostic:
    def __init__(self, config, *, client_factory=None, clock=time.monotonic, wall=time.time, expires_at=None):
        self.config, self.clock, self.wall = config, clock, wall
        self.expires_at = expires_at
        self.client_factory = client_factory or self._client
        self.states = [RouteState(route) for route in config.routes]
        self.started = self.deadline = 0
        self.request_count = 0
        self.total_decoded_bytes = 0
        self.stop_reason = None
        self.exit_evidence = "unverified"
        self._tasks = set()

    @staticmethod
    def _client(route):
        return httpx.AsyncClient(
            proxy=route.proxy, follow_redirects=False, trust_env=False,
            limits=httpx.Limits(max_connections=CONNECTIONS, max_keepalive_connections=CONNECTIONS),
            timeout=httpx.Timeout(5, connect=2, pool=1),
            headers={"User-Agent": USER_AGENT},
        )

    def stop(self, reason):
        if self.stop_reason is None:
            self.stop_reason = reason

    def _reserve(self):
        if self.stop_reason:
            raise TrialStopped
        if self.expires_at is not None and self.wall() >= self.expires_at:
            self.stop("absolute_expiry")
            raise TrialStopped
        if self.clock() >= self.deadline:
            self.stop("deadline")
            raise TrialStopped
        if self.request_count >= self.config.max_requests:
            self.stop("request_cap")
            raise TrialStopped
        self.request_count += 1

    def _observe(self, state, phase, search_id, start, status, size):
        state.statuses[str(status)] += 1
        state.bytes_received += size
        elapsed = self.clock() - start
        state.latencies.append(elapsed)
        state.events.append({"phase": phase, "search_id": search_id,
                             "start_seconds": round(start - self.started, 3),
                             "duration_seconds": round(elapsed, 3),
                             "status": status, "response_bytes": size})

    def _response_policy(self, state, status, headers):
        reason = restriction_reason(status, headers, b"")
        if reason:
            return reason
        if status == 407:
            return "proxy_authentication_failed"
        if status == 429 or status >= 500:
            delay = retry_delay(headers.get("Retry-After"), self.wall())
            state.cooldown_until = max(state.cooldown_until, self.clock() + delay)
            state.cooldowns.append({"at_seconds": round(self.clock() - self.started, 3),
                                    "seconds": delay, "status": status})
        return None

    async def _request(self, state, method, url, *, phase, params=None, search_id=None):
        self._reserve()
        start = self.clock()
        if search_id is not None:
            previous = state.previous_start.get(search_id)
            if previous is not None:
                state.intervals.append(start - previous)
            state.previous_start[search_id] = start
            state.next_due[search_id] = start + SEARCH_INTERVAL
        headers = {"Accept": "application/json"}
        if phase == "catalogue":
            headers.update({"Referer": ORIGIN, "Origin": ORIGIN.rstrip("/"),
                            "Authorization": f"Bearer {state.token}"})
            if state.anonymous_id:
                headers["x-anon-id"] = state.anonymous_id
        state.phases[phase] += 1
        remaining = self.deadline - start
        try:
            async with asyncio.timeout(max(0.001, min(5, remaining))):
                async with state.client.stream(method, url, params=params, headers=headers) as response:
                    status, response_headers = response.status_code, response.headers
                    # Stop/hold as soon as headers arrive, before reading a body.
                    if phase != "exit_ip":
                        reason = self._response_policy(state, status, response_headers)
                        if reason:
                            self._observe(state, phase, search_id, start, status, 0)
                            self.stop(reason)
                            raise TrialStopped
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        self.total_decoded_bytes += len(chunk)
                        body.extend(chunk)
                        if self.total_decoded_bytes >= MAX_TOTAL_BYTES:
                            self._observe(state, phase, search_id, start, status, len(body))
                            self.stop("response_byte_cap")
                            raise TrialStopped
                        if len(body) > MAX_BYTES:
                            self._observe(state, phase, search_id, start, status, len(body))
                            self.stop("response_too_large")
                            raise TrialStopped
                    payload = bytes(body)
            self._observe(state, phase, search_id, start, status, len(payload))
            if phase != "exit_ip":
                reason = restriction_reason(status, response_headers, payload)
                if reason:
                    self.stop(reason)
                    raise TrialStopped
            return status, payload
        except (httpx.HTTPError, TimeoutError):
            state.transport_errors += 1
            state.cooldown_until = max(state.cooldown_until, self.clock() + 60)
            state.events.append({"phase": phase, "search_id": search_id,
                                 "start_seconds": round(start - self.started, 3),
                                 "status": "transport_error"})
            return None, b""

    async def _verify_exit(self, state):
        if self.config.verify_exit_ips:
            status, payload = await self._request(state, "GET", IP_CHECK, phase="exit_ip")
            try:
                address = ipaddress.ip_address(payload.decode("ascii").strip())
                if status != 200 or not address.is_global:
                    raise ValueError
                if state.route.expected_exit_ip and str(address) != state.route.expected_exit_ip:
                    raise ValueError
                state.exit_ip = str(address)
            except (ValueError, TypeError, KeyError):
                self.stop("exit_ip_unverified")
                raise TrialStopped from None

    async def _prepare(self, state):
        status, _ = await self._request(state, "HEAD", ORIGIN, phase="guest_handshake")
        if status != 200:
            self.stop("guest_handshake_unavailable")
            raise TrialStopped
        try:
            state.token = state.client.cookies.get("access_token_web")
            state.anonymous_id = state.client.cookies.get("anon_id")
        except httpx.CookieConflict:
            state.token = None
        if not state.token:
            self.stop("guest_token_missing")
            raise TrialStopped

    async def _search(self, state, search):
        try:
            if self.clock() < state.cooldown_until:
                return
            status, payload = await self._request(
                state, "GET", CATALOGUE, phase="catalogue",
                params=catalogue_parameters(search.url), search_id=search.id,
            )
            if status == 200:
                try:
                    data = json.loads(payload)
                    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                        raise ValueError
                    state.successes += 1
                except (ValueError, TypeError):
                    self.stop("unreadable_catalogue")
            elif status not in (None, 429) and not (status is not None and status >= 500):
                self.stop("unexpected_catalogue_status")
        except TrialStopped:
            pass
        except Exception:
            self.stop("diagnostic_error")
        finally:
            state.inflight.discard(search.id)

    async def _route(self, state):
        cursor, next_start = 0, self.clock()
        for search in state.route.searches:
            state.next_due.setdefault(search.id, next_start)
        while not self.stop_reason and self.clock() < self.deadline:
            now = self.clock()
            earliest = max(next_start, state.cooldown_until)
            if now < earliest or len(state.inflight) >= CONNECTIONS:
                await asyncio.sleep(min(0.025, max(0.001, earliest - now)))
                continue
            selected = None
            for offset in range(40):
                index = (cursor + offset) % 40
                search = state.route.searches[index]
                if search.id not in state.inflight and state.next_due[search.id] <= now:
                    selected, cursor = search, (index + 1) % 40
                    break
            if selected is None:
                await asyncio.sleep(0.005)
                continue
            state.inflight.add(selected.id)
            task = asyncio.create_task(self._search(state, selected))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            # Never bank slots, replay a held request, or move it to another route.
            next_start = self.clock() + SPACING

    async def run(self, *, preflight=False):
        self.started = self.clock()
        duration = self.config.duration_seconds
        if self.expires_at is not None:
            duration = min(duration, self.expires_at - self.wall())
        self.deadline = self.started + max(0, duration)
        if duration <= 0:
            self.stop("absolute_expiry")
            return self.report(preflight=preflight)
        try:
            for state in self.states:
                state.client = self.client_factory(state.route)
            async with asyncio.timeout(duration):
                if self.config.verify_exit_ips:
                    for state in self.states:
                        await self._verify_exit(state)
                    if len({state.exit_ip for state in self.states}) != 2:
                        self.stop("exit_ips_not_distinct")
                        raise TrialStopped
                    self.exit_evidence = "two_distinct_exit_ips_observed"
                elif all(state.route.expected_exit_ip for state in self.states):
                    self.exit_evidence = "provider_supplied_distinct_ips_not_observed"
                # Only the two initial HEADs start together. A refusal prevents
                # later work; an already in-flight HEAD may finish its observation.
                prepared = await asyncio.gather(
                    *(self._prepare(state) for state in self.states),
                    return_exceptions=True,
                )
                if self.stop_reason or any(isinstance(result, BaseException) for result in prepared):
                    self.stop("guest_handshake_unavailable")
                    raise TrialStopped
                for state in self.states:
                    await self._search(state, state.route.searches[0])
                    if self.stop_reason:
                        raise TrialStopped
                if any(state.successes != 1 for state in self.states):
                    self.stop("preflight_not_healthy")
                elif preflight:
                    self.stop("preflight_complete")
                else:
                    await asyncio.gather(*(self._route(state) for state in self.states))
                    self.stop("deadline")
        except TimeoutError:
            self.stop("deadline")
        except TrialStopped:
            pass
        except Exception:
            # Never echo request exceptions, proxy URLs, cookies, or private config.
            self.stop("diagnostic_error")
        finally:
            for task in tuple(self._tasks):
                task.cancel()
            if self._tasks:
                await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
            for state in self.states:
                if state.client is not None:
                    await state.client.aclose()
        return self.report(preflight=preflight)

    def report(self, *, preflight=False):
        def distribution(values):
            ordered = sorted(values)
            return {"samples": len(ordered), "median": round(ordered[len(ordered)//2], 3) if ordered else None,
                    "p95": round(ordered[min(len(ordered)-1, int(len(ordered)*0.95))], 3) if ordered else None,
                    "maximum": round(ordered[-1], 3) if ordered else None}
        return {"mode": "connectivity_preflight" if preflight else "bounded_observation",
                "stop_reason": self.stop_reason, "elapsed_seconds": round(self.clock()-self.started, 3),
                "request_cap": self.config.max_requests, "requests_started": self.request_count,
                "decoded_response_byte_cap": MAX_TOTAL_BYTES,
                "total_decoded_response_bytes": self.total_decoded_bytes,
                "target_seconds_per_search": SEARCH_INTERVAL,
                "exit_ip_evidence": self.exit_evidence,
                "independent_limits_proven": False,
                "conclusion": "A short observation does not establish independent quotas or future reliability.",
                "routes": [{"name": state.route.name, "configured_searches": 40,
                            "statuses": dict(state.statuses), "requests_by_phase": dict(state.phases),
                            "catalogue_successes": state.successes, "transport_errors": state.transport_errors,
                            "decoded_response_bytes": state.bytes_received,
                            "latency_seconds": distribution(state.latencies),
                            "actual_search_interval_seconds": distribution(state.intervals),
                            "cooldowns": state.cooldowns, "observations": state.events}
                           for state in self.states]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Private JSON config; otherwise MSJ_TWO_PROXY_DIAGNOSTIC_CONFIG.")
    parser.add_argument("--output", type=Path, required=True, help="New private JSON report path.")
    parser.add_argument("--preflight", action="store_true", help="One catalogue read per proxy after guest setup.")
    args = parser.parse_args()
    try:
        raw = args.config.read_text() if args.config else os.environ.get("MSJ_TWO_PROXY_DIAGNOSTIC_CONFIG", "")
        config = parse_configuration(raw)
        try:
            expires_at = float(os.environ.get("PROXY_TEST_EXPIRES_AT", ""))
            if not math.isfinite(expires_at) or not time.time() < expires_at <= time.time() + 3600:
                raise ValueError
        except (TypeError, ValueError):
            raise ConfigurationError("A future expiry within one hour is required") from None
        report = asyncio.run(Diagnostic(config, expires_at=expires_at).run(preflight=args.preflight))
        with args.output.open("x") as stream:
            os.chmod(args.output, 0o600)
            json.dump(report, stream, indent=2)
        summary = {key: value for key, value in report.items() if key != "routes"}
        summary["routes"] = [{key: value for key, value in route.items() if key != "observations"}
                             for route in report["routes"]]
        print(json.dumps(summary, separators=(",", ":")))
        return 0 if report["stop_reason"] in ("preflight_complete", "deadline") else 2
    except (ConfigurationError, OSError):
        print("Diagnostic configuration or output unavailable; no private values were printed.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
