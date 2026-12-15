# Runtime Flow

## Manual Startup

1. Administrator runs install/setup or starts systemd units.
2. `fwrouter-api.service` runs core host preflight and starts `uvicorn` after `network-online.target`.
3. Optional managed runtimes such as `fwrouter-mihomo.service` and `fwrouter-xray.service` run runtime preflight checks and start containers when installed/enabled.
4. FastAPI startup executes `bootstrap_backend()`.
5. Backend creates state/log/runtime directories, initializes SQLite, cleans stale jobs, syncs subjects, and restores live routing contour when needed.

## `fwrouter-api.service` Startup

1. `ExecStartPre=/usr/local/libexec/fwrouter/fwrouter-boot-preflight.sh`.
2. Preflight checks `/dev/net/tun`, `nft`, `ip`, state directories, `rt_tables.d`, and sysctl.
3. `uvicorn fwrouter_api.main:app` starts.
4. FastAPI startup calls `bootstrap_backend()`, registers job handlers, starts maintenance, starts watchdog, and starts runtime convergence.

Before startup recovery completes, host traffic is in temporary direct-safe bootstrap mode. This is expected and must be visible in status rather than treated as an unknown routing mode.

## Restart And Reload

Backend restart can leave live kernel dataplane running while selector state or SQLite reporting drifts. Startup recovery restores Mihomo selector state and reapplies intended routing when live mode differs from persisted intent.

After startup/apply, backend may best-effort build precompiled global profiles for `direct`, `selective`, and `vpn`. This does not change live state; it reduces later global mode switch latency when stamps are fresh.

## Stop

- `fwrouter-api.service` stops backend and internal schedulers.
- `fwrouter-mihomo.service` and `fwrouter-xray.service` stop Docker containers.
- Live nftables and policy-routing state are not cleared directly by stop units; backend apply/rollback logic owns that state.

## Runtime Convergence

`runtime_convergence_scheduler` periodically checks drift. It should use a lightweight DNS selective status probe first. If selective status is healthy, it records `dnsmasq.skipped=true` and `preflight_action=skip_reconcile_status_ok` instead of running heavy `dnsmasq` reconcile. If status is unhealthy or the probe fails, it can run full DNS/rules reconcile.

## Runtime Health

The active `vpn_dataplane` registration declares logical-group state and refresh
capabilities. Core obtains operations through `runtime_adapter_operations()`.
When native state and refresh are both available, manual ping, Ping All,
background coverage, effective-member observation, and selector checks import
normalized runtime evidence. Otherwise those paths use the local delay-probe
fallback. They do not run both probe backends for the same runtime path.

Imported member evidence preserves the runtime result timestamp and records the
adapter, evidence source, probe reason, and lane in `evidence_json`. Logical
latency is valid only for the freshly observed effective member.

The 60-second active observation imports only the runtime effective member;
the bounded member scheduler owns broad member inventory refresh. Passive state
observation does not update group probe outcome. Explicit group probes persist
their latest `success`, `timeout`, `transport_error`, or `runtime_missing`
outcome separately from member health. A failed group request never synthesizes
individual member failures. Topology projections include health reason, source,
timestamp, freshness, state breakdown, and latest group probe outcome.

Selector ranking uses fresh canonical effective-member health and latency when
that evidence exists. Existing `server_ping_state` remains a fallback only when
canonical topology/evidence is absent; manual-only checks cannot qualify an
automatic candidate. Priority weights and on-demand checks keep their existing
behavior.

## Manual VPN watchdog check (v1 proposal)

`POST /api/v2/watchdog/vpn/check` delegates to `watchdog.run_vpn_watchdog_check`.
The route rejects `allow_switch=true` without `confirm_switch=true` before runtime
selection (`error.code=WATCHDOG_SWITCH_CONFIRMATION_REQUIRED`, empty data).
Otherwise `ok` mirrors `data.watchdog.ok`; the outcomes below are in `data.watchdog`,
not the envelope error. Permission to switch is not evidence of a switch.

Core selects the active `vpn_dataplane` adapter. A ready external replacement for
Mihomo takes priority; its controller uses the connection's own target and
capabilities, never Mihomo's selector. External selector support requires
`source.capabilities.supports_selector_api` and both state and failover URLs.
It does not provide a per-target quality probe.

