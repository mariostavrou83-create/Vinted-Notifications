# Alert and order reliability — 26 December 2026

The live individual-search scheduler bypassed its shared adaptive budget. With
40 searches and a one-second target it dispatched up to 40 requests per second,
then repeatedly entered a 60-second provider cooldown. A malformed order row
also rolled back discovery for its whole page. Home notifications waited for
media preparation and, during offer inquiries, for browser startup under the
authenticated account lock.

## Search scheduling

Individual searches now use the shared adaptive request budget, with at most
two fetch workers and a two-request-per-second starting ceiling. Lower owner
settings still apply. All exact searches retain their own request and coverage;
no missed time can become a catch-up burst. Provider cooldowns and Retry-After
remain authoritative. Reduced capacity and the remaining wait survive restart.
This changes the effective 40-search cycle to approximately 20 seconds when
healthy; it does not promise a one-second revisit or eliminate upstream limits.
No additional proxies or services are required.

### Fixed two-proxy mode

The owner subsequently requested the tested ten-second arrangement in production:
two fixed anonymous HTTP clients, twenty saved searches per client. The optional
`MSJ_SEARCH_PROXY_ROUTES` configuration enables that mode in the existing main
service. Each route owns one reusable client and one worker; starts alternate
at a maximum of four per second overall and two per second per route. Every
search retains a ten-second minimum interval. A slow or unavailable route does
not lend its slot or searches to the other route.

The initial `assign-once` configuration persists only the 20/20 search IDs in
the existing database. Pausing searches or restarting does not rebalance them;
new searches require an explicit assignment review. Production retains its
96-item pages and full matching pipeline, whereas the benchmark used 20-item
pages, so its resource usage is not a production cost forecast.

Proxy credentials remain private runtime configuration. Each client has its own
anonymous guest cookies, fixed proxy and connection pool, with environment proxy
discovery and redirects disabled. Account cookies and the authenticated browser
are not used. The existing matching, unresolved-check retries, durable deduplication
and final alert gates remain in the production pipeline.

Provider cooldowns and gradual recovery remain shared and survive restarts. The
ten-second interval is the healthy target, not a promise during a provider hold
or network outage. The mode adds no Railway service, replica or Chromium process.
The original direct mode remains the default when fixed routes are not configured.
Fixed-route rate limits and transport failures wait at least 60 seconds, with
longer provider Retry-After values taking precedence. Proxy-specific holds
remain attached to their assigned route and are persisted without credentials.

### Shorter repeats for lightly used routes

The repeat floor now follows the busiest route's active searches at the same two
requests per second per proxy: 20 searches need ten seconds, 14 need seven, and
ten or fewer repeat every five. Five seconds is the hard floor. An owner target
above that floor still wins, so the saved interval must also be lowered. Route
assignments, the twenty-search limit, cooldowns and Retry-After are unchanged.

## Home delivery

`MSJ_FAST_HOME_ALERTS=1` enables the existing deferred-media delivery path for
verified Home photo cards with a durable pending photo job. The initial message
contains the listing link and purchase controls; the same message receives its
photos afterwards. Preview/test cards and alternate receipt transports retain
their existing path. Home freshness, pause, account, route, budget and lease
checks still apply at the final send. Shared copies retain their photo and group
purchase controls. Telegram pacing and Retry-After are unchanged; ambiguous
read/write failures still use the existing retry policy.

Unchecked cards without a known exclusion retain eligibility to use a due Home
refresh slot after their first three seconds. This includes cards whose category
or garment description is incomplete; those still require full listing
verification. Previously, local account contention, a short burst or an
unrecognized garment clue could strand them until the next ordinary detail
allowance. New cards retain sorting priority, the original verification deadline is unchanged,
and a substituted detail request replaces a Home request. Expired cards and
rechecks cannot use this allowance; provider backoffs and purchase priority
continue to apply.

## Offer browser

Only a due offer that needs a new conversation prepares one blank disposable
Chromium before acquiring the account lock. No account cookies, proxy
credentials or marketplace navigation are supplied during preparation. After
the lock and current configuration check, the freshly loaded account session
is passed to a new browser context for one inquiry. A prepared browser expires
after 30 seconds and is never reused after receiving a session. The worker
keeps at most one browser and remains compatible with older callers.

Authenticated navigation and inquiry work remain serialized. Purchase priority,
identity verification, cookie persistence and uncertain-result handling remain
in force. New timing logs separate startup, navigation and lock holding.

The private browser skips non-navigation image, media and font GETs after the
existing host/method checks. Documents, scripts, CSS, API calls and account
refresh retain their existing handling. This saves unused resource work; it
does not remove the duration of the authenticated inquiry itself.

A process-shared, account-scoped advisory handoff gives an active Home
read/parse/detail sequence up to three seconds before a due new inquiry takes
the account. Waiting occurs outside the account lock and checks purchase
priority throughout. Each due send slot has at most three seconds of cumulative
actual waiting: unused time survives scan-only turns, while repeated Home polls
or a busy account cannot replenish it. The previous wall-clock deadline could
expire between a scan-only turn and the later inquiry, incorrectly discarding
the unused handoff allowance. Home releases its marker after the first eligible
detail attempt, on expiry/error/pause/account change, and automatically on
process exit. The marker stores no credentials and adds no database writes or
marketplace requests. An inquiry already in flight still finishes under the
exclusive account lock.

## Order discovery

Invalid identifier/date rows are excluded individually and counted in scan
evidence. Valid rows on the page commit, and existing pending verification can
continue. Invalid rows never create message jobs; corrected rows can be
reconsidered on later scans. The exact target order must still pass strict
identity/date and conversation checks immediately before sending. Storage
failures still surface instead of being mistaken for bad source rows.

## Rollout and verification

Deploy the browser commit first, then the main application with the Home flag.
Keep one replica of each existing service; do not apply unrelated staged
Railway changes. Check deployment SUCCESS, ordinary live search coverage,
cooldowns, Home acceptance and photo completion, offer sends and order scans.
Offline regressions cover final send gates, same-message enrichment, purchase
priority, stop/payment controls, browser expiry and malformed-row isolation.
No real purchase is needed for validation. Successful payment latency requires
a naturally occurring authorized purchase and is not established by these tests.
