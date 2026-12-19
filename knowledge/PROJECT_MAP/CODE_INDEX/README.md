# Code Index

## Current backend navigation — 2026-11-03

This index locates source responsibilities; a historical `/opt` heading or
generated flattened filename in an older card is not an import path, deployed
revision or live acceptance receipt. Backend source lives in
`backend/fwrouter_api/`; its supported installed package lives under
`/opt/fwrouter-api/fwrouter_api/`. Use actual source before modifying a card.
The dated descriptions below remain navigation/history, not a second roadmap.

| Current responsibility | Source owner | Review contract |
|---|---|---|
| HTTP/lifespan composition | `main.py`, `services/application_lifecycle.py` | Fixed host lease outside injected lifecycle; process-owned default services. |
| API admission | `presentation_client_list_admission.py`, `secure_event_read_admission.py`, `control_plane_import_admission.py` | Distinct per-surface credentials/scopes/leases; correlation is not authority. |
| DB connection/admission | `db/connection.py`, `db/schema_state.py` | Schema 27, no-create observation, explicit fresh initialization; no historical DDL runner. |
| Schema read cache | `services/database_schema_read_model.py` | Service-owned observation, not a DB→services dependency. |
| Ordinary event summaries | `services/ordinary_event_read_model.py` | Bounded read projection; secure events retain separate admission/projection. |
| Apply/Mihomo | `apply_orchestrator*`, `mihomo_config*`, `mihomo_reconcile.py` | Downward internal bindings plus deliberate compatibility aliases; one mutation owner. |
| Xray generation | `xray_subscription_service.py`, checkpoint/fingerprint, planning/observation/views/staging components | One publication/recovery coordinator; leaves do not acquire settlement authority. |
| Scheduler lifetime | `services/worker_lifecycle.py` and seven scheduler facades | Separate tick policies, retained live handles; prewarm has its own owner. |
| Read-model single-flight | `services/live_probe_cache.py` | TTL/invalidation/fences, fail-fast own-flight reentry, caller-owned loader deadline. |
| Gateway HTTP boundary | `host/libexec/fwrouter/fwrouter-xray-sub-gateway.py` | Narrow capability paths; joined disposable HTTP tests under `installer/tests/`. |

The [endpoint matrix](../../audits/stage6_1_package_g_2026-11-03/ENDPOINT_AUTHORITY_MATRIX.md),
[all twelve finding dispositions](../../audits/stage6_1_package_g_2026-11-03/FINDING_DISPOSITIONS.md)
and [closure report](../../audits/stage6_1_package_g_2026-11-03/REPORT.md) connect
these owners to current evidence and limitations. Canonical planning remains
owner-local at `/решения/roadmap/fwrouter/ROADMAP.md`. The [repository mirror](../../ROADMAP.md)
assigns CI and test architecture to Stage 6.2 and measured performance and
the server-wide Compose audit to Stage 6A.

Здесь лежат точечные описания ключевых файлов проекта. Индекс покрывает файлы, которые влияют на boot persistence, dataplane, generated configs, system orchestration и API entrypoints.

Рекомендуемый порядок чтения:

