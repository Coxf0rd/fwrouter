# FWRouter Architecture

## Runtime contract v1 and acceptance boundaries

The following contracts apply to the trusted in-process integrations. Core owns routing
policy, persistence, transaction admission and proof. This interface grants no right to
load third-party code, read SQLite directly or expose a new listener.

| Boundary | Owner and compatibility rule | Rejection or recovery |
| --- | --- | --- |
| Registration | `services/runtime_adapters.py` keys registrations by role and adapter ID. The default for existing constructors is integer version 1. Selection publishes the registered version and capabilities. | Unsupported versions, including booleans, raise `ValueError` before replacement. A descriptor with conflicting version or capabilities yields no operations. A legacy role/ID lookup is internal only. |
| Selection and isolation | The registry chooses one registration for a role. A bound operation retains that exact object. External instances use `connection_id`, even when display IDs coincide. The external registry serializes ownership of a replacement target. | Absent owners yield `none`. Disabled external entries cannot reserve a target. A second enabled owner fails with `EXTERNAL_VPN_MODULE_TARGET_CONFLICT`. Discard a delayed observation after registration, selection or operation identity changes. |
| Configuration and lifecycle | Module settings select managed, external or absent lifecycle. The adapter owns its format and validation. Keep unsupported fields visible as errors during conversion. Only a managed owner can control its service. | An optional capability can be absent. Consumers must check the capability and method before dispatch. No implicit switch to a different implementation on failure. |
| Health and projections | `health_contract.py` defines user states. Keep freshness, readiness and source identity with observations. UI inventory reuses the subject taxonomy. Display aliases do not become stored types. | Unknown or unavailable observations cannot assert success. UI-next egress labels describe policy. Recorded application, pending state and measured traffic are separate. |
| Apply and recovery | Apply plans and manifests use `SERVER_LAYOUT_CONTRACT_VERSION`. Core owns CHECK, APPLY, native readback and rollback. Fixed recovery retains the generation, pending owner, revision and checkpoint. | Reject stale evidence. A job result or a healthy process cannot replace native proof. Preserve recovery records on an ambiguous transition. |
| API and events | The [authority matrix](../audits/stage6_1_package_g_2026-11-03/ENDPOINT_AUTHORITY_MATRIX.md) covers the local API including hidden routes. Jobs expose terminal status and `JOB_CONFLICT` separately. Event schema 2 retains historical read adapters. | [Client scopes](../../docs/API_CLIENT_REGISTRY.md) authorize only their named operations. Attribution and UI visibility grant no authority. Do not retry a mutation blindly after a conflict or lost response. |

