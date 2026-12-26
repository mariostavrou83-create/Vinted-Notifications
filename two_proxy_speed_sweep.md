# Bounded two-proxy speed sweep

Place `two_proxy_speed_sweep.py` beside the reviewed `two_proxy_diagnostic.py`; only Python 3.11+ and httpx are required. This isolated program does not import the bot, access its database, change live settings, send alerts or make purchases.

Use the existing private `MSJ_TWO_PROXY_DIAGNOSTIC_CONFIG` JSON with exactly two fixed proxies, 40 distinct saved-search IDs/URLs each, `duration_seconds: 1200`, `max_requests: 10000`, and `verify_exit_ips: true`. Set `PROXY_TEST_EXPIRES_AT` to a future epoch within one hour. An expired value prevents all network work. Optional `--config` loads the same JSON from a private file.

```bash
python two_proxy_speed_sweep.py --output /tmp/proxy-speed-sweep.json
```

The output path must be new. Both source files can be supplied as private deployment payloads and written into the same temporary directory. Keep the isolated service on restart NEVER; an external 1,260-second process timeout provides additional containment.

The program verifies both exit IPs before guest requests, runs the two guest HEADs concurrently, then makes one connectivity read on each route. It preserves both clients, anonymous sessions and cookie jars throughout the sweep. Each route uses at most eight connections, starts requests evenly at interval/40, and never overlaps the same search or accumulates missed start slots.

The initial stage checks each search every 30 seconds for 180 seconds. Clean stages can progress to 20, 15, 10 and 5 seconds, each for at least 120 seconds. A rate-limited baseline tries 45 or 60 seconds. Once there is a clean/limited bracket, whole-second midpoint probes refine it when budgets permit. A limited stage is never followed by a still-faster probe.

Any 429 immediately ends the stage for both routes. Already in-flight responses are drained and attributed to that original stage. Later requests wait at least 60 seconds, or the longer Retry-After. Any 401/403, redirect, recognized challenge or explicit account/global restriction stops the entire run. There are no proxy replacements, alternate-route replays, direct fallback, account cookies or challenge solving.

A clean stage requires its full duration, all 40 searches per route repeatedly covered, no response or transport errors, at least 90% of expected aggregate completions (one boundary request allowance), and p95 repeated-search spacing within 20% plus 150 ms of target. A target that the client failed to drive is not accepted merely because there were no 429s.

Before another probe, the scheduler reserves enough remaining time, request allowance and estimated bytes for a 300-second confirmation. Response-byte estimates use the measured average with a 20% allowance. The run is capped at 20 minutes, 10,000 total HTTP requests, 2 MiB per response and 512 MiB total decoded response data. It may therefore stop exploring before the fastest possible interval. If final confirmation fails, a slower previously clean candidate is confirmed only when the remaining budget permits; otherwise the result is inconclusive.

Sanitized JSON is printed at start, every 30 seconds, at stage boundaries, during cooldown waits, and at completion. The final report includes per-stage counts, coverage, actual cadence, rate-limit times, budget decisions and any successfully confirmed interval. Credentials, cookies, proxy hostnames, exit IPs and search URLs are excluded. The recommendation is the fastest successfully confirmed tested interval for the observed window, not a guarantee of future acceptance or independent quotas.

Offline verification:

```bash
python -m unittest discover -s tests -p test_two_proxy_speed_sweep.py -v
```

## Confirm one interval without another sweep

To run only one 300-second confirmation, retain the same two fixed routes and startup checks, set `duration_seconds` to 600, and use:

```bash
python two_proxy_speed_sweep.py --confirm-interval 19 --output /tmp/proxy-19-second-confirmation.json
```

The option accepts whole seconds from 5 through 60. This mode performs no baseline, refinement, extra probes, retry stage or slower fallback. It uses the existing confirmation-only resource check, coverage/cadence criteria and stop rules. The report mode is `single_interval_confirmation`; a failed or incomplete run leaves the recommendation null. Its conclusion describes only the requested interval and makes no claim to have compared speeds in this run.