1. `opt_fwrouter_api_fwrouter_api_main_py.md`
1a. `backend_fwrouter_api_services_application_lifecycle_py.md`
1b. `backend_fwrouter_api_services_worker_lifecycle_py.md`
2. `opt_fwrouter_api_fwrouter_api_services_bootstrap_py.md`
3. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_py.md`
4. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_constants_py.md`
5. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_jobs_py.md`
6. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_results_py.md`
7. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_state_py.md`
8. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_drift_py.md`
9. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_pipeline_py.md`
10. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_commits_py.md`
10a. `opt_fwrouter_api_fwrouter_api_services_core_intent_py.md`
11. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_public_py.md`
12. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_handler_common_py.md`
13. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_global_handlers_py.md`
14. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_subject_handlers_py.md`
15. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_server_handlers_py.md`
16. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_rules_handlers_py.md`
17. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_dispatch_py.md`
18. `opt_fwrouter_api_fwrouter_api_services_apply_py.md`
19. `opt_fwrouter_api_fwrouter_api_services_apply_context_py.md`
20. `opt_fwrouter_api_fwrouter_api_services_apply_results_py.md`
21. `opt_fwrouter_api_fwrouter_api_services_apply_plan_py.md`
22. `opt_fwrouter_api_fwrouter_api_services_apply_manifest_py.md`
23. `opt_fwrouter_api_fwrouter_api_services_apply_hot_swap_py.md`
22. `opt_fwrouter_api_fwrouter_api_services_maintenance_py.md`
23. `opt_fwrouter_api_fwrouter_api_services_runtime_convergence_py.md`
24. `opt_fwrouter_api_fwrouter_api_services_runtime_convergence_scheduler_py.md`
24a. `opt_fwrouter_api_fwrouter_api_services_xray_vpn_auto_pending_py.md`
25. `opt_fwrouter_api_fwrouter_api_services_apply_versions_retention_py.md`
26. `opt_fwrouter_api_fwrouter_api_services_jobs_retention_py.md`
27. `opt_fwrouter_api_fwrouter_api_services_state_retention_py.md`
28. `opt_fwrouter_api_fwrouter_api_services_dataplane_global_py.md`
28a. `opt_fwrouter_api_fwrouter_api_services_network_contract_py.md`
29. `opt_fwrouter_api_fwrouter_api_services_dataplane_nft_py.md`
29a. `opt_fwrouter_api_fwrouter_api_services_dataplane_nft_constants_py.md`
29b. `opt_fwrouter_api_fwrouter_api_services_dataplane_nft_sets_py.md`
29c. `opt_fwrouter_api_fwrouter_api_services_dataplane_nft_chains_py.md`
29d. `opt_fwrouter_api_fwrouter_api_services_dataplane_nft_render_py.md`
29d.1. `backend_fwrouter_api_services_docker_policy_py.md`
29e. `opt_fwrouter_api_fwrouter_api_services_dataplane_nft_artifacts_py.md`
30. `opt_fwrouter_api_fwrouter_api_services_global_mode_profiles_py.md`
31. `opt_fwrouter_api_fwrouter_api_services_mihomo_config_py.md`
31a. `backend_fwrouter_api_services_mihomo_serialization_py.md`
31a.1. `backend_fwrouter_api_services_mihomo_config_yaml_py.md`
31b. `backend_fwrouter_api_adapters_protocol_integration_py.md`
32. `opt_fwrouter_api_fwrouter_api_services_mihomo_config_rules_py.md`
33. `opt_fwrouter_api_fwrouter_api_services_mihomo_config_proxies_py.md`
34. `opt_fwrouter_api_fwrouter_api_services_mihomo_config_status_py.md`
35. `opt_fwrouter_api_fwrouter_api_services_mihomo_config_validation_py.md`
33. `opt_fwrouter_api_fwrouter_api_services_mihomo_reconcile_py.md`
34. `opt_fwrouter_api_fwrouter_api_services_mihomo_reconcile_fingerprint_py.md`
35. `opt_fwrouter_api_fwrouter_api_adapters_mihomo_py.md`
35. `opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_handlers_py.md`
36. `opt_fwrouter_api_fwrouter_api_services_rules_py.md`
37. `opt_fwrouter_api_fwrouter_api_services_rules_state_py.md`
38. `opt_fwrouter_api_fwrouter_api_services_rules_state_store_py.md`
39. `opt_fwrouter_api_fwrouter_api_services_rules_state_selective_py.md`
40. `opt_fwrouter_api_fwrouter_api_services_rules_state_files_py.md`
41. `opt_fwrouter_api_fwrouter_api_services_rules_state_metadata_py.md`
42. `opt_fwrouter_api_fwrouter_api_services_rules_state_readmodel_py.md`
43. `opt_fwrouter_api_fwrouter_api_services_rules_compile_py.md`
44. `opt_fwrouter_api_fwrouter_api_services_rules_artifacts_py.md`
45. `opt_fwrouter_api_fwrouter_api_services_rules_jobs_py.md`
46. `usr_local_libexec_fwrouter_dataplane_apply_sh.md`
47. `etc_systemd_system_fwrouter_api_service_md.md`
48. `opt_fwrouter_api_fwrouter_api_services_runtime_py.md`
48a. `opt_fwrouter_api_fwrouter_api_services_state_projection_py.md`
48b. `opt_fwrouter_api_fwrouter_api_services_state_projection_types_py.md`
48c. `opt_fwrouter_api_fwrouter_api_services_reconcile_py.md`
48d. `opt_fwrouter_api_fwrouter_api_services_events_py.md`
48d.1. [Ordinary event read model](backend_fwrouter_api_services_ordinary_event_read_model_py.md)
48e. `opt_fwrouter_api_fwrouter_api_services_diagnostics_py.md`
49. `opt_fwrouter_api_fwrouter_api_services_subject_policy_py.md`
50. `opt_fwrouter_api_fwrouter_api_services_scoped_egress_py.md`
51. `opt_fwrouter_api_fwrouter_api_services_servers_py.md`
52. `opt_fwrouter_api_fwrouter_api_services_server_inventory_py.md`
52a. `opt_fwrouter_api_fwrouter_api_services_logical_topology_py.md`
52b. `opt_fwrouter_api_fwrouter_api_services_member_probe_scheduler_py.md`
53. `opt_fwrouter_api_fwrouter_api_services_server_state_py.md`
54. `opt_fwrouter_api_fwrouter_api_services_server_global_selection_py.md`
55. `opt_fwrouter_api_fwrouter_api_services_server_subject_overrides_py.md`
56. `opt_fwrouter_api_fwrouter_api_services_server_preferences_py.md`
57. `opt_fwrouter_api_fwrouter_api_db_connection_py.md`
57a. `opt_fwrouter_api_fwrouter_api_db_schema_state_py.md`
57b. `opt_fwrouter_api_fwrouter_api_services_database_schema_read_model_py.md`
58. `opt_fwrouter_api_fwrouter_api_jobs_manager_py.md`
58a. `opt_fwrouter_api_fwrouter_api_services_maintenance_scheduler_py.md`
58b. `opt_fwrouter_api_fwrouter_api_services_active_observation_scheduler_py.md`
58c. `opt_fwrouter_api_fwrouter_api_services_subject_inventory_scheduler_py.md`
59. `opt_fwrouter_api_fwrouter_api_services_control_plane_transfer_py.md`
60. `opt_fwrouter_api_fwrouter_api_services_control_plane_transfer_common_py.md`
61. `opt_fwrouter_api_fwrouter_api_services_control_plane_transfer_export_py.md`
62. `opt_fwrouter_api_fwrouter_api_services_control_plane_transfer_source_py.md`
63. `opt_fwrouter_api_fwrouter_api_services_control_plane_transfer_validation_py.md`
64. `opt_fwrouter_api_fwrouter_api_services_control_plane_transfer_plan_py.md`
65. `opt_fwrouter_api_fwrouter_api_services_control_plane_transfer_import_py.md`
65b. `backend_fwrouter_api_services_control_plane_import_admission_py.md`
65a. `opt_fwrouter_api_fwrouter_api_services_core_intent_py.md`
66. `opt_fwrouter_api_fwrouter_api_routes_system_py.md`
66a. `opt_fwrouter_api_fwrouter_api_routes_state_py.md`
66b. `opt_fwrouter_api_fwrouter_api_routes_reconcile_py.md`
66c. `opt_fwrouter_api_fwrouter_api_routes_events_py.md`
66d. `opt_fwrouter_api_fwrouter_api_routes_diagnose_py.md`
67. `opt_fwrouter_api_fwrouter_api_routes_servers_py.md`
68. `opt_fwrouter_api_fwrouter_api_routes_rules_py.md`
69. `opt_fwrouter_api_fwrouter_api_routes_xray_py.md`
70. `opt_fwrouter_api_fwrouter_api_services_xray_bindings_py.md`
71. `opt_fwrouter_api_fwrouter_api_services_xray_client_state_py.md`
72. `opt_fwrouter_api_fwrouter_api_services_xray_status_py.md`
73. `opt_fwrouter_api_fwrouter_api_services_xray_runtime_state_py.md`
74. `opt_fwrouter_api_fwrouter_api_services_xray_common_py.md`
75. `opt_fwrouter_api_fwrouter_api_services_xray_clients_py.md`
76. `opt_fwrouter_api_fwrouter_api_services_xray_materialize_py.md`
77. `opt_fwrouter_api_fwrouter_api_services_xray_subscription_service_py.md`
77a. `backend_fwrouter_api_services_native_proof_py.md` — [operator contract](../../NATIVE_PROOF.md)
77b. `backend_fwrouter_api_services_xray_admission_config_proof_py.md`
77c. `backend_fwrouter_api_services_xray_generation_checkpoint_py.md`
77d. `backend_fwrouter_api_services_xray_generation_fingerprint_py.md`
78. `opt_fwrouter_api_fwrouter_api_services_live_probe_cache_py.md`
78a. `opt_fwrouter_api_fwrouter_api_services_external_ingress_py.md`
78b. `opt_fwrouter_api_fwrouter_api_services_external_provider_registry_py.md`
78c. `opt_fwrouter_api_fwrouter_api_services_external_connections_registry_py.md`
79. `opt_fwrouter_api_fwrouter_api_services_ui_state_py.md`
80. `opt_fwrouter_api_fwrouter_api_services_ui_state_common_py.md`
81. `opt_fwrouter_api_fwrouter_api_services_ui_state_settings_py.md`
82. `opt_fwrouter_api_fwrouter_api_services_ui_state_clients_py.md`
83. `opt_fwrouter_api_fwrouter_api_services_ui_state_inventory_py.md`
84. `opt_fwrouter_api_fwrouter_api_services_ui_state_summary_py.md`
85. `opt_fwrouter_api_fwrouter_api_services_ui_display_settings_py.md`
86. `opt_fwrouter_api_fwrouter_api_services_ui_display_settings_common_py.md`
87. `opt_fwrouter_api_fwrouter_api_services_ui_display_settings_store_py.md`
88. `opt_fwrouter_api_fwrouter_api_services_ui_display_settings_display_py.md`
89. `opt_fwrouter_api_fwrouter_api_services_ui_display_settings_guides_py.md`
90. `opt_fwrouter_api_fwrouter_api_services_ui_display_settings_external_py.md`
91. `opt_fwrouter_api_fwrouter_api_services_ui_text_py.md`
92. `opt_fwrouter_api_fwrouter_api_services_ui_state_logs_py.md`
93. `opt_fwrouter_api_fwrouter_api_services_subject_groups_py.md`
94. `opt_fwrouter_api_fwrouter_api_services_watchdog_runtime_state_py.md`
95. `opt_fwrouter_api_fwrouter_api_services_watchdog_traffic_signal_py.md`
96. `opt_fwrouter_api_fwrouter_api_services_watchdog_active_quality_py.md`
97. `opt_fwrouter_api_fwrouter_api_services_watchdog_status_py.md`
98. `opt_fwrouter_api_fwrouter_api_services_watchdog_failure_state_py.md`
99. `opt_fwrouter_api_fwrouter_api_services_watchdog_decision_logs_py.md`
100. `opt_fwrouter_api_fwrouter_api_services_watchdog_result_helpers_py.md`
101. `opt_fwrouter_api_fwrouter_api_services_watchdog_scheduler_py.md`
102. `opt_fwrouter_api_fwrouter_api_services_watchdog_flow_deps_py.md`
103. `opt_fwrouter_api_fwrouter_api_services_watchdog_manual_flow_py.md`
104. `opt_fwrouter_api_fwrouter_api_services_watchdog_auto_flow_py.md`
105. `opt_fwrouter_api_fwrouter_api_services_watchdog_auto_active_quality_flow_py.md`
106. `opt_fwrouter_api_fwrouter_api_services_watchdog_auto_stall_flow_py.md`
107. `opt_fwrouter_api_fwrouter_api_services_watchdog_flows_py.md`
108. `opt_fwrouter_api_fwrouter_api_services_vpn_runtime_control_py.md`
109. `opt_fwrouter_ui_static_js_mode_switching_md.md`
110. `opt_fwrouter_ui_static_js_fwrouter_ui_action_js.md`

## Быстрая карта доменов

- startup/boot: `main.py`, `application_lifecycle.py`, `bootstrap.py`, `runtime_prewarm.py`, `worker_lifecycle.py`, all existing scheduler owners, systemd unit docs
- apply/dataplane: `apply_orchestrator.py` facade, `apply_orchestrator_*`, `apply.py`, `apply_context.py`, `apply_results.py`, `apply_plan.py`, `apply_manifest.py`, `apply_hot_swap.py`, `dataplane_*.py`, `dataplane_nft.py` facade plus `dataplane_nft_{constants,sets,chains,render,artifacts}.py`, `adapters/dataplane.py`, libexec `dataplane-*.sh`
- [Core recovery metadata](usr_local_libexec_fwrouter_dataplane_snapshot_state_py.md): `host/libexec/fwrouter/dataplane-snapshot-state.py`
  supports existing apply/rollback, without owning intent or native proof.
  See [Core snapshot recovery](../../CORE_SNAPSHOT_RECOVERY.md).
- [Host traffic collector API wrapper](host_libexec_fwrouter_traffic_collect_api_sh.md): readiness gate before the timer submits traffic collection.
- policy/routing: `subject_policy.py`, `scoped_egress.py`, `servers.py` facade, `server_state.py`, `server_global_selection.py`, `server_subject_overrides.py`, `server_preferences.py`, `routing_manifest.py`, `dataplane_global.py`, `network_contract.py`, `core/network_defaults.py`
- runtime adapters/selector: `runtime_adapters.py` maps roles to active runtime
  implementations; `selector.py` selects `vpn-auto` through the active
  `vpn_dataplane` adapter interface
- Mihomo: `adapters/mihomo.py`, `services/mihomo*.py`, `mihomo_config_rules.py`, `mihomo_config_proxies.py`, `mihomo_config_status.py`, `custom_servers.py`
- Xray/subscription: `xray.py` facade, `xray_clients.py`, `xray_materialize.py`, `xray_subscription_service.py`, `xray_bindings.py`, `xray_client_state.py`, `xray_status.py`, `xray_runtime_state.py`, `xray_subscription.py`, `xray_handoff.py`, `subscription.py`, `subscription_pipeline.py`, `subscription_refresh_job.py`, `subscription_profiles.py`, `subject_groups.py`
- provider-managed subscription: `adapters/provider_base.py`, `adapters/stealthsurf.py`, `db/provider_managed.py`, `services/provider_adapters.py`, `services/provider_managed.py`, `services/provider_jobs.py`, and `services/provider_recovery.py`; source behavior and its source-only deployment boundary are documented in [PROVIDER_MANAGED_FOUNDATION.md](../PROVIDER_MANAGED_FOUNDATION.md)
- external ingress: `external_provider_registry.py` stores provider contracts; `external_ingress.py` reads them through taxonomy helpers, runs read-only probes only for registered connections, and normalizes provider payloads into external-network subjects
- rules/DNS: `rules*.py`, `dnsmasq.py`, `rules_sources.py`, `rules_artifacts.py`
- UI/read-only state models: `ui_state.py` facade, `ui_state_common.py`, `ui_state_settings.py`, `ui_state_clients.py`, `ui_state_inventory.py`, `ui_state_summary.py`, `state_projection.py`, `state_projection_types.py`, `ui_display_settings.py` facade and `ui_display_settings_*`, route docs, `opt_fwrouter_ui_static_js_mode_switching_md.md`
- read-only reconcile: `reconcile.py`, route `routes/reconcile.py`, CLI `fwrouter reconcile check`
- events model: `events.py`, route `routes/events.py`, compatibility alias from `logs.py`
- read-only diagnostics: `diagnostics.py`, route `routes/diagnose.py`, CLI `fwrouter diagnose`
- maintenance/retention/logs: `maintenance.py`, `maintenance_scheduler.py`, `member_probe_scheduler.py`, `runtime_convergence.py`, `runtime_convergence_scheduler.py`, `jobs_retention.py`, `logs.py`, `logs_retention.py`, `state_retention.py`, `apply_versions_retention.py`
- watchdog: `watchdog.py` is the public facade; `watchdog_flows.py` is the compatibility flow facade; `watchdog_manual_flow.py` and `watchdog_auto_flow.py` own manual/automatic orchestration; `watchdog_auto_active_quality_flow.py` and `watchdog_auto_stall_flow.py` own large automatic decision branches; `vpn_runtime_control.py` owns provider-independent active-target/probe/failover boundary; helper modules own status, persistent `watchdog_state`, debounce/cooldown, traffic signal analysis, active-server quality checks, decision logs, result DTOs, and scheduler lifecycle
- transfer/database/admin: `control_plane_transfer.py` facade and `control_plane_transfer_*`, `database_admin.py`, `schema_state.py`, `database_schema_read_model.py`, `server_layout.py`
- tests: `tests/conftest.py` отвечает за изоляцию pytest от live dataplane/runtime state
- systemd timer wrappers outside `/opt/fwrouter-api`: `usr_local_sbin_fwrouter_subscription_refresh_job.md`, `usr_local_sbin_fwrouter_jobs_retention_dry_run.md`

## Coverage check

Для механической проверки, что у каждого Python/shell файла внутри `/opt/fwrouter-api` вне `tests/` есть карточка:

```bash
python3 - <<'PY'
from pathlib import Path
root = Path('/opt/fwrouter-api')
docs = Path('/решения/PROJECT_MAP/CODE_INDEX')
missing = []
for p in sorted(root.rglob('*')):
    if not p.is_file() or p.suffix not in {'.py', '.sh'}:
        continue
    if any(part in {'.venv', '__pycache__'} for part in p.parts):
        continue
    rel = str(p.relative_to(root))
    if rel.startswith('tests/'):
        continue
    name = ('/opt/fwrouter-api/' + rel).strip('/').replace('/', '_').replace('.', '_').replace('-', '_') + '.md'
    if not (docs / name).exists():
        missing.append(rel)
