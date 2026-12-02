# Secondary read-only UI integration

The backend and SQLite remain authoritative. The facade permits only explicit read operations. The original management API retains its permissions. Both interfaces share the trusted transport boundary, so a caller with access to the original API retains that access. Separate access restrictions require an independent origin or credential policy.

| Section / feature | Required information or operation | Existing backend support | Missing | UI behavior | Later dependency |
| --- | --- | --- | --- | --- | --- |
| Weekly traffic | Coherent rolling 7–84-day totals and buckets | Calendar-month subject/path aggregates and latest counter baselines; monthly retention is 12 months | Daily history and period-wide client cardinality | Period reports unavailable; monthly values keep their calendar-month labels | Authoritative interval accounting contract |
| Client traffic history | Historical interval totals, peaks and connections | Monthly subject totals and latest counters | Day/week series, peaks and period connection counts | Unsupported fields unavailable | Existing accounting owner supplies interval history |
| DNS/domain statistics | Query history and measured traffic attribution | Runtime routing/domain sets for policy enforcement | Durable query history and per-domain traffic | Unavailable; no fabricated zeroes | Separately scoped collection/privacy design |
| Live diagnostics | Run health checks, Ping or diagnostic jobs | Existing operational actions | Permission in this read-only UI | Actions disabled; existing observations only | Explicit write-capable workflow |
| VPN latency | Stored automatic/manual observation and freshness | Existing observations and preferences | Fresh evidence when missing/stale | Unknown and stale remain distinct from failure | Existing probe owner supplies observations |
| VPN management | Select server, change auto preference, priority or routing | Existing mutation APIs | Permission in this interface | Values read only; controls disabled | Separate authorized write scope |
| Subscriptions | Add/delete/refresh/apply, provider and schedule edits | Existing subscription/job owners; some schedules are global | Permission and uniform per-source schedule contract | Read public saved state; actions disabled | Existing owners and separately scoped write UX |
| External modules/connections | Configure, enable, check, apply or remove | Existing module and connection records | Uniform capability and verification data for every module | Public inventory only; unsupported fields unknown | Stage 6.4 module contracts |
| Rules/Re-filter | Save/apply or update sources | Existing rule generation/update jobs | Permission in this interface | Read summaries; actions disabled | Existing rule owner |
| Egress IPs | Cached DIRECT/VPN address with freshness | Operational endpoints may initiate probes | Guaranteed cached-only contract | Unavailable; no probe | Existing owner publishes cached observations |
| Health/native proof | Timestamped component proof | System/database/module read models and separate proof owner | Complete proof tuple in each summary | Explicit states only; no fabricated timestamps or native PASS | Existing health and native-proof contracts |
| Events | Complete sanitized history | Bounded recent event read model | Complete history and secure audit credentials | Public operational projection; sensitive details excluded | Existing pagination and admission contracts |
| Client details | Identity, address, times, routing | Existing inventory | Fingerprint and some activity timestamps may be absent | Only supported persisted fields | Existing inventory owner |
| Static entry | Independent secondary frontend | Existing atomic UI publication and static serving | Requires deployment of the combined UI release | /ui-next/; /api/v2/ui-next/ redirects there; original root preserved | Normal qualified deployment |
| Synthetic lab | Demo database | dev-ui/lab is an isolated fixture | Production authority | Lab is never a runtime backend | None |

No new tables, collectors, DNS tracking, migrations or scheduling are part of this integration. UI examples and standalone demonstration state must never substitute for unavailable backend data in integrated mode.

## Verification and deployment boundary

The secondary facade uses existing stored read models with SQLite read-only sessions. It exposes explicit projections rather than arbitrary forwarding to management endpoints. Direct requests to mutation methods under that facade are rejected. UI capabilities contain no mutation methods; disabling controls is an additional UX safeguard.

The original management UI and its writable API remain available. This is the explicitly selected same-origin deployment model; URL paths alone cannot revoke the browser's access to another management endpoint. No identity or authorization claim is derived from a Referer header.

Runtime health, probe success and native acceptance remain separate. A successful inventory read is not a fresh health check. Missing values and timestamps are unavailable rather than measured zeroes or current-time observations.

The source checkout contains a lab and demonstration assets for independent development. The deployed secondary interface publishes only its entry HTML and static assets, always installs the read-only adapter before application initialization, and suppresses demonstration fallback when real reads fail.