| Active target, no recent successful ping | Manual outcome with switching confirmed |
| --- | --- |
| Enabled Mihomo, running, traffic attempts and successful target probe | `healthy`, no switch |
| Enabled Mihomo reports not configured, or external selector state read raises an I/O error | Adapter ready but controller not ready: `ok=false`, `runtime_unavailable`, `error_code=WATCHDOG_RUNTIME_UNAVAILABLE`; requested switch permission retained, no action |
| External without selector support, idle | `no_failure_no_traffic`, no probe |
| Same external runtime, traffic attempts | `external_runtime_active`; `external_runtime_ready` describes readiness, not measured quality |
| External selector state identifies a target, traffic attempts | `selection_deferred`, `active_check.error_code=WATCHDOG_PROBE_UNAVAILABLE`; no failover request |

The last three cases report `allow_switch=false`. None changes Core's selection
fence. These are manual decisions, not automatic recovery or native path proof.

## External VPN contour and manual Core selection

A ready external Mihomo replacement can satisfy global VPN policy preflight
without verified egress. Its selector URLs and capability belong to the external
controller, not to Core's selector operations. With switch confirmation and
complete caller-supplied attribution (not authentication), `POST /api/v2/selector/vpn-auto/switch`
returns HTTP 200, `ok=false`, `error=null` and `data.selector.error_code=VPN_RUNTIME_HEALTH_UNAVAILABLE`:
the built-in external adapter exposes no Core health operation. There is no
managed fallback, external failover or selection write. Readback is unconfirmed,
route change is unknown and the post-check does not run.

**External replacement identity (v1 readback).** Core resolves each runtime role
separately. The normalized connection ID, not a shared system ID, keys visibility.
The Mihomo replacement requires a ready transparent-port contour. The Xray
replacement requires a configured controller or health-check URL; URL presence
does not verify that runtime. An explicit `false` hides either owner. For legacy
non-boolean values, the VPN resolver tests literal false while the explicit-client
resolver uses truthiness. This describes saved-state readback, not a registration
input, control grant, or proof of working egress.

## Adapter boundary evidence map (v1)