print('\\n'.join(missing))
print('missing_count', len(missing))
PY
```

Manual diagnostics are documented by `opt_fwrouter_api_fwrouter_api_services_manual_check_py.md`; the same index also covers external observations, health contracts, state snapshots, and subject proxy diagnostics.

- [Atomic installer UI publication](installer_ui_publication_py.md): prepared immutable UI trees, atomic active pointer and retained previous release.
- [Installer component lock](installer_component_install_lock_py.md): shared serialization for backend/UI installer operations and direct UI publication.
- [Selective host publication](installer_host_publication_py.md): fixed two-file CAS publication of the boot preflight helper and API unit under the exclusive installer lock.
- [Local deployment command](installer_local_deploy_py.md): root-selected clean local checkout, read-only check, and single-host apply through the existing installer and lifecycle owners.
- [Safe backend recovery artifact](installer_safe_recovery_py.md): tracked backend artifact verification and isolated staging through the exact installer dependency closure.


## CI evidence lifecycle

`tests/gates/evidence_bundle.py` owns bounded evidence packaging and offline validation; existing `parallel_ci.py` and `aggregate_hosted.py` remain qualification authorities. `.github/workflows/test-gates.yml` preserves the stable required check and publishes complete successful evidence only after strict aggregation. CI V3 expands execution visibility through manifest-owned routine shards and independent native profile jobs. See [artifact lifecycle contract](../../../docs/CI_ARTIFACT_LIFECYCLE.md). No production, recovery or routing owner is introduced.

## CI V3 execution ownership

`tests/gates/routine_shards.py` validates deterministic suite ownership, exact node inventories, disjoint coverage and canonical report reconstruction; it is not a second baseline or native qualification authority. `tests/gates/gate.py` and `backend/tests/gate_plugin.py` collect bounded execution evidence. The workflow schedules isolated runners; `aggregate_hosted.py` still owns strict native/hosted eligibility. See [CI V3 design and qualification](../../../docs/CI_V3.md). L6 restructuring is implemented on a separately authorized stacked PR B branch; exact-head L6 execution, offline bundle replay, independent review and actual-main integration remain separate pending gates.

## Parallel L6 full regression

`.github/workflows/test-full-suite.yml` defines the separate scheduled/manual L6 workflow. `tests/gates/l6_ci.py` validates the exact trigger/source scope, complete producer set, repeat count, native inputs, strict aggregation, safe recovery and replayable L6 bundle. It reuses `routine_shards.py`, `parallel_ci.py`, `aggregate_hosted.py`, `evidence_bundle.py` and `visibility_report.py`; it does not create another baseline authority or deployment path. L6 uses eight logical jobs expanded to 19 hosted runner jobs, with eight routine shards capped at four concurrent runners and two independent repeats for each hosted/provider/packet role. L7 is excluded; branch evidence is non-promotional and the bundle always denies deployment eligibility. See [L6 workflow contract and current qualification status](../../../docs/CI_L6.md). Exact-head GitHub execution and bundle replay remain pending for this stacked implementation.

### Manual deployment prerequisite contract

`installer/tests/fixtures/manual-deployment-contract.json` and `installer/tests/test_manual_deployment_contract.py` describe and test the public UI-only trust/data contract; neither executes or qualifies the private root wrapper. [Backend prerequisite](../../../docs/MANUAL_DEPLOYMENT_BACKEND_PREREQUISITE.md) documents the separately authorized old-source lifecycle stop, new-source CAS transfer, existing backend installer and genuine owner-backed native readiness boundary. [Operator contract](../../../docs/MANUAL_VERIFIED_DEPLOYMENT.md) preserves private execution-closure approval and disposable-host qualification as independent gates. No public planner or CI result grants deployment authority.

PR35 native-proof prerequisite correction: `native_proof.canonical_nft_table` includes owned named counter declarations and preserves stable semantics while ignoring volatile values; existing packet legacy-startup qualification checks the exact stateless reader and Core owner receipt. This creates no receipts, deployment authority or parallel owner. See [native proof contract](../../NATIVE_PROOF.md).

Native proof counter compatibility: `native_proof.canonical_nft_table` retains owned named counter declarations in its semantic digest; the existing packet startup qualification checks exact stateless readback against the Core owner receipt. No receipt backfill or new state owner is introduced. See [native proof contract](../../NATIVE_PROOF.md).


Native proof logical selection: `backend/fwrouter_api/services/native_proof.py`
resolves selected logical VPN groups through existing durable runtime mappings;
`backend/tests/test_native_proof.py` covers supported generated groups and
missing/altered/ambiguous evidence. See `knowledge/NATIVE_PROOF.md`.


### Stage 5 — bounded WAL-safe database-admin backup

`backend/fwrouter_api/services/database_admin.py:backup_database_file` owns the existing snapshot API; its SQLite helper performs read-snapshot online copying, content/integrity/FK validation and private no-replace publication. This does not change selection/rebuild admission or create a backup/recovery subsystem. See [contract](../../../docs/DATABASE_BACKUP.md) and the registered disposable SQLite regression suite `backend/tests/test_database_backup.py`. Deployment, real restore and host/L7 qualification remain separate.

### Stage 5 — control-plane restore extension (qualification pending)

- [Import file preparation](backend_fwrouter_api_services_control_plane_import_files_py.md): prepared files become selected through existing SQLite rules-state references.
- [Lifecycle-held exclusion](backend_fwrouter_api_services_maintenance_lifecycle_admission_py.md): supported-process leases, durable interrupted-operation gate and scoped offline authority.
- [Publication/retry/exclusion contract](../../../docs/CONTROL_PLANE_RESTORE_CONTRACT.md): current source extension, separate from historical admission-only CI results.

### Stage 5 client-list presentation field

- `backend/fwrouter_api/services/ui_client_list_settings.py`: existing-row field owner, strict decode/CAS and transfer incarnation handling.
- `backend/fwrouter_api/services/presentation_client_list_admission.py`: narrow protected verifier and request-scoped presentation grant; independent from maintenance admission.
- `backend/fwrouter_api/services/config_cli.py`: API-first fixed-endpoint conditional client; no database fallback.
- `ui/static/js/fwrouter-client-list-setting.js`: memory-only explicit unlock/edit/conflict controller.
- [Source contract](../../../docs/CLIENT_LIST_CONFIGURATION.md): qualification and activation boundaries.

### Stage 5 — host-owned API client registry (registry-origin source package)

- `backend/fwrouter_api/services/api_client_registry.py`: protected registry,
  policy leases, credential identity, strict canonical origin syntax, explicit
  pre-selector origin CAS and durable cutover/fence contract.
- `backend/fwrouter_api/services/api_client_registry_admin.py`: bounded root
  credential provisioning, pre-selector bootstrap and origin update operations;
  no online enrollment or API fallback for a missing selector.
- `backend/fwrouter_api/services/presentation_client_list_admission.py`: scoped
  registry-backed presentation admission, preserving legacy pre-cutover mode and
  independent maintenance authority.
- [Source and activation contract](../../../docs/API_CLIENT_REGISTRY.md).

The absent-selector mode is restricted to root administration. HTTP admission
remains fail-closed until the fence-first selector cutover completes.

This first package does not persist client identity in event storage or change
log views/retention. Production activation remains separately blocked.


Stage 5 API client attribution: see
[`api_client_attribution.py`](backend_fwrouter_api_services_api_client_attribution_py.md)
and the existing events entry. This adds context/projection contracts, not an
authentication or logging subsystem.

- [Shared JSONL I/O lease and publication](backend_fwrouter_api_services_jsonl_io_py.md) — existing log owners, not a new store.

- [Registry-scoped secure event reader](backend_fwrouter_api_services_secure_events_py.md) — bounded audit/security projection; no legacy-reader upgrade.

## Stage 6.1 Package C module compatibility

- [Attribute aliases and limitations](backend_fwrouter_api_services_module_attribute_aliases_py.md)
- [Mihomo one-way configuration/reconciliation boundary](opt_fwrouter_api_fwrouter_api_services_mihomo_config_py.md)
- [Apply one-way handler and public API boundary](opt_fwrouter_api_fwrouter_api_services_apply_orchestrator_py.md)

### Xray generation components (Stage 6.1 D2)

- [xray_profile_planning](backend_fwrouter_api_services_xray_profile_planning_py.md)
- [xray_generation_observation](backend_fwrouter_api_services_xray_generation_observation_py.md)
- [xray_generation_views](backend_fwrouter_api_services_xray_generation_views_py.md)
- [xray_generation_staging](backend_fwrouter_api_services_xray_generation_staging_py.md)
