"""Bounded cadence sweep over two unchanged anonymous proxy clients.

No bot imports, database writes, alerts, proxy replacement, or account cookies.
Requires the reviewed two_proxy_diagnostic.py alongside this file.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
import json
import math
import os
from pathlib import Path
import time

import two_proxy_diagnostic as base

BASELINE_SECONDS = 180
PROBE_SECONDS = 120
CONFIRM_SECONDS = 300
MAX_RUN_SECONDS = 1200
DRAIN_ALLOWANCE = 10
COOLDOWN_RESERVE = 60
SWEEP_BYTE_CAP = 512 * 1024 * 1024
CURRENT_STAGE = ContextVar("proxy_speed_stage", default=None)


def confirmation_interval(value):
    try:
        interval = int(value)
        if not 5 <= interval <= 60:
            raise ValueError
        return interval
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("Choose a whole-second interval from 5 to 60.") from None


def parse_configuration(raw):
    try:
        source = json.loads(raw) if isinstance(raw, str) else dict(raw)
        duration = source.get("duration_seconds", MAX_RUN_SECONDS)
        cap = source.get("max_requests", 10000)
        if (type(duration) not in (int, float) or not math.isfinite(duration)
                or not 600 <= duration <= MAX_RUN_SECONDS
                or type(cap) is not int or not 100 <= cap <= 10000):
            raise ValueError
        narrow = dict(source, duration_seconds=180, max_requests=min(cap, 5000))
        config = base.parse_configuration(narrow)
        return replace(config, duration_seconds=float(duration), max_requests=cap)
    except (ValueError, TypeError, KeyError):
        raise base.ConfigurationError("Invalid sweep configuration; use two fixed routes,40 searches each,600–1200 seconds and100–10000 requests.") from None


def percentile(values, fraction):
    values = sorted(values)
    return round(values[min(len(values)-1, int(len(values)*fraction))], 3) if values else None


@dataclass
class StageRoute:
    starts: dict = field(default_factory=dict)
    successful: Counter = field(default_factory=Counter)
    statuses: Counter = field(default_factory=Counter)
    latencies: list = field(default_factory=list)
    intervals: list = field(default_factory=list)
    next_due: dict = field(default_factory=dict)
    inflight: set = field(default_factory=set)
    transport_errors: int = 0
    response_bytes: int = 0
    rate_limit_times: list = field(default_factory=list)
    requests_started: int = 0

    def start(self, ident, now, interval):
        prior = self.starts.get(ident)
        if prior is not None:
            self.intervals.append(now-prior)
        self.starts[ident] = now
        self.next_due[ident] = now+interval
        self.requests_started += 1

    def summary(self):
        return {"requests_started": self.requests_started,
                "statuses": dict(self.statuses),
                "catalogue_successes": sum(self.successful.values()),
                "unique_successful_searches": len(self.successful),
                "minimum_successes_per_search": min(self.successful.values(), default=0),
                "transport_errors": self.transport_errors,
                "decoded_response_bytes": self.response_bytes,
                "latency_p95_seconds": percentile(self.latencies, .95),
                "actual_interval_median_seconds": percentile(self.intervals, .5),
                "actual_interval_p95_seconds": percentile(self.intervals, .95),
                "rate_limit_at_stage_seconds": self.rate_limit_times}


@dataclass
class Stage:
    number: int
    interval: int
    duration: int
    kind: str
    started: float
    expected_ids: dict = field(repr=False)
    routes: dict = field(default_factory=dict)
    pending: set = field(default_factory=set, repr=False)
    halted: str | None = None
    ended: float | None = None

    def __post_init__(self):
        self.routes = {name: StageRoute() for name in self.expected_ids}

    @property
    def deadline(self):
        return self.started+self.duration

    def assessment(self):
        if self.halted:
            return False, self.halted
        if self.ended is None or self.ended < self.deadline:
            return False, "incomplete_duration"
        minimum = max(2, self.duration//self.interval-1)
        for name, metrics in self.routes.items():
            if metrics.transport_errors or any(key != "200" and count for key, count in metrics.statuses.items()):
                return False, "response_or_transport_error"
            if set(metrics.successful) != self.expected_ids[name]:
                return False, "incomplete_search_coverage"
            if min(metrics.successful.values(), default=0) < minimum:
                return False, "insufficient_repeated_coverage"
            if sum(metrics.successful.values()) < math.ceil(.90*40*self.duration/self.interval)-1:
                return False, "insufficient_aggregate_throughput"
            if not metrics.intervals or percentile(metrics.intervals, .95) > self.interval*1.20+.15:
                return False, "cadence_not_achieved"
        return True, "clean"

    def summary(self):
        clean, reason = self.assessment()
        return {"stage": self.number, "kind": self.kind, "target_seconds_per_search": self.interval,
                "planned_seconds": self.duration,
                "observed_seconds": round((self.ended or self.started)-self.started, 3),
                "clean": clean, "assessment": reason,
                "routes": {name: {**metrics.summary(),
                                  "expected_requests_at_target": round(40*self.duration/self.interval, 2),
                                  "completion_fraction": round(sum(metrics.successful.values())/(40*self.duration/self.interval), 3)}
                           for name, metrics in self.routes.items()}}


class SpeedSweep(base.Diagnostic):
    def __init__(self, config, *, emit=None, confirm_interval=None, **kwargs):
        if confirm_interval is not None and (type(confirm_interval) is not int or not 5 <= confirm_interval <= 60):
            raise base.ConfigurationError("Confirmation interval must be an integer from 5 to 60")
        super().__init__(config, **kwargs)
        self.confirm_interval = confirm_interval
        self.emit = emit or (lambda value: print(json.dumps(value, separators=(",", ":")), flush=True))
        self.stages = []
        self.active_stage = None
        self.clean_probes = set()
        self.failed_confirmations = set()
        self.confirmed_interval = None
        self.budget_skips = []
        self.progress_task = None
        # This is a standalone process; do not modify the source or live bot.
        base.MAX_TOTAL_BYTES = SWEEP_BYTE_CAP

    def remaining(self):
        return max(0.0, self.deadline-self.clock())

    def emit_status(self, event, **values):
        self.emit({"event": event, "elapsed_seconds": round(self.clock()-self.started, 3),
                   "remaining_seconds": round(self.remaining(), 3),
                   "requests_started": self.request_count,
                   "decoded_response_bytes": self.total_decoded_bytes,
                   **values})

    def _response_policy(self, state, status, headers):
        stage = CURRENT_STAGE.get()
        if stage is not None:
            metrics = stage.routes[state.route.name]
            metrics.statuses[str(status)] += 1
            if status == 429:
                metrics.rate_limit_times.append(round(self.clock()-stage.started, 3))
                stage.halted = stage.halted or "rate_limited"
            elif status >= 500:
                stage.halted = stage.halted or "server_error"
        reason = super()._response_policy(state, status, headers)
        if reason and stage is not None:
            stage.halted = reason
        return reason

    def _observe(self, state, phase, search_id, start, status, size):
        super()._observe(state, phase, search_id, start, status, size)
        stage = CURRENT_STAGE.get()
        if stage is not None:
            metrics = stage.routes[state.route.name]
            metrics.response_bytes += size
            metrics.latencies.append(self.clock()-start)

    async def _request(self, state, method, url, **kwargs):
        stage = CURRENT_STAGE.get()
        if stage is not None and (stage.halted or self.clock() >= stage.deadline):
            raise base.TrialStopped
        result = await super()._request(state, method, url, **kwargs)
        if stage is not None and result[0] is None:
            stage.routes[state.route.name].transport_errors += 1
            stage.halted = stage.halted or "transport_error"
        return result

    async def _search_stage(self, state, search, stage):
        metrics = stage.routes[state.route.name]
        token = CURRENT_STAGE.set(stage)
        try:
            if stage.halted or self.stop_reason or self.clock() < state.cooldown_until:
                return
            metrics.start(search.id, self.clock(), stage.interval)
            status, payload = await self._request(
                state, "GET", base.CATALOGUE, phase="catalogue", search_id=search.id,
                params=base.catalogue_parameters(search.url),
            )
            if status == 200:
                try:
                    content = json.loads(payload)
                    if not isinstance(content, dict) or not isinstance(content.get("items"), list):
                        raise ValueError
                except (ValueError, TypeError):
                    stage.halted = "unreadable_catalogue"
                    self.stop("unreadable_catalogue")
                else:
                    metrics.successful[search.id] += 1
                    state.successes += 1
            elif status not in (None, 429) and not (status is not None and status >= 500):
                stage.halted = stage.halted or "unexpected_response"
        except base.TrialStopped:
            pass
        except Exception:
            stage.halted = "diagnostic_error"
            self.stop("diagnostic_error")
        finally:
            metrics.inflight.discard(search.id)
            CURRENT_STAGE.reset(token)

    async def _stage_route(self, state, stage):
        metrics = stage.routes[state.route.name]
        slot = stage.interval/40
        next_start, cursor = self.clock(), 0
        for search in state.route.searches:
            # Keep the preceding start time across stages, even when slowing.
            prior = state.previous_start.get(search.id)
            metrics.next_due[search.id] = (prior+stage.interval) if prior is not None else next_start
        while not self.stop_reason and not stage.halted and self.clock() < stage.deadline:
            now = self.clock()
            earliest = max(next_start, state.cooldown_until)
            if now < earliest or len(metrics.inflight) >= base.CONNECTIONS:
                await asyncio.sleep(min(.025, max(.001, earliest-now)))
                continue
            search = None
            for offset in range(40):
                index = (cursor+offset)%40
                candidate = state.route.searches[index]
                if candidate.id not in metrics.inflight and metrics.next_due[candidate.id] <= now:
                    search, cursor = candidate, (index+1)%40
                    break
            if search is None:
                await asyncio.sleep(.005)
                continue
            metrics.inflight.add(search.id)
            task = asyncio.create_task(self._search_stage(state, search, stage))
            stage.pending.add(task)
            self._tasks.add(task)
            task.add_done_callback(stage.pending.discard)
            task.add_done_callback(self._tasks.discard)
            next_start = self.clock()+slot

    async def _run_stage(self, interval, duration, kind="probe"):
        stage = Stage(len(self.stages)+1, interval, duration, kind, self.clock(),
                      {state.route.name: {search.id for search in state.route.searches} for state in self.states})
        self.stages.append(stage)
        self.active_stage = stage
        self.emit_status("stage_started", stage=stage.number, kind=kind,
                         target_seconds_per_search=interval, planned_seconds=duration)
        try:
            await asyncio.gather(*(self._stage_route(state, stage) for state in self.states))
            # No stage transition or certification while a late refusal can arrive.
            if stage.pending:
                await asyncio.gather(*tuple(stage.pending), return_exceptions=True)
        except asyncio.CancelledError:
            stage.halted = stage.halted or "interrupted"
            raise
        finally:
            stage.ended = self.clock()
            if self.stop_reason and not stage.halted:
                stage.halted = self.stop_reason
            self.active_stage = None
        self.emit_status("stage_finished", result=stage.summary())
        return stage

    async def _wait_cooldown(self, *, reserve_confirmation=True):
        until = max((state.cooldown_until for state in self.states), default=0)
        wait = max(0.0, until-self.clock())
        reserve = CONFIRM_SECONDS+DRAIN_ALLOWANCE if reserve_confirmation else 0
        if self.remaining() < wait+reserve:
            return False
        if wait:
            self.emit_status("cooldown_wait", seconds=round(wait, 3))
        while self.clock() < until and not self.stop_reason:
            await asyncio.sleep(min(1, until-self.clock()))
        return not self.stop_reason

    def _request_allowance(self, interval, duration):
        return math.ceil(80*duration/interval)+80

    def _resource_budget(self, interval, duration, *, probe):
        candidate = min({interval, *self.clean_probes}) if probe else interval
        needed = self._request_allowance(candidate, CONFIRM_SECONDS)+20
        required_time = CONFIRM_SECONDS+DRAIN_ALLOWANCE
        if probe:
            needed += self._request_allowance(interval, duration)
            required_time += duration+COOLDOWN_RESERVE
        if self.remaining() < required_time:
            return False, "time_budget"
        if self.config.max_requests-self.request_count < needed:
            return False, "request_budget"
        # Reserve confirmation bytes using observed response sizes with20% room.
        mean = self.total_decoded_bytes/max(1, self.request_count)
        if self.total_decoded_bytes+needed*mean*1.20 > SWEEP_BYTE_CAP:
            return False, "estimated_response_byte_budget"
        return True, "available"

    def can_probe(self, duration=PROBE_SECONDS, interval=5):
        return self._resource_budget(interval, duration, probe=True)[0]

    async def _probe(self, interval, duration=PROBE_SECONDS):
        allowed, reason = self._resource_budget(interval, duration, probe=True)
        if not allowed or not await self._wait_cooldown():
            self.budget_skips.append({"interval":interval, "reason":reason if not allowed else "cooldown_budget"})
            self.emit_status("probe_skipped", target_seconds_per_search=interval, reason=self.budget_skips[-1]["reason"])
            return None
        allowed, reason = self._resource_budget(interval, duration, probe=True)
        if not allowed:
            self.budget_skips.append({"interval":interval, "reason":reason})
            self.emit_status("probe_skipped", target_seconds_per_search=interval, reason=reason)
            return None
        stage = await self._run_stage(interval, duration)
        if stage.assessment()[0]:
            self.clean_probes.add(interval)
        return stage

    async def _sweep(self):
        first = await self._probe(30, BASELINE_SECONDS)
        if first is None or self.stop_reason:
            self.stop("insufficient_confirmation_budget")
            return
        failed_boundary = None
        if first.assessment()[0]:
            for interval in (20, 15, 10, 5):
                stage = await self._probe(interval)
                if stage is None or self.stop_reason:
                    break
                clean, reason = stage.assessment()
                if not clean:
                    if reason == "rate_limited":
                        failed_boundary = interval
                    break
        elif first.assessment()[1] == "rate_limited":
            failed_boundary = 30
            # Find a slower clean endpoint before refining the observed bracket.
            for interval in (45, 60):
                stage = await self._probe(interval)
                if stage is None or self.stop_reason:
                    break
                clean, reason = stage.assessment()
                if clean or reason != "rate_limited":
                    break
                failed_boundary = interval
        if self.stop_reason:
            return
        if failed_boundary is not None and self.clean_probes:
            slower = min(value for value in self.clean_probes if value > failed_boundary)
            while slower-failed_boundary > 1:
                interval = (slower+failed_boundary)//2
                stage = await self._probe(interval)
                if stage is None or self.stop_reason:
                    break
                clean, reason = stage.assessment()
                if clean:
                    slower = interval
                elif reason == "rate_limited":
                    failed_boundary = interval
                else:
                    break
        if self.stop_reason:
            return
        for candidate in sorted(self.clean_probes):
            if not await self._wait_cooldown() or self.remaining() < CONFIRM_SECONDS+DRAIN_ALLOWANCE:
                self.stop("insufficient_confirmation_budget")
                return
            allowed, reason = self._resource_budget(candidate, CONFIRM_SECONDS, probe=False)
            if not allowed:
                self.budget_skips.append({"interval":candidate, "reason":reason, "kind":"confirmation"})
                self.emit_status("confirmation_skipped", target_seconds_per_search=candidate, reason=reason)
                continue
            stage = await self._run_stage(candidate, CONFIRM_SECONDS, "confirmation")
            if stage.assessment()[0]:
                self.confirmed_interval = candidate
                self.stop("sweep_complete")
                return
            self.failed_confirmations.add(candidate)
            if self.stop_reason:
                return
        self.stop("inconclusive")

    async def _confirm_once(self):
        interval = self.confirm_interval
        if not await self._wait_cooldown():
            self.stop("insufficient_confirmation_budget")
            return
        allowed, reason = self._resource_budget(interval, CONFIRM_SECONDS, probe=False)
        if not allowed:
            self.budget_skips.append({"interval":interval, "reason":reason, "kind":"confirmation"})
            self.stop("insufficient_confirmation_budget")
            return
        stage = await self._run_stage(interval, CONFIRM_SECONDS, "confirmation")
        if stage.assessment()[0]:
            self.confirmed_interval = interval
            self.stop("single_confirmation_complete")
        else:
            self.failed_confirmations.add(interval)
            self.stop("inconclusive")

    async def _progress(self):
        while True:
            await asyncio.sleep(30)
            stage = self.active_stage
            self.emit_status("progress", stage=stage.number if stage else None,
                             target_seconds_per_search=stage.interval if stage else None,
                             routes={name: value.summary() for name, value in stage.routes.items()} if stage else {})

    async def run(self):
        self.started = self.clock()
        duration = self.config.duration_seconds
        if self.expires_at is not None:
            duration = min(duration, self.expires_at-self.wall())
        self.deadline = self.started+max(0, duration)
        if duration <= 0:
            self.stop("absolute_expiry")
            return self.report()
        self.emit_status("sweep_started", maximum_seconds=duration, request_cap=self.config.max_requests,
                         mode="single_interval_confirmation" if self.confirm_interval is not None else "bounded_speed_sweep",
                         requested_interval_seconds=self.confirm_interval,
                         decoded_response_byte_cap=SWEEP_BYTE_CAP)
        self.progress_task = asyncio.create_task(self._progress())
        try:
            for state in self.states:
                state.client = self.client_factory(state.route)
            async with asyncio.timeout(duration):
                if self.config.verify_exit_ips:
                    for state in self.states:
                        await self._verify_exit(state)
                    if len({state.exit_ip for state in self.states}) != 2:
                        self.stop("exit_ips_not_distinct")
                        raise base.TrialStopped
                    self.exit_evidence = "two_distinct_exit_ips_observed"
                elif all(state.route.expected_exit_ip for state in self.states):
                    self.exit_evidence = "provider_supplied_distinct_ips_not_observed"
                prepared = await asyncio.gather(*(self._prepare(state) for state in self.states), return_exceptions=True)
                if self.stop_reason or any(isinstance(result, BaseException) for result in prepared):
                    self.stop("guest_handshake_unavailable")
                    raise base.TrialStopped
                # These two connectivity reads never enter the adaptive statistics.
                for state in self.states:
                    await super()._search(state, state.route.searches[0])
                    if self.stop_reason:
                        raise base.TrialStopped
                if any(state.successes != 1 for state in self.states):
                    self.stop("preflight_not_healthy")
                else:
                    if self.confirm_interval is None:
                        await self._sweep()
                    else:
                        await self._confirm_once()
        except TimeoutError:
            self.stop("deadline")
        except base.TrialStopped:
            pass
        except Exception:
            self.stop("diagnostic_error")
        finally:
            if self.progress_task:
                self.progress_task.cancel()
                await asyncio.gather(self.progress_task, return_exceptions=True)
            for task in tuple(self._tasks):
                task.cancel()
            if self._tasks:
                await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
            if self.active_stage is not None:
                self.active_stage.halted = self.active_stage.halted or self.stop_reason or "interrupted"
                self.active_stage.ended = self.clock()
            for state in self.states:
                if state.client is not None:
                    await state.client.aclose()
        return self.report()

    def report(self):
        aggregate = super().report()
        aggregate["mode"] = "single_interval_confirmation" if self.confirm_interval is not None else "bounded_speed_sweep"
        aggregate["requested_interval_seconds"] = self.confirm_interval
        aggregate["routes"] = [{key: value for key, value in route.items() if key != "observations"}
                               for route in aggregate["routes"]]
        aggregate.pop("target_seconds_per_search", None)
        aggregate.update({"maximum_seconds": self.config.duration_seconds,
                          "decoded_response_byte_cap": SWEEP_BYTE_CAP,
                          "stages": [stage.summary() for stage in self.stages],
                          "clean_probe_intervals_seconds": sorted(self.clean_probes),
                          "budget_skips": self.budget_skips,
                          "failed_confirmation_intervals_seconds": sorted(self.failed_confirmations),
                          "recommended_seconds_per_search": self.confirmed_interval,
                          "confirmation_seconds": CONFIRM_SECONDS if self.confirmed_interval is not None else 0,
                          "result": "confirmed_for_observed_window" if self.confirmed_interval is not None else "inconclusive",
                          "conclusion": "The recommendation is the fastest successfully confirmed tested interval, not a guarantee of future acceptance or independent quotas."})
        if self.confirm_interval is not None:
            aggregate["conclusion"] = "This run tests only the requested interval for the observed window; it does not compare speeds or guarantee future acceptance or independent quotas."
        return aggregate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--confirm-interval", type=confirmation_interval, help="Run only one 300-second confirmation at this interval (5–60 seconds).")
    args = parser.parse_args()
    try:
        raw = args.config.read_text() if args.config else os.environ.get("MSJ_TWO_PROXY_DIAGNOSTIC_CONFIG", "")
        config = parse_configuration(raw)
        expires_at = float(os.environ.get("PROXY_TEST_EXPIRES_AT", ""))
        if not math.isfinite(expires_at) or not time.time() < expires_at <= time.time()+3600:
            raise base.ConfigurationError("A future expiry within one hour is required")
        # Ensure a new report can be written before starting any network work.
        with args.output.open("x") as output:
            os.chmod(args.output, 0o600)
            report = asyncio.run(SpeedSweep(config, expires_at=expires_at, confirm_interval=args.confirm_interval).run())
            json.dump(report, output, indent=2)
        print(json.dumps({"event":"sweep_finished", "report":report}, separators=(",", ":")), flush=True)
        return 0 if report["result"] == "confirmed_for_observed_window" else 2
    except (base.ConfigurationError, OSError, ValueError):
        print(json.dumps({"event":"configuration_error", "message":"Private configuration, expiry or output unavailable."}), flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
