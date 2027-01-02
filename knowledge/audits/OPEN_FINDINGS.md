# Open findings

This file records weak or questionable logic found during development audits. Entries describe the evidence and current decision. It does not authorize deployment or runtime changes.

## Hosted startup recovery is coupled to managed-runtime admission

- Status: open
- Area: hosted acceptance, Xray subscription recovery, provider and packet profiles
- Evidence: affected CI run 52939728308 on 4bdcbb6a
- Symptoms: ordinary, provider and packet hosted profiles fail during recover_startup_xray_subscription_profiles. The API worker exits with startup_recovery_failed and responses include XRAY_GENERATION_RECOVERY_REQUIRES_MANAGED_RUNTIME. Some Xray generation cases also report XRAY_GENERATION_CHECKPOINT_FAILED because the runner has no identifiable running Xray container.
- Assessment: the lifecycle guard is intentionally fail-closed and existing unit tests require unmanaged recovery to remain blocked. The weak point is the acceptance/runtime sequencing, where recovery is attempted before the managed runtime is admitted and ready. This creates a cascade across hosted profiles.
- Decision: no product guard was weakened and no speculative startup reorder was added in dev. Resolve with a qualified runtime-sequencing design and host reproduction.

## Gate-root cleanup rejected owned FIFO and UNIX socket leaves

- Status: resolved
- Area: CI gate cleanup
- Evidence: local-integration reported failed_owned_gate_temp_remains while all 1605 tests passed. The root contained owned FIFO artifacts created by routine tests.
- Resolution: 595f0110 allows owned FIFO and UNIX socket leaves to be removed without following them. Other special files remain rejected. 4bdcbb6a added a regression test for both leaf types.

## VPN-auto removal to fixed-target transition lacks one end-to-end contract

- Status: open evidence gap
- Area: Stage 9 recovery and selection transitions
- Evidence: active-member removal and re-selection are covered separately in selector/subscription tests. A single test that removes the active VPN-auto member and immediately applies a fixed target was not found during the audit.
- Assessment: no runtime defect is established. Existing preflight and orphan guards cover the individual transitions.
- Decision: keep this as a bounded acceptance gap. Do not redesign selection or add fallback behavior without a reproducer.

## SSH clean-address readiness and Gateway/API lifecycle coupling are unimplemented

- Status: open host-acceptance gap
- Area: Stage 9 host acceptance
- Evidence: the repository has no SSH clean-address readiness timer path. The available wait helper is a generic bounded port poll for API and Mihomo. Gateway/API systemd coupling is separate from SSH readiness.
- Assessment: this cannot be validated or fixed safely from source alone. It requires a qualified Debian host with real systemd, network interfaces and independent recovery access.
- Decision: record as a host gate. No speculative SSH service dependency or timer was added to dev.

## Headless Core administration without Docker or UI

- Status: code contract verified; host acceptance remains open
- Area: Stage 9 optional-component outage handling
- Evidence: backend/tests/test_config_cli.py::test_split_headless_external_module_api_and_cli_preserve_ownership exercises the module API and normal CLI with Mihomo/Xray unavailable. backend/tests/test_maintenance.py::test_run_api_preflight_receives_held_shared_lease_fd and test_run_api_preflight_rejection_closes_lease_without_exec exercise the headless API launcher and lease/preflight boundary.
- Assessment: Core module intent, API reads/writes and normal CLI remain available without optional runtime adapters. The maintenance launcher does not require Docker, UI, Mihomo or Xray for admission. This is source-level and disposable-test evidence.
- Decision: no product change is justified. Debian/systemd host acceptance with Docker/UI absent and independent console access remains NOT VERIFIED.

## Projection commit and postimage fsync crash consistency

- Status: code contract verified; host crash injection remains open
- Area: Stage 9 persistence and recovery
- Evidence: backend/fwrouter_api/services/database_admin.py checkpoints WAL, enforces DELETE journal mode, validates integrity and foreign keys, rejects sidecars, fsyncs the candidate and parent directory before publication, and fsyncs the published database and directory after os.replace. Xray generation publication records a durable postimage before closing its checkpoint. Failure-injection coverage includes backend/tests/test_xray.py::test_staged_generation_finalizer_does_not_return_completion_when_checkpoint_closure_fails and backend/tests/test_xray_generation_recovery.py::test_recovery_rechecks_durable_receipt_after_crash_before_checkpoint_unlink.
- Assessment: current code preserves the last-good/checkpoint path when unlink or directory-fsync barriers fail. Local and CI contract evidence covers the ordering and retry behavior. A real power-loss or host crash test is outside the current disposable runner.
- Decision: no production code change is justified. Keep the physical-host crash window as a Stage 9 acceptance item.
