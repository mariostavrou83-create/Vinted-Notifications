# Two fixed-proxy catalogue diagnostic

This standalone program does not import the bot, open its database, change saved searches, send alerts, buy items, or use a Vinted account. It requires Python 3.11+ and `httpx` (validated with the installed library and compatible with 0.28.1).

Supply private JSON through `MSJ_TWO_PROXY_DIAGNOSTIC_CONFIG`, or use `--config /private/config.json`. It must contain:

- `routes`: exactly two objects, each containing `proxy` (a fixed HTTP/HTTPS proxy URL with port), `searches` (exactly 40 objects with nonzero integer `id` and an existing UK Vinted `/catalog` URL), and optionally `expected_exit_ip` from the proxy supplier.
- `duration_seconds`: 180 by default, maximum 300.
- `max_requests`: 3,000 by default, maximum 5,000. This includes exit checks, guest handshakes and catalogue requests.
- `verify_exit_ips`: true by default. Each proxy is checked once using `https://ipv4.webshare.io/`, and both distinct exits must be observed before any Vinted request. Optional expected IPs must match. IPs are never printed.

All 80 IDs and normalized URL query sets must be distinct. Export the IDs/URLs read-only from the user's saved searches; the standalone program can validate their format but cannot prove database membership.

Set `PROXY_TEST_EXPIRES_AT` to a UTC epoch timestamp in the next hour. The CLI refuses a missing, expired, or more distant value before creating HTTP clients. The deadline also shortens the running test if it arrives sooner than the configured duration.

Run a connectivity-only check:

```bash
python two_proxy_diagnostic.py --preflight --output /tmp/two-proxy-preflight.json
```

Run the bounded observation (it performs the same connectivity checks first):

```bash
python two_proxy_diagnostic.py --output /tmp/two-proxy-observation.json
```

The report path must be new. A sanitized summary, including per-route counts, status codes, cooldowns, latency, response bytes and actual per-search spacing, is printed to stdout. The private JSON file additionally contains bounded numeric observations. Neither contains credentials, tokens, proxy hostnames, exit IPs, or search URLs.

Each fixed route uses one persistent anonymous `httpx.AsyncClient`, one cookie jar, and at most eight connections. Catalogue starts are spaced at least 125 ms apart, with a five-second minimum per search, no overlapping requests for one search, and no catch-up bursts. Actual spacing is reported; reaching the target is not assumed.

A route's 429 response immediately pauses new requests on that same route for at least 60 seconds, or longer if Retry-After requires it. HTTP-date headers are supported. No work moves to another proxy. Any 401/403, redirect, recognized challenge, or explicit shared/account restriction stops the entire test. There is no guest-token refresh, identity rotation, retry on another route, or direct connection fallback. A failed initial catalogue check prevents the larger observation from starting.

The test also stops at its request cap, 2 MiB per response, or 256 MiB total decoded response data. Requests are cancelled at the run deadline. Byte totals are decoded response bytes, not a provider billing measurement; headers, proxy framing and already in-flight traffic can add a small amount.

The output always states that independent limits have not been proven. A short successful observation cannot guarantee quota independence, ongoing acceptance, or month-long reliability.

Offline verification:

```bash
python -m unittest discover -s tests -p test_two_proxy_diagnostic.py -v
```

Every test request uses `httpx.MockTransport`, and direct socket connections are disabled during the asynchronous tests.