The supported client boundary is local. Registered reads and writes share the
default [per-client quota](../../docs/API_CLIENT_REGISTRY.md#request-limits).
Job locks separately protect conflicting writes. External exposure requires
transport, rate policy and credential review before activation. Preserve the existing
route-specific admissions and the independent offline maintenance lease.

### Executable contract checks

Run from `backend/` in isolated Development with the sibling source directories
available read-only. The first group covers taxonomy, migration and recovery.
The second exercises connection, lifecycle and read-model isolation. The remaining
groups cover proof, jobs, events, client authority and UI compatibility.

```sh
python -m pytest -q \
  tests/test_runtime_adapters.py tests/test_subject_taxonomy.py \
  tests/test_subject_inventory.py tests/test_bootstrap.py \
  tests/test_control_plane_transfer.py tests/test_external_provider_registry.py \
  tests/test_external_source_observations.py tests/test_modules_lifecycle.py \
  tests/test_state_projection_module_runtime.py tests/test_state_projection_xray_runtime_binding.py \
  tests/test_state_projection_subjects.py tests/test_health_contract.py \
  tests/test_apply_pipeline.py tests/test_apply_orchestrator.py \
  tests/test_native_proof.py tests/test_fixed_mode_recovery.py \
  tests/test_network_contract.py tests/test_job_manager.py \
  tests/test_event_contract.py tests/test_endpoint_authority_inventory.py \
  tests/test_api_client_registry.py tests/test_api_client_attribution.py \
  tests/test_secure_events_api.py tests/test_presentation_client_list_admission.py \
  tests/test_ui_next_readonly.py
```

All selected cases must pass. Report skips separately. Branch qualification,
Main release evidence and live packet verification remain separate gates.
The independent adapter and SDK belong to Stage 8A.

## Actual backend source boundary — 2026-11-03

This section describes the current source on `stage6/backend-completion`; it
makes no claim of main integration, installation or current production state.
The [Stage 6.1 closure report](../audits/stage6_1_package_g_2026-11-03/REPORT.md)
contains reviewed source identities and actual test/CI receipts. The single
active plan is the owner-local `/решения/roadmap/fwrouter/ROADMAP.md`; the
versioned roadmap is a historical snapshot. Earlier dated target/checkpoint
blocks below retain their historical meaning.

- HTTP composition remains a trusted-local native API with route-specific
  scoped admissions and public subscription capabilities. Attribution is not
  authority. The complete [endpoint matrix](../audits/stage6_1_package_g_2026-11-03/ENDPOINT_AUTHORITY_MATRIX.md)
  records those different surfaces; current deployed proxy exposure is not
  established by source loopback defaults.
- SQLite schema 27 owns durable intent. Only explicit bootstrap/private-candidate
  initialization creates an absent file. Existing files are admitted without
  reseeding or automatic repair; historical DDL transitions are retired. Two
  exact existing legacy schema-27 profiles are retained, with their documented
  historical FK limitations. [Package E](../audits/stage6_1_package_e_2026-11-03/REPORT.md)
  defines the support floor, WAL/transaction, backup/import and recovery boundaries.
- Domain apply/generation owners retain revisions, CAS/fencing, native publication,
  checkpoint transitions, last-good and forward recovery. Extracted planning,
  observation, checkpoint/fingerprint and result components do not become new
  writers. The Xray coordinator is still substantial; physical modularization
  and completely enforced layer separation are not achieved claims.
- [Package F](../audits/stage6_1_package_f_2026-11-03/REPORT.md) makes lifecycle
  coordination explicit over the existing process owners. Settings, jobs,
  schedulers and observation caches remain one process/state-root lifetime.
  Seven independent scheduler policies share only worker bookkeeping; prewarm
  keeps its distinct admission owner. Cache TTL never becomes native proof or
  a universal loader deadline.
- [Finding dispositions](../audits/stage6_1_package_g_2026-11-03/FINDING_DISPOSITIONS.md)
  distinguish resolved seams, retired support, partial architecture work and
  deferred trust/availability residuals. A green CI receipt alone closes none
  of those architecture questions.

The Package G qualification follow-up excludes the stateful settings workspace
from opportunistic startup/Apply prewarm. That workspace's Xray status loader
can synchronize persistent module state; it remains an explicit UI/API read
path, with its existing cache TTL and invalidation. Background prewarm keeps
its existing owner, cancellation and other projections/profile compilation.
This prevents an incidental module-state write from invalidating a concurrent
Mihomo generation snapshot. The fingerprint, CAS/native fences and rejection
of legitimate concurrent status/intent changes remain intact. See the Package G
report for controlled reproduction and source-versus-qualified acceptance.

The original [CI design](/решения/roadmap/fwrouter/designs/STAGE6A_UNIFIED_CI_TEST_ARCHITECTURE.md)
uses the historical 6A label. The [roadmap](../ROADMAP.md) assigns CI and test
architecture to Stage 6.2. Stage 6A covers measured performance and the
server-wide Compose and service ownership audit.

## Historical approved target architecture — 2026-10-20 (planned, not extraction acceptance)

FWRouter Core is a standalone **native Debian/systemd control plane**, not a
Docker workload. Core alone owns routing authority, authorized user intent,
policies, durable state, apply/reconcile, revisions/CAS and recovery. Its own
startup and supported headless administration must not require UI, Docker,
Xray or Mihomo. These are approved target contracts; the existing coupled
implementation and historical component descriptions below are not proof
that every absence scenario is already qualified.

Control clients (UI, API applications and normal API-first CLI), runtime
adapters, observation/telemetry modules and external integrations have distinct
roles and may require different interfaces. UI is planned as an independently
installed/updated Docker frontend, with no direct Core SQLite or native-runtime
access. Strict local offline maintenance remains a separate privileged path;
normal management uses the same authorization, jobs, fencing, proof and audit
contracts. Public API exposure requires a separate security design.

Stage8 defines small versioned boundaries; Stage8A provides registry, SDK,
capabilities, compatibility and integration contract tests **before Stage7**
physical extraction. Third-party code defaults to an external process, without
arbitrary privileged execution or writes to Core SQLite. Common contracts do
not require common internal implementations. Subscription formats, protocols,
provider APIs, runtime configuration and lifecycle stay separate specialized
adapters. No mandatory global canonical subscription/config model or universal
parser is approved; unsupported fields cannot be silently discarded.

The 2026-10-20 design below guides the Stage 6A ownership audit.
Migration requires separate approval and recovery qualification.

> Stage6A designs independent Compose projects by functional group, rather than
> one server-wide stack or necessarily one project per container. Core and
> host-critical networking/Rescue/administrative access stay independent of
> Docker. Physical server-wide migrations wait for stable contracts, extraction
> and applicable host/recovery qualification; unrelated service migration is not
> a Stage7 dependency. Late telemetry is a separate Go/Docker module with scoped
> collectors and bounded delivery/backpressure/retention; it has no routing,
> Core SQLite or intent authority. Core is not being migrated to Go.

Mandatory VPN stays fail-closed, explicit/protected DIRECT is preserved,
UNKNOWN is distinct from DOWN, and SUCCESS requires applicable fresh native
proof. Last-good, identities/credentials, ownership and crash/recovery fences
remain authoritative. Rescue, SSH, DNS/DHCP, Tailscale and strongSwan retain
independent lifecycle and administrative access. See the [active roadmap](../ROADMAP.md)
for entry/exit criteria, dependencies and evidence limitations. This decision
authorizes documentation only: no module implementation, Stage5 or production
operation follows automatically.


`fwrouter` is the control-plane and dataplane wrapper for Linux host network routing. Its core owns global network mode, selective/VPN rules, SQLite intent/state, and kernel state through `nftables`, `ip rule`, `ip route`, and `sysctl`. `mihomo`, `xray`, Docker, and external ingress/egress runtimes are optional integrations layered onto the routing core.

## Main Components

- `fwrouter-api` in `/opt/fwrouter-api`
  Purpose: FastAPI backend, SQLite intent/state storage, apply/reconcile job orchestration, runtime/API diagnostics.
- `mihomo` runtime
  Purpose: optional managed egress dataplane adapter, controller on `127.0.0.1:5200`, mixed listener, transparent TProxy/listener contour.
- `xray` runtime
  Purpose: optional managed proxy runtime and client subscriptions; not the owner of host policy routing.
- external integrations
  Purpose: user-managed network services that bring client-plane traffic, egress endpoints, or identity into FWRouter. Concrete connections are persisted in the `external_connections` registry and keyed by stable `connection_id`. A connection declares its role (`external_management`, `external_vpn_module`, `external_network_source`, `display_only`) and data delivery mode (`api_push`, `http_poll`, `command_probe`, `file_read`). External ingress providers are registry contracts/templates: transport remains outside FWRouter lifecycle control, while concrete connection instances are created through UI/API or one-time upgrade migration. Generated state, collector runtime state, probe cache, and imported external-ingress subjects must stay scoped to the concrete `connection_id`.
- `systemd` units
  Purpose: boot ordering, persistence, timers, preflight, restart behavior.
- `dnsmasq` host service
  Purpose: LAN DNS/DHCP and DNS-answer materialization into FWRouter-owned
  nft timeout sets for domain-aware selective routing. FWRouter owns a minimal
  systemd drop-in so dnsmasq restarts after runtime nftset failures.
- libexec scripts in `/usr/local/libexec/fwrouter`
  Purpose: apply/check dataplane, wait for readiness, collect traffic, run the Xray gateway, and watch Docker inventory events.

## Persistent Config

- `/etc/systemd/system/fwrouter-*.service`
- `/etc/systemd/system/fwrouter-*.timer`
- `/etc/sysctl.d/99-fwrouter-routing.conf`
- `/etc/iproute2/rt_tables.d/fwrouter.conf`
- `/opt/fwrouter-mihomo/docker-compose.yml`
- `/opt/fwrouter-xray/docker-compose.yml`
- `/opt/fwrouter-api/.env`
- SQLite state `/var/lib/fwrouter-v2/fwrouter.db`

## Generated Configs

- `/var/lib/fwrouter-v2/generated/dataplane/*.json`
- `/var/lib/fwrouter-v2/generated/dataplane/applied-manifest.json`
- `/var/lib/fwrouter-v2/generated/dataplane/profiles/{direct,selective,vpn}.json`
- `/var/lib/fwrouter-v2/generated/mihomo/config.yaml`
- `/var/lib/fwrouter-v2/generated/mihomo/config.next.yaml`
- `/var/lib/fwrouter-v2/generated/mihomo/contours.json`
- `/var/lib/fwrouter-v2/xray/config.json`

## Runtime State

- live `nftables` table `inet fwrouter_v2`
- live `ip rule` entries for fwmarks
- live `ip route` entry in table `100`
- runtime dirs `/run/fwrouter-v2` and `/var/lib/fwrouter-v2/state`
- Docker containers `fwrouter-mihomo` and `fwrouter-xray`

## Component Relationships

- `fwrouter-api.service` starts after `network-online.target`, runs core `ExecStartPre` preflight, then backend startup.
- Managed runtime units such as `fwrouter-mihomo.service` and `fwrouter-xray.service` are enabled only when their components are installed.
- Runtime integrations are tracked in `modules.lifecycle_mode`: `managed` means FWRouter owns the lifecycle and may write runtime configs or restart units/containers, `external` means FWRouter may probe/use an already existing service but must not manage its lifecycle, and `none` means the integration is absent. Mihomo/Xray are the bundled managed runtime paths; external ingress providers remain external-only with no FWRouter-managed `start/stop/restart`. The UI is an install component, not a runtime module.
- The built-in `subscription` and `selector` desired-state switches govern automation, not manual operations or service installation. A disabled, missing or unmanaged subscription module skips a new periodic refresh before download; manual refresh and explicit VPN-enable workflows remain available, and an already admitted refresh may finish. A disabled or missing selector defers watchdog/subscription-initiated global VPN selection before probing and is rechecked under the existing writer guard before a selection mutation, including provider fallback admission. Manual selection, recovery and independently controlled provider-member repair retain their existing permissions. These switches do not stop timers or containers; `apply_state=clean` records the effective automation flag, not native runtime acceptance.
- Runtime adapter selection is role-based: `runtime_adapters.py` maps roles such as `vpn_dataplane` and `explicit_client_runtime` to registered adapter implementations and capabilities. Logical health, ping, effective-member observation, and selector checks use the active `vpn_dataplane` operations from this registry. An adapter with native logical-group state plus a refresh operation owns health probing for its paths; otherwise the existing local delay probe is the only probe backend.
- Selector, logical topology and provider runtime identity reads acquire a descriptor and operations together through `active_runtime_with_operations()`. A missing selection yields no operations. The registry checks the selected registration by object identity before and after invoking its factory. Replacing it under the same ID invalidates that lookup. Callers still need their own revision and runtime identity checks before publishing asynchronous results.
- Watchdog keeps the selected VPN registration on its controller, outside the adapter data returned by the API. Member reselection and group health refresh use that registration. If it is replaced, Watchdog rejects the stale result and stops the remaining refresh calls. External selector reads, failover requests and confirmation reads also check registration identity. Losing the registration invalidates the response and stops further requests. A POST already sent may have taken effect even if its result cannot be confirmed. Legacy descriptor-only controllers retain their existing lookup behavior.
- Runtime capability declarations belong to `services/runtime_adapters.py`. Registration accepts lists, tuples, sets and frozen sets of nonblank strings, normalizes names once and rejects invalid replacements before publishing them. Selector, startup selector recovery, health snapshots and logical probes require exact capability names in the resolved descriptor. Mappings, bare strings and mixed collections grant no capabilities. The compatibility path for a missing declaration in legacy external VPN recovery does not apply to a malformed declaration or to managed/Mihomo recovery.
- Clean database bootstrap creates only core module rows. Optional provider/runtime rows such as `xray` and `tailscale` are created on explicit user/API action or preserved during migration when they carry real user state.
- Backend startup through `bootstrap_backend()` prepares the backend foundation and can restore `dnsmasq`, selector state and the live dataplane. `FWROUTER_STARTUP_RECOVERY_ENABLED` gates the recovery/apply phase, including DNS reconcile and its possible configuration, capture-rule and service changes; disabling it leaves foundation/database admission intact. Global preflight separately reports capabilities across routing modes and supplies LAN-interface inputs to nftables rendering, including when the current global mode is direct.
- The current native API composition is process-owned: `create_app()` creates a FastAPI surface but not separate settings, JobManager, cache, scheduler, or runtime-state owners. The supported service model is one API process over one configured state-root lifetime. `Settings.paths` still derives from the existing environment dynamically; switching that environment while active work is in progress is not a supported isolation or reconfiguration operation. The fixed host maintenance lease remains rooted independently of those selected paths. `main.py` holds that lease around `ApplicationLifecycle` through the established shared 14-second cooperative shutdown budget. Core intent remains in SQLite; live-probe and read-model caches remain volatile observations invalidated by their current mutation owners.
- Automatic startup selector recovery checks the registered VPN adapter and its declared selector capabilities under the existing shared writer guard. Bundled Mihomo recovery requires a present `enabled`/`managed` VPN module; absent, disabled or unmanaged bundled runtime is skipped before controller calls. Other registered ready selector-capable adapters retain their managed/external contract. Explicit manual selector recovery remains separate.
- `subject_policy.py` validates both user and admin mode changes before staging. Only LAN and managed external ingress clients in global mode accept user overrides. Rejected requests fail the job while preserving the previous subject state and any pending recovery.
- Clearing a subject server override uses the existing effective-mode predicate shared with assignment: DIRECT/disabled routes clear durable metadata without issuing a Mihomo selector mutation; VPN/selective routes retain selector application and failure handling. Existing response diagnostics and read-only capability observations are unchanged. This is a bounded boundary correction, not qualification of every Core-only host scenario.
- Xray read-model health is not applicable only for an unconfigured integration: no module row, non-deleted Xray clients, binding/handoff resources, active or unverified generation-owner record, config artifact or generation checkpoint. This case retains the Xray entity with `not_configured`/`not_applicable` evidence rather than reporting a failed or verified healthy runtime. Any registered module (including disabled/external), client, residual artifact or ambiguous resource state retains existing runtime checks. A valid completed generation marker without a workflow is historical evidence, not an active runtime dependency.
- Generic `auto`/`fixed` server-mode changes skip managed Mihomo pre-reconcile only for a clean desired/applied DIRECT baseline without a VPN module, effective client dependency or retained runtime/recovery resource. Client modes use the existing policy resolver over durable unbounded subject rows and active user overrides; unused server inventory or an override on a DIRECT path alone does not require VPN. Any configured VPN module preserves reconciliation, including manual proxy-listener use not represented by client inventory. The existing Core Apply pipeline, shared writer guard, commit and read-only capability observations are unchanged.
- VPN read-models and server-mode apply reuse the applicability owned by `runtime_adapters.py`: `vpn_policy_requires_runtime()` resolves global and scoped demand from durable policy, while `vpn_runtime_not_configured()` additionally checks declared adapters and retained runtime/recovery resources without executing adapter resolvers. Core-only pending metadata is not VPN demand; the apply owner separately retains its settled-state guard. Unconfigured observations have no controller probe or fabricated timestamp and remain unknown/not-applicable, not verified healthy. Unavailable or unverified required egress cannot become in-sync/healthy. Selective intent remains a conservative possible VPN dependency; optimizing DIRECT-only selective rules requires separate applied-rule/native evidence. Core-owned live policy checks remain independent and mandatory. Configured external/custom adapters stay applicable; their observation source follows the selected role as described below.
- VPN health read-models resolve the selected registration once and use its declared health operation through the existing read-only cache, retaining typed cache values shared with selector readers. Observations bind adapter/registration/operations identity and reject a changed selection after asynchronous capture. The existing external-unready to managed fallback policy is unchanged. External transport readiness alone does not establish functional health or selection: unsupported/unavailable health and missing required readback remain UNKNOWN without fabricated timestamps or targets. Actual custom target IDs are not Mihomo-normalized; stale bundled module errors remain separate from selected-role health. Raw descriptor endpoints and custom exception text are not published. Core native policy readback and independent external-path proof remain mandatory; these read-model observations do not qualify a custom/native integration.
- Managed Xray startup reconcile prunes generated `vpn-auto-*` identities only when persisted subscription state is `status=success` with `last_success_at`. Failed or unconfigured inventory skips this prune while retaining public-profile reconciliation. Successful vpn-auto materialization is followed by final Mihomo reconciliation and verified public-snapshot promotion.
- Successful subscription inventory apply also reconciles generated Xray `vpn-auto-*` identities, including a refresh whose Mihomo candidate is already current. Partial provider failures retain last-good inventory; all-provider failure does not enter runtime apply. Snapshot promotion remains after final Mihomo verification.
- Backend startup starts the subject inventory scheduler; it periodically creates `subject_inventory_sync` jobs for Docker/Host so the UI does not depend on manual sync.
- Backend startup starts two runtime health lanes: active observation runs about
  every 60 seconds for the current active logical server's effective member
  path, while the bounded
  logical-member probe scheduler continues its roughly five-minute rotating
  all-member sweep. Both use the generic runtime adapter and persist latency,
  health, source, checked timestamp, and freshness; UI reads do not probe.
- The router summary is authoritative for displayed routing source (`auto` or
  `manual`). VPN-auto
  server-table latency comes from `topology.effective_latency_ms` for the
  effective runtime member; manual ping state remains a separate check result.
  Healthy groups without latency use an explicit no-data fallback.
- After two confirmed watchdog traffic failures, recovery asks the generic
  runtime adapter to reselect the current logical-group member and requires a
  persisted path/target/decision-keyed phase (`member_reselect_pending`,
  `traffic_verifying`, `full_refresh_pending`, or `logical_reselect`). A later distinct
  authoritative response-traffic observation completes internal recovery;
  a later stalled observation proceeds to full refresh of vpn-auto logical
  groups/members before the existing selector chooses a new logical server.
  Latency is not a switching trigger.
- Backend startup starts the external collector scheduler, but it does not poll `api_push` or manual connections; collectors run only for enabled external connections with `refresh_mode=interval`.
- `external_vpn_module` may own one active dataplane/explicit-client replacement per `replacement_target`; `external_network_source` and `external_management` allow multiple instances of the same provider.
- The runtime apply pipeline writes generated artifacts, generates Mihomo config, and calls libexec scripts for `nftables` and policy routing.
- The read-only reconcile framework compares SQLite intent, apply/execution state, runtime observation, and projection state for modules, subjects, Xray, routing, VPN, and watchdog. It does not own repair and does not change Tailscale, SSH, ACLs, firewall/nftables, routes, network units, or runtime configs.
- The events framework keeps typed audit/operational/diagnostic models compatible with legacy writers while centralizing a versioned event envelope, recursive credential sanitization and bounded payload metadata. HTTP request IDs flow through contextvars; `JobManager` explicitly snapshots the safe context in a separate job column and restores it in worker threads. Technical JSONL records retain event IDs, with deterministic IDs for legacy records lacking one. API startup re-scrubs configured operational and technical JSONL after database bootstrap so cleanup still runs when an installer has already advanced the schema without service log-path configuration.
- The diagnostic framework aggregates SQLite schema/integrity checks, state projection, reconcile results, typed event summary, and separately labeled historical technical failures/recovery events into the read-only `GET /api/v2/diagnose`/`fwrouter diagnose` report. Historical failures do not change current health status.
- The optional `integrations/homeassistant` source consumes existing routing/selector APIs and the safe `/api/v2/ui/router-summary` projection. Its installer component copies two files into the external HA config tree only; HA lifecycle and reload/restart remain operator-owned.
- Typed event DTOs and direct typed writer calls require a non-empty `event_code`; the envelope is schema version 2 and the initial Core catalog covers common audit/apply, health, routing, and recovery codes. It carries category, severity, component, and correlation context. Legacy writers and rows retain `event_type` as an explicitly marked compatibility code without a database migration. UI titles resolve through code and structured reason/error dictionaries, with text translation limited to marked legacy projections. Future Mihomo, Xray, and Tailscale events remain namespaced within their module boundaries.
- Public `/health` and `/system/summary` responses omit local filesystem paths and SQLite exception text. Safe stable error codes/messages are returned publicly; exception details remain in server-side diagnostics.
- Background prewarm after startup/apply builds short-lived in-memory caches and precompiled global dataplane profiles for fast global mode activation.
- `fwrouter-xray-sub-gateway.service` exposes a separate HTTP endpoint on `172.18.0.1:5055` and proxies subscriptions into the API.
- `fwrouter-docker-subject-events.service` listens to `docker events` and triggers fast Docker-only inventory sync through the local API; the periodic backend scheduler remains the fallback.

## Privileges

- root or equivalent privileges are required for `nft`, `ip`, `sysctl`, and systemd unit installation. Managed Mihomo/Xray runtime installs additionally require Docker Compose and `/dev/net/tun`.
- the `mihomo` container needs `NET_ADMIN`, `NET_RAW`, and `/dev/net/tun`.
- the backend must not store ephemeral runtime state in persistent configs as source of truth.

## Main Failure Points

- `network-online.target` does not guarantee that required interfaces, Docker, and local ports are ready.
- missing `/dev/net/tun` for managed runtime units
- missing configured Docker network for `xray`; default is `fwrouter_proxy`, with `FWROUTER_DOCKER_PROXY_NETWORK=proxy_net` available for legacy deployments
- `dnsmasq` nftset materialization failures under high DNS churn
- drift between SQLite intent and live kernel dataplane after reboot or partial failure
- invalid generated `mihomo` config or unavailable controller `127.0.0.1:5200`
- duplicate `ip rule` entries if current idempotent apply/rollback logic is broken

## Rules and Routing Administration Events (2026-09-27)

- Persistent manual-rule draft changes, successful changed manual active-set applies, and changed global routing settings use the existing typed audit writer. Audit values contain rule hashes/counts or safe routing scalars; they never contain full rule text, source URLs, or runtime payloads. Identical draft saves emit no new draft audit. An unchanged active set emits no new activation audit, but its apply job still reports completion or failure separately.
- External Connections registry mutations audit changes by a hashed connection ID, independently of sibling connections with the same system ID. Display visibility and preview are not registry changes. Request IDs correlate audit entries with requests; they do not verify actor identity.
- Global mode, global server mode, selective default, and fixed global server selection are audited at the SQLite intent mutation transaction. Fixed server references are hashed. Runtime apply outcome remains a separate operational event; automatic full-update/scheduler refresh is not an administrative audit action.
- Manual-apply operational journal entries use a safe allowlist while the existing job/API result remains compatible. Raw rule text is not written to the operational journal.
- The rules UI distinguishes active last-good metadata from the latest draft/apply attempt. It labels rules applied only when the existing typed `/state/rules` projection confirms `in_sync`; a later failed/pending attempt does not erase a confirmed last-good set, while drift or absent typed confirmation remains unconfirmed.
- Draft save stages SQLite state and audit before replacing the draft file. A SQL refusal leaves the draft unpublished; a file error before replacement rolls back the SQL changes. Replacement still precedes SQLite commit, so this is not crash or commit-failure atomicity across the file and database. Existing dnsmasq reconcile warning/rollback semantics are unchanged.

## Health / Journal contract clarification — 2026-09-29

External subject presence is evidence, not persistent intent. Fresh explicit offline/missing remains warning; unknown/expired provider observation alone has no overall impact. Independent execution failure/runtime drift remains visible. Journal snapshots retain sanitized event-time names in the existing event envelope; current legacy name lookup is identified as current. Exact full-event reads use existing SQLite/JSONL adapters, and UI loads full Diagnostics/event evidence only on advanced disclosure. Actor attribution from a caller remains unverified and is presented separately from source. No schema, routing, repair, or parallel health/event model is introduced.


## Protocol integration boundary — 2026-09-29

Subscription endpoints use the existing adapter with a small immutable match/normalize/validate integration contract. The initial VLESS REALITY definition describes supported import formats, security validation and honest runtime/export capabilities. Native Xray provider-egress projection is not implied by Xray JSON import or local inbound VLESS profile export. Canonical Health/latency remains owned by the active runtime adapter after successful apply. [Protocol integration contract](PROTOCOL_INTEGRATIONS.md) records the current foundation and the separate full-protocol migration follow-up.

Mihomo generation uses a private string-safe YAML dumper to preserve ambiguous string scalar types across Python and native Go YAML resolvers. Actual numeric and boolean fields retain their types. Native candidate validation remains the acceptance boundary; no provider values are rewritten to repair serialization.

## Provider evidence and recovery boundary — 2026-10-04

Provider bindings and write-only credentials are scoped by `source_ref`; provider API availability, provider-reported remote member state, and local VPN/apply/connectivity evidence are separate. Timeout, unreachable, 5xx, 429, missing status, and ambiguous results are UNKNOWN. They do not establish remote DOWN or authorize a selector switch. Emergency Direct is a temporary effective override that preserves desired VPN and provider intent. Recovery probes run outside the shared writer guard, then revalidate intent/revision/runtime incarnation/eligibility before apply/readback and connectivity-verified re-entry. Source commit `30a43a0`, targeted L0–L5 tests, standard backend/docs deployment, and bounded safe live checks are complete. Production real-fault, Provider PATCH, and actual Emergency Direct/re-entry acceptance remain open; the pre-deploy scheduled refresh failure remains unreset and unattributed. See the canonical roadmap, [test/deploy evidence](/srv/fwrouter/knowledge/audits/emergency_direct_provider_recovery_2026-10-04/REPORT.md), and [live evidence](/srv/fwrouter/knowledge/audits/emergency_direct_provider_recovery_2026-10-04/LIVE.md).


### Current CI and deferred CD boundary — 2026-10-08

The next active milestone is **Test Architecture & CI Stabilization**; the phased plan is [CI_STABILIZATION_AND_GATED_CD.md](CI_STABILIZATION_AND_GATED_CD.md). Use GitHub-hosted Actions only; no self-hosted runner or project-owned test VM. Operational Performance Fixes remain PAUSED/BLOCKED until full application staging acceptance, then Stage 5 and the remaining canonical order follow. CD is deferred until a separate decision; production deployment remains manual through the existing installer. External telemetry/metrics and traffic accounting stay late after extraction and DB/architecture stabilization.
