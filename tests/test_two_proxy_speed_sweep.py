"""Focused offline stage control, pacing and observation tests."""
import asyncio
import argparse
from dataclasses import replace
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import httpx
import two_proxy_diagnostic as base
import two_proxy_speed_sweep as sweep


def config():
    return sweep.parse_configuration({"routes":[{
        "proxy":f"http://private:secret@proxy{r}.invalid:8080",
        "searches":[{"id":r*40+n+1,"url":f"https://www.vinted.co.uk/catalog?search_text=t{r*40+n}"}
                    for n in range(40)]} for r in range(2)],"verify_exit_ips":False})


def clean_stage(number, interval, duration, started, kind="probe"):
    stage = sweep.Stage(number, interval, duration, kind, started,
                        {"route-1":set(range(1,41)),"route-2":set(range(41,81))})
    for name, metrics in stage.routes.items():
        repetitions = max(2, duration//interval)
        metrics.successful.update({key:repetitions for key in stage.expected_ids[name]})
        remainder = max(0, int(40*duration/interval)-40*repetitions)
        for key in sorted(stage.expected_ids[name])[:remainder]:
            metrics.successful[key] += 1
        metrics.statuses["200"] = sum(metrics.successful.values())
        metrics.requests_started = sum(metrics.successful.values())
        metrics.intervals = [float(interval)]*40*(repetitions-1)
    stage.ended = started+duration
    return stage


class SimulatedSweep(sweep.SpeedSweep):
    def __init__(self, outcomes=None, *, maximum=1200, cap=10000):
        self.now = 100.0
        super().__init__(replace(config(),duration_seconds=maximum,max_requests=cap),
                         clock=lambda:self.now, emit=lambda _:None)
        self.started, self.deadline = self.now, self.now+maximum
        self.outcomes = outcomes or {}
        self.calls = []

    async def _run_stage(self, interval, duration, kind="probe"):
        self.calls.append((interval,duration,kind))
        stage = clean_stage(len(self.stages)+1, interval, duration, self.now, kind)
        outcome = self.outcomes.get((interval,kind),"clean")
        if outcome != "clean":
            stage.halted = outcome
            stage.ended = self.now+10
            for state in self.states:
                state.cooldown_until = stage.ended+60
        self.now = stage.ended
        self.request_count += sum(route.requests_started for route in stage.routes.values()) if outcome == "clean" else 10
        self.stages.append(stage)
        return stage

    async def _wait_cooldown(self, *, reserve_confirmation=True):
        until = max(state.cooldown_until for state in self.states)
        if self.deadline-max(until,self.now) < sweep.CONFIRM_SECONDS+sweep.DRAIN_ALLOWANCE:
            return False
        self.now = max(self.now,until)
        return True


class AssessmentTests(unittest.TestCase):
    def test_confirmation_cli_interval_bounds(self):
        self.assertEqual(sweep.confirmation_interval("5"),5)
        self.assertEqual(sweep.confirmation_interval("60"),60)
        for value in ("4","61","abc","19.5"):
            with self.assertRaises(argparse.ArgumentTypeError):
                sweep.confirmation_interval(value)

    def test_requires_repeated_full_coverage_duration_and_cadence(self):
        stage = clean_stage(1,5,120,100)
        self.assertEqual(stage.assessment(),(True,"clean"))
        del stage.routes["route-1"].successful[1]
        self.assertEqual(stage.assessment()[1],"incomplete_search_coverage")
        stage = clean_stage(1,5,120,100)
        stage.routes["route-1"].successful[1] = 2
        self.assertEqual(stage.assessment()[1],"insufficient_repeated_coverage")
        stage = clean_stage(1,5,120,100)
        stage.routes["route-1"].intervals = [10.0]*100
        self.assertEqual(stage.assessment()[1],"cadence_not_achieved")
        stage = clean_stage(1,5,120,100)
        stage.ended -= 1
        self.assertEqual(stage.assessment()[1],"incomplete_duration")

    def test_request_and_confirmation_time_are_reserved(self):
        runner = SimulatedSweep(maximum=480)
        self.assertFalse(runner.can_probe(120,10))
        runner = SimulatedSweep(cap=1000)
        self.assertFalse(runner.can_probe(180,30))
        runner = SimulatedSweep()
        runner.request_count,runner.total_decoded_bytes = 2500,180*1024*1024
        self.assertEqual(runner._resource_budget(5,120,probe=True)[1],"estimated_response_byte_budget")
        self.assertTrue(runner._resource_budget(10,300,probe=False)[0])

    def test_progress_summary_contains_no_secret_inputs(self):
        runner = SimulatedSweep()
        stage = clean_stage(1,30,180,100)
        runner.stages.append(stage)
        import json
        encoded = json.dumps(runner.report())
        for secret in ("private","secret","proxy0.invalid","https://www.vinted"):
            self.assertNotIn(secret,encoded)
        self.assertIsNone(runner.report()["recommended_seconds_per_search"])


class AdaptiveTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.guard=patch.object(socket.socket,"connect",side_effect=AssertionError("No live network"))
        self.guard.start()

    async def asyncTearDown(self):
        self.guard.stop()

    async def test_single_clean_confirmation_does_not_run_adaptive_stages(self):
        runner=SimulatedSweep(maximum=600)
        runner.confirm_interval=19
        await runner._confirm_once()
        self.assertEqual(runner.calls,[(19,300,"confirmation")])
        self.assertEqual(runner.confirmed_interval,19)
        self.assertEqual(runner.stop_reason,"single_confirmation_complete")
        report=runner.report()
        self.assertEqual(report["mode"],"single_interval_confirmation")
        self.assertEqual(report["requested_interval_seconds"],19)
        self.assertNotIn("fastest",report["conclusion"])

    async def test_single_failed_confirmation_does_not_retry_or_fallback(self):
        runner=SimulatedSweep({(19,"confirmation"):"rate_limited"},maximum=600)
        runner.confirm_interval=19
        await runner._confirm_once()
        self.assertEqual(runner.calls,[(19,300,"confirmation")])
        self.assertIsNone(runner.confirmed_interval)
        self.assertEqual(runner.report()["result"],"inconclusive")
        self.assertEqual(runner.failed_confirmations,{19})

    async def test_clean_coarse_sweep_finishes_with_five_minute_confirmation(self):
        runner=SimulatedSweep()
        await runner._sweep()
        self.assertEqual([x[0] for x in runner.calls],[30,20,15,10,5,5])
        self.assertEqual(runner.calls[-1],(5,300,"confirmation"))
        self.assertEqual(runner.confirmed_interval,5)
        self.assertLessEqual(runner.request_count,10000)

    async def test_429_refines_only_between_limited_and_clean_intervals(self):
        runner=SimulatedSweep({(10,"probe"):"rate_limited",(12,"probe"):"rate_limited"})
        await runner._sweep()
        probes=[interval for interval,_,kind in runner.calls if kind=="probe"]
        self.assertEqual(probes[:4],[30,20,15,10])
        self.assertNotIn(5,probes)
        self.assertIn(12,probes)
        self.assertGreater(runner.confirmed_interval,12)
        self.assertEqual(runner.calls[-1][2],"confirmation")

    async def test_failing_30_second_baseline_tries_slower_before_confirming(self):
        runner=SimulatedSweep({(30,"probe"):"rate_limited"})
        await runner._sweep()
        self.assertEqual([call[0] for call in runner.calls[:2]],[30,45])
        self.assertGreater(runner.confirmed_interval,30)
        self.assertLessEqual(runner.confirmed_interval,45)
        self.assertEqual(runner.calls[-1],(runner.confirmed_interval,300,"confirmation"))
        self.assertNotIn(30,runner.clean_probes)

    async def test_transport_failure_is_not_a_rate_boundary(self):
        runner=SimulatedSweep({(20,"probe"):"transport_error"})
        await runner._sweep()
        self.assertEqual([call[0] for call in runner.calls],[30,20,30])
        self.assertEqual(runner.confirmed_interval,30)

    async def test_failed_confirmation_never_becomes_recommendation(self):
        runner=SimulatedSweep({(5,"confirmation"):"rate_limited"})
        await runner._sweep()
        self.assertNotEqual(runner.confirmed_interval,5)
        self.assertIn(5,runner.failed_confirmations)
        if runner.confirmed_interval is not None:
            self.assertEqual(runner.calls[-1],(runner.confirmed_interval,300,"confirmation"))

    async def test_insufficient_budget_returns_inconclusive(self):
        runner=SimulatedSweep(maximum=400)
        await runner._sweep()
        self.assertIsNone(runner.confirmed_interval)
        self.assertFalse(runner.calls)
        self.assertEqual(runner.report()["result"],"inconclusive")

    async def test_late_429_is_attributed_before_stage_certification(self):
        runner=SimulatedSweep()
        state=runner.states[0]
        stage=clean_stage(1,30,180,runner.now)
        stage.ended=None
        gate=asyncio.Event()
        async def respond(request):
            await gate.wait()
            return httpx.Response(429,headers={"Retry-After":"125"})
        state.client=httpx.AsyncClient(transport=httpx.MockTransport(respond))
        state.token="anonymous"
        metrics=stage.routes[state.route.name]
        metrics.inflight.add(state.route.searches[0].id)
        task=asyncio.create_task(runner._search_stage(state,state.route.searches[0],stage))
        try:
            await asyncio.sleep(.01)
            # The request started in this stage, even though its response arrives later.
            runner.now=stage.deadline+1
            gate.set()
            await task
            stage.ended=runner.now
            self.assertEqual(stage.assessment()[1],"rate_limited")
            self.assertEqual(metrics.rate_limit_times,[181])
            self.assertEqual(state.cooldown_until,runner.now+125)
        finally:
            gate.set()
            task.cancel()
            await state.client.aclose()

    async def test_starts_are_paced_and_no_overlapping_searches(self):
        runner=sweep.SpeedSweep(config(),emit=lambda _:None)
        runner.started=time_value=runner.clock()
        runner.deadline=time_value+2
        state=runner.states[0]
        stage=sweep.Stage(1,5,1,"probe",time_value,{state.route.name:{s.id for s in state.route.searches}})
        starts=[]
        async def fake_search(state,search,stage):
            metrics=stage.routes[state.route.name]
            metrics.start(search.id,runner.clock(),stage.interval)
            starts.append((search.id,runner.clock()))
            await asyncio.sleep(.05)
            metrics.inflight.discard(search.id)
        with patch.object(runner,"_search_stage",fake_search):
            await runner._stage_route(state,stage)
            if stage.pending:
                await asyncio.gather(*tuple(stage.pending))
        self.assertGreaterEqual(len(starts),7)
        self.assertLessEqual(len(starts),8)
        self.assertEqual(len(starts),len({key for key,_ in starts}))
        self.assertTrue(all(second[1]-first[1]>=.12 for first,second in zip(starts,starts[1:])))


if __name__=="__main__":
    unittest.main()