The current registry resolves two roles: `vpn_dataplane` (managed Mihomo or an
external transparent contour) and `explicit_client_runtime` (managed Xray or an
external explicit-client replacement). Core retains authority over its own
routing and selector; external selectors remain provider-owned.
A ready contour is not switch permission, functional health, or egress proof.
Tailscale is a separate ingress provider, not a runtime role. See
[component ownership](ARCHITECTURE.md#component-relationships).

**Versions and authority.** v1 labels this map, not a wire ABI. `/api/v2` names
the HTTP surface; `event_contract.EVENT_SCHEMA_VERSION = 2` belongs to the event
envelope. `server_layout.SERVER_LAYOUT_CONTRACT_VERSION` versions the server
layout and Core apply/routing manifests, not the adapter registry or HTTP.
The internal registry normalizes a replacement before updating its matching
`(role, adapter_id)` registration. Failed normalization leaves the previous
registration intact; this is not a concurrency guarantee or an external plugin ABI
([`test_runtime_registry_allows_role_implementation_switch`](../../backend/tests/test_runtime_adapters.py)).
Ordinary recent events and the [loopback CLI reads](../API_AND_CLI.md#cli--runner-entrypoints)
use the existing trusted-host boundary. `X-Request-ID` is caller correlation;
`X-FWRouter-Request-ID` is a server marker, not admission. The separate
[secure events read](../SECURE_EVENT_READING.md) uses registry Bearer `events.read`
and client-kind transport checks. It exposes verified attribution only from
validated server-origin context; legacy remains unverified. Its read-only browser
POST grants no write authority. Page and resource bounds are not request-rate
limits, and the CLI's socket timeout is not a wall-clock budget.

| Evidence boundary and entrypoint | Representative executable cases |
| --- | --- |
| Manual Watchdog (`POST /api/v2/watchdog/vpn/check` route function) and the Core selector API: a ready external contour or a controller read failure does not authorize a Core switch. The unmanaged restart service refuses external/none without changing selection. Direct route/service tests are not HTTP or E2E; external preview/NOOP is not an applied change. | [`test_ready_external_vpn_contour_does_not_authorize_core_selector_switch`](../../backend/tests/test_modules_lifecycle.py), [`test_manual_watchdog_runtime_authority[external-read-error]`](../../backend/tests/test_watchdog.py), [`test_unmanaged_mihomo_restart_preserves_selection[external]` and `[none]`](../../backend/tests/test_mihomo_runtime.py) |
| Absent runtime, incompatible operation, and disabled automation are distinct: a declared callable is required for selector restore; an absent or disabled selector module defers automatic work before runtime or probes. | [`test_member_ping_runtime_capability_contract[absent]`](../../backend/tests/test_logical_topology.py), [`test_selector_restore_requires_declared_callable_apply_selector[undeclared]` and `[missing]`](../../backend/tests/test_selector.py), [`test_startup_selector_restore_requires_callable_inventory[missing]`](../../backend/tests/test_selector.py), [`test_disabled_selector_defers_automatic_work_before_runtime_or_probes[disabled]` and `[missing]`](../../backend/tests/test_selector.py) |
| Explicit-client replacement and independent identities: hiding or losing a compatible endpoint affects only that role. Distinct connections can share a system ID. The registry writer rejects a second enabled claim on one external VPN replacement target; this is not an inventory guarantee for legacy records. In a temporary registry with synthetic CHECK/APPLY, disabling the transparent owner makes a separate DRY_RUN fail CHECK without changing published artifacts or the explicit-client owner. This does not prove authorization, live traffic, or concurrent egress. | [`test_external_runtime_ownership_preserves_connection_and_role_boundaries`](../../backend/tests/test_runtime_adapters.py), [`test_global_vpn_apply_keeps_external_explicit_owner_independent`](../../backend/tests/test_apply_pipeline.py) |
| Tailscale inventory observation versus per-subject intent: sharing a peer ID does not share policy across connections. A scoped subject does not borrow a provider-wide observation; unconfirmed remains unknown. An offline peer alone does not establish an admission defect. | [`test_tailscale_inventory_evidence_stays_separate_from_scoped_subject_intent`](../../backend/tests/test_subject_inventory.py) |
| Trusted-host readback keeps absent intent distinct from DIRECT. External Connections CRUD and Rules save/apply reach the ordinary audit summary: registry audit references are hashed and omit configuration values, visibility is separate from registry CRUD, and an unchanged active set adds no activation audit even if the apply job completes. A pre-publication refusal retains the prior active set. | [`test_routing_show_reads_serialized_state[missing-intent]`](../../backend/tests/test_config_cli.py), [`test_external_registry_audit_tracks_only_configuration_and_redacts_values`](../../backend/tests/test_admin_audit_events.py), [`test_external_registry_http_keeps_sibling_connections_and_typed_audit_separate`](../../backend/tests/test_admin_audit_events.py), [`test_manual_rules_http_links_draft_and_terminal_apply_to_typed_audit`](../../backend/tests/test_admin_audit_events.py) |
| External Connections draft preview does not save or probe the active runtime. Interval collectors of the same provider keep independent due times; one returned failure does not stop another due connection, and heartbeat updates stay scoped to the connection. | [`test_external_vpn_xray_replacement_contract_endpoint`](../../backend/tests/test_ui_state.py), [`test_two_interval_external_collectors_isolate_failure_and_retry`](../../backend/tests/test_ui_state.py) |
| `fwrouter clients summary` counts client states within one sample of up to ten non-deleted subjects, limited before client classification. Only aggregate counts are printed. The existing API can run its usual observations on a cache miss, including active DNS. This is not a complete inventory or network diagnosis. | [`test_clients_summary_reads_serialized_subject_sample`](../../backend/tests/test_config_cli.py) |
| Rules Full Update (`POST /api/v2/rules/full-update`): a returned `commit` result records promotion; a content no-op or pre-publication pipeline refusal preserves active content. A returned Mihomo refusal can follow publication. An absent result gives no publication phase. A truncated result can preserve `summary.stage` but not the complete promotion record. Terminal status by itself proves neither publication nor native apply. A content no-op can stamp metadata `success` without publication; an exception after the writer can leave that stamp on a failed job. The fixture checks the writer return and active bytes independently. There is no separate typed publication event, and file publication is not a group transaction. | [`test_rules_full_update_http_separates_file_publication_from_terminal_outcome`](../../backend/tests/test_admin_audit_events.py) |
| `GET/POST /api/v2/server-ping/active`: exact built-in Mihomo alias, or custom alias/canonical ID, must resolve to one active owner. A missing/ambiguous target or unverified health/inventory returns `MIHOMO_ACTIVE_SERVER_MISSING` or `RUNTIME_HEALTH_UNAVAILABLE` without a probe or write. | [`test_active_ping_confirms_unique_server_identity[builtin-custom-name]` and `[custom-id-alias-conflict]`](../../backend/tests/test_server_ping_sync.py) |
| Automatic Watchdog recovery uses declared callable member reselection and group refresh for managed/Mihomo descriptors; other legacy descriptors without declarations retain the callable fallback. Reselection needs matching readback; unbound refresh fails, while an owned partial failure can record telemetry without adopting a new effective member. | [`test_runtime_recovery_operations_require_declared_capability[noncallable-member]`](../../backend/tests/test_runtime_adapters.py), [`test_runtime_member_reselection_requires_matching_native_readback[after-different-member]`](../../backend/tests/test_runtime_adapters.py), [`test_runtime_health_refresh_rejects_unbound_snapshot_but_retains_owned_observation[bound-partial]`](../../backend/tests/test_runtime_adapters.py) |
| `POST /api/v2/subscription/sources/{source_ref}/provider` queues a job; its service and protocol parsers keep specialized formats. Extended settings are refused after only `get_configs`; unsupported outbounds cannot be dropped to publish a subset. | [`test_extended_protocol_settings_reject_before_mutation`](../../backend/tests/test_provider_protocol_flow.py), [`test_provider_json_cannot_publish_a_subset_with_unsupported_outbounds`](../../backend/tests/test_provider_protocol_flow.py) |
| [Job terminal outcomes](../JOB_TERMINAL_OUTCOMES.md): status and safe `job.terminal_outcome` commit together. The protected terminal projection only exposes validated server-side correlation; `terminal_commit` is not `retention_observation`, and neither proves domain apply or native effects. Ordinary jobs list and detail GETs can run stale-job cleanup, so these HTTP reads can have side effects. | [`test_sqlite_terminal_event_insert_abort_rolls_back_and_retry_succeeds`](../../backend/tests/test_job_manager.py), [`test_secure_job_terminal_event_projects_only_validated_snapshot`](../../backend/tests/test_secure_events_api.py), [`test_secure_event_read_requires_registry_scope_and_redacts_projection`](../../backend/tests/test_secure_events_api.py) |
| The Core apply pipeline passes one plan contract through CHECK and APPLY, changing only the operation. The fixture substitutes dataplane I/O; it does not prove native apply. | [`test_apply_pipeline_apply_mode_records_owned_table_success`](../../backend/tests/test_apply_pipeline.py) |
| The Mihomo service distinguishes missing, unmanaged, and missing-on-reread receipts; the explicit Xray gate can register a missing optional module without a reload. CLI status projects schema compatibility from the serialized API DTO, not by classifying a database itself. | [`test_mihomo_service_blocked_receipt_distinguishes_missing_and_lifecycle`](../../backend/tests/test_modules_lifecycle.py), [`test_missing_optional_xray_registers_on_explicit_lifecycle_gate`](../../backend/tests/test_modules_lifecycle.py), [`test_status_reads_serialized_schema_compatibility`](../../backend/tests/test_config_cli.py) |
| Startup prewarm preserves a launch error and retains a worker owner if the handle is already live after a failed start. Inert thread handles check those cases, not real scheduling. | [`test_prewarm_start_failure_preserves_lifespan_error`](../../backend/tests/test_runtime_prewarm.py), [`test_prewarm_retains_live_owner_after_start_failure`](../../backend/tests/test_runtime_prewarm.py) |

**Qualification.** Qualify an approved candidate in GitHub Actions, not on
the installed host. Verify that the run's actual commit SHA equals the reviewed
candidate ([safe deployment sequence](../INSTALL_AND_DEPLOY.md#safe-deployment-sequence)).
Use the [gate manifest](../../tests/gates/manifest.json) for routine L1 component,
L2 API/audit, and L3 integration selection. File defaults are not the exact
[qualified-child node list](../../tests/acceptance/qualified-child-scenarios.json);
pinned profiles do not establish broad version compatibility. The
[hosted inventory](../../tests/acceptance/scenarios.json) covers functional
Xray readback, Core/Mihomo selection recovery, and packet profiles,
including the named Fixed two-startup case. Push-fast and full pre-PR
qualification do not replace Release Acceptance on the exact actual Main push
or authorize rollout ([development](../../installer/README.md#a-develop-in-git),
[installed-host gate](../../installer/README.md#b-change-an-installed-host)).
These are instructions for obtaining evidence, not results or a new gate.

[Host launch and recovery](SYSTEMD.md) distinguish Core admission and preflight,
adapter readiness, and runtime readback. VPN-dependent startup recovery defers
when declared health has no operations, but can use a ready external contour
without a bundled health probe
([`test_startup_recovery_requires_adapter_health_authority[live-declared-no-ops]`
and `[intended-external]`](../../backend/tests/test_bootstrap.py)).
This map does not establish concurrent multi-egress, controlled external E2E,
strict Fixed/native proof on the installed host, or live acceptance. See
[native proof](../NATIVE_PROOF.md).

## VPN-auto Selection Ownership (Source Checkpoint)

Core owns the global `vpn-auto` selector target, `routing_global_state.active_auto_server_id`, and selection provenance. Watchdog and manual recovery provide a revision-bound decision snapshot; they do not write selection state directly. Core snapshots intent, eligibility, active/provenance, and runtime identity, then performs bounded network probes outside the shared writer guard. It reacquires the guard, revalidates the snapshot and candidate path, applies and reads back the exact target, and commits selection with a revision CAS.

If that persistence CAS misses after an exact runtime readback, Core releases the guard and takes one fresh observation snapshot. It may persist the observed target only when current Auto intent, eligibility, runtime generation, and the original confirmed selection still match; this repair performs no runtime PUT or latency probe and advances the revision with its own CAS. A newer confirmed selection or any changed snapshot leaves the request deferred, without adopting the foreign revision or replaying the old target. The selector result marks the first PUT readback as no longer current until reconciliation confirms it, and reports whether the reconciliation was confirmed or deferred.

`routing.auto_selection_revision` is a monotonic local state fence, separate from each operation UUID and excluded from generated-config fingerprints. Eligibility or runtime-generation mutations fence their local write; ordinary probe/cache telemetry and confirmed no-ops do not advance it. Refresh and provider GETs run outside the guard. Local inventory, allowlisted provider observation, and refresh metadata publication use a guarded phase that rejects superseded source snapshots. Provider GET handoffs carry only nonserialized identity/receipt metadata; provider credentials and connection material are not part of the handoff token. Stale or busy watchdog evidence is deferred, not treated as a health failure or recovery exhaustion.

Generation/publication rollback is conditional on the operation's owned revision and runtime generation. If a newer operation has won, stale restore declines before artifact writes or restart and leaves reconciliation to Core. Xray fixed-binding intent and provider-internal member ownership are unchanged.

Online control-plane database rebuild fails before backup/unlink when the existing database contains the local selection revision/provenance or an active Auto target (`DATABASE_REBUILD_SELECTION_FENCE_REQUIRED`). The monotonic fence cannot be imported from an older snapshot; an offline/atomic migration is deferred. Before any deployment step that can restart or replace a Mihomo generation, preflight must confirm the managed container ID plus `StartedAt` are readable. Reconcile and production selector apply fail closed when runtime incarnation is unavailable; test mocks do not satisfy this deployment preflight.

This is a source and isolated-test checkpoint only. The change is not deployed or live-verified; production startup, selector stability, and race absence remain unverified.

## Failure Paths

Mihomo failure: backend controller checks fail, selector restore is skipped, and runtime/apply paths may mark transparent contour not ready.

Xray failure: subscription gateway and client bindings depend on API plus Xray runtime config. Missing the configured Docker network blocks unit startup before the container starts.

Dataplane failure: `dataplane-check.sh` validates candidate/live contract. `dataplane-apply.sh` rebuilds the owned table and policy-routing state. `dataplane-rollback.sh` removes the owned table and restores last-good snapshot when available.

## Readiness Checks

- `/dev/net/tun` before Mihomo startup
- `network-online.target` and Docker readiness
- Mihomo controller `127.0.0.1:5200`
- API `127.0.0.1:5000` before subscription gateway
- Docker network `FWROUTER_DOCKER_PROXY_NETWORK` before Xray startup; default `fwrouter_proxy`

## Risks

- Treating routing DB state as direct before recovery can lose selective/vpn intent.
- Writing generated artifacts without promote/last-good discipline breaks rollback.
- Rebuilding heavy DNS/rules paths every minute creates avoidable load and service churn.
- Stale precompiled profiles must silently fall back to full rebuild.
