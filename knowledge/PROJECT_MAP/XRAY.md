# Xray

## Role

Xray is a separate runtime for client subscriptions and related subject-binding logic. It is not the owner of the host TProxy dataplane. Xray client traffic is forced to VPN egress through explicit handoff/binding paths.

## Main Files

- `/opt/fwrouter-xray/docker-compose.yml`
- `/var/lib/fwrouter-v2/xray/config.json`
- `fwrouter_api/services/xray.py`
- `fwrouter_api/adapters/xray.py`
- `fwrouter_api/services/xray_subscription.py`
- `fwrouter_api/services/xray_handoff.py`
- `/usr/local/libexec/fwrouter/fwrouter-xray-sub-gateway.py`
- `/etc/systemd/system/fwrouter-xray.service`
- `/etc/systemd/system/fwrouter-xray-sub-gateway.service`

## Runtime Contract

- container: `fwrouter-xray`
- Docker network: `fwrouter_proxy` by default; set `FWROUTER_DOCKER_PROXY_NETWORK=proxy_net` for legacy deployments
- logs: `/var/log/fwrouter/xray`
- subscription gateway: `172.18.0.1:5055`
- generated config: `/var/lib/fwrouter-v2/xray/config.json`
- backend Docker Compose probes/reloads use `/run/fwrouter-v2/docker-cli` as Docker CLI state, so hardened `fwrouter-api.service` with `ProtectHome=yes` does not depend on `/root/.docker`

Per-client traffic accounting uses Xray `StatsService` keys such as `user>>>email>>>traffic>>>downlink/uplink`. Attribution falls back to `xray:<client_uuid>` if the runtime binding is temporarily missing.

Runtime binding materialization must be idempotent. If the resulting `config.json` does not change, backend must not restart `fwrouter-xray`; polling and accounting should not create short client disconnects.

VLESS create/delete uses the shared FWRouter jobs framework. HTTP mutation requests return an accepted job instead of treating DB writes or generated config as final success. The worker performs prepare/apply/verify work and only reports success after effective Xray runtime convergence.

The dataplane invariant for an active VLESS client is:

`VLESS client -> Xray inbound vless-ws -> client email/UUID identity -> fwrouter-egress-* SOCKS outbound -> Mihomo handoff listener -> selected VPN runtime path -> Internet`

Explicit Xray client modes are rendered inside the same scoped VLESS routing
rules: `vpn` uses its normal per-client Mihomo handoff, `disabled` is denied
with the managed blackhole outbound, and legacy `direct` gets an explicit
per-client freedom rule. A stored legacy `selective` intent is preserved and
blocked per client because its rule contract is unsupported; it is not silently
sent through the global fallback. New explicit-client mode writes accept VPN,
Disabled, and the compatibility `enabled` alias for VPN; new Direct/Selective
writes fail validation. Mode rules precede per-client VPN handoffs and are
verified against the effective generated config before the mode is considered
applied.

The synthetic profile control uses the existing subject-mode job. It resolves
the exact token-derived profile identity and only supports the canonical
single-client-account shape. Profile Disabled changes account/client enabled
flags without deleting identity or projections and reconciles away only that
profile's runtime clients. An explicit group VPN action enables the profile and
deliberately sets current member intent to VPN; ordinary profile re-enable and
inventory reconciliation preserve member mode intent. Runtime failures leave
the profile records available for retry and are reported as failed/pending,
not as applied Disabled/VPN. Existing member target-override rows, including
auto and expired selectors, remain intact during aggregate mode changes.

### Aggregate group label — Phase D source correction

The existing subject-alias API also accepts an exact token-hash subscription
group. The subscription-profile service resolves its single persisted account
and client inside one short SQLite writer transaction, persists only their
display names and an atomic sanitized audit event, and invalidates the existing
subscription-client projection cache after commit. Unknown, ambiguous and
multi-client groups fail closed. Clearing the label restores the existing
slug-derived default. Settings, client and presence projections use the subscription-client
label while keeping the group ID stable. No native identity, routing intent,
Core selection, generated config, apply or reload is changed by this metadata
operation. Hosted target run 37997903110 passes four metadata regressions and the real
browser failure/retry/edit/delete scenario with native readback. Broader
acceptance remains open; production is unchanged.

All Xray config/client/profile writers share a reentrant thread and process
writer guard rooted in the configured runtime directory. It serializes
intent-to-runtime profile changes, adapter mutations and config materialization
without holding an SQLite write transaction while waiting for the guard.

Xray does not select subscription concrete members. For vpn-auto or fixed
logical targets it hands traffic to Mihomo's logical runtime target; Mihomo then
selects the effective member inside that logical server. FWRouter may observe
the active member for health and diagnostics, but that member identity is not
materialized into Xray outbound selection.

Manual-only VPN-auto servers (`vpn_auto=true`, `vpn_auto_priority=-1`),
including custom proxy logical servers, remain valid fixed/manual Xray logical
targets. They must not be included in Xray automatic vpn-auto pools, and Xray
must not pin or materialize a concrete `member_id`.

Create convergence verifies that the effective Xray config contains the client in the `vless-ws` inbound, contains the expected `fwrouter-egress-*` SOCKS outbound pointing at the Mihomo handoff listener, and contains a user-scoped routing rule from `vless-ws` to that outbound. A stale rule for the same client/user that sends traffic to `fwrouter-api` is a convergence failure and must not be considered success.

Delete convergence verifies that the client is absent from the effective runtime and that managed egress/rule residue is removed or disabled by the current lifecycle. Repeat delete is safe and becomes a no-op when the runtime and local projection no longer contain the client.

## Public Subscription Profiles

`fwrouter_api/services/subscription_profiles.py` builds Clash/Mihomo, raw/base64 VLESS, and Happ payloads based on query, app, and user agent.

`fwrouter_api/services/xray_subscription.py` builds canonical VLESS URIs. Public host comes from public subscription request headers or `FWROUTER_XRAY_PUBLIC_HOST`; path and port come from `FWROUTER_XRAY_PUBLIC_PATH`/`FWROUTER_XRAY_PUBLIC_PORT`. The subscription gateway must forward the original public `Host`/proto to the API; internal loopback/private upstream hosts are never valid client endpoints and fall back to the configured public host.

Settings external-client create immediately creates the domain-visible `/s/{name}` subscription profile and runs the existing profile reconcile/materialization. Delete currently accepts only accounts with exactly one subscription client whose token equals the canonical account slug; other token cardinalities/shapes fail closed before job creation and are rechecked in the worker. It disables the exact account/client identity, removes compatibility identities, and reconciles only that profile's generated `sub-*` runtime clients/materialization. Only after successful convergence does it remove the account row; FK cascade removes its subscription clients and profile snapshots, while scoped Xray subject projections/overrides are cleaned. On convergence failure, account/client/snapshot/projection rows remain for retry, but their enabled flags may already be disabled. Job results contain only hashed refs and bounded counts, not slug/token/email/UUID. Audit events remain redacted; `jobs.input_json` raw token storage remains a separate security follow-up.

Settings aggregate delete uses the exact non-secret `subscription-account:<account_id>` inventory reference for enabled and disabled profiles. The backend resolves that reference strictly and carries the account ID through the worker; execution revalidates the same ID and slug so a stale queued job cannot delete a recreated account with the same slug. Malformed, unknown, or stale references fail closed. Legacy token/slug callers remain supported by resolving to an existing account before job creation. Repeated DELETE after hard deletion returns not-found and creates no job.

Public subscription GET is read-only. It does not create DB identities, run reconcile, or materialize runtime. When the managed Xray module is enabled, the renderer exports only nodes that are currently runtime-exportable: the effective Xray config must contain the VLESS client, `fwrouterBinding`, a scoped `vless-ws` user rule to `fwrouter-egress-*`, and no stale user-specific `fwrouter-api` fallback.

Public profile responses retain protocol headers (`Subscription-Userinfo`, `Profile-Title`, `Profile-Update-Interval`) and `Cache-Control: no-store`. They do not echo the subscription token or expose FWRouter diagnostic/count/renderer headers. `Profile-Update-Interval: 1` is a client polling hint independent of the four-hour provider inventory timer.

Subscription refresh and startup reconcile use one staged generation for profile and generated `vpn-auto-*` clients. The service allocates provisional UUIDs in memory, builds prospective subjects/bindings and exact handoff assignments, and native-validates both Xray and transition/final Mihomo candidates before inventory reconciliation or pruning. It applies the transition Mihomo config, exact validated Xray bytes, then final Mihomo config; it verifies full managed UUID/email and binding/mode parity before publishing bindings and runtime-verified snapshots. A failure restores the outer last-good runtime/artifacts and scoped generated Xray projections while preserving independent account, routing, and user-mode intent.

An unresolved private checkpoint under the Xray runtime `.generation/` directory is recovered before module/startup reconciliation and vpn-auto cleanup. Recovery compares scoped source intent and derived-row postimages; a conflict keeps the marker and reports pending/degraded rather than claiming success. Native validators and runtime I/O run without an open SQLite write transaction. Refresh runs the combined Xray generation before its ordinary Mihomo reconciliation; the latter is not used as a second apply window after publication. VPN-auto selector changes remain separate routing intent and run after the new target inventory is applied.

SQLite publication and checkpoint fsync cannot form one cross-filesystem transaction. If the process stops after a scoped DB commit but before its checkpoint postimage is recorded, recovery does not blindly restore saved artifacts or rows. It restores last-good state only when the captured ownership and current postimages still match; otherwise it may supersede the marker only after proving and applying the current committed projection. Unresolved cases remain pending and retain the marker.

### Generation recovery and publication proof

Staged generation publication has one guarded finalizer for callback and no-callback callers. Before it promotes runtime-verified public snapshots or unlinks the generation checkpoint, it confirms the running Xray incarnation, exact host and mounted config SHA-256, and the complete loaded VLESS UUID/email set through the loopback HandlerService. It rechecks the current selection revision, source fingerprint, Mihomo incarnation, and Mihomo config hash after native readback. A missing checkpoint or any mismatch remains pending and does not publish the new public snapshot.

An obsolete checkpoint may be superseded only by applying the already committed current Xray projection. The recovery captures the checkpoint digest, current source/selection fence, scoped rows, snapshots, persisted binding artifact, and both runtime incarnations/config hashes. It native-validates a candidate derived from current bindings and client modes, records a same-checkpoint attempt receipt, applies that candidate to Xray, and proves the new running process, mounted bytes, loaded identities, bindings/modes, current Mihomo handoffs, Core selection, and public snapshot membership/target mappings. The receipt is non-secret and cannot authorize cleanup by itself: proof is repeated before checkpoint removal. Changed source, revision, public target, projection, ambiguous restart, timeout, or failed readback keeps the marker.

Owned last-good restore checks all captured ownership before the first active write and repeats fence, source, scoped-row, snapshot, and runtime checks after the physical reload/restart. A short `BEGIN IMMEDIATE` transaction performs a final compare before restoring derived rows or snapshots. Core restore must return an owned selection revision, and the terminal fence/source proof must still match it before the marker closes. A conflict preserves foreign DB values and leaves recovery pending even if runtime restoration partially completed.

Mounted-config hashing reads the exact regular `config.json` from a bounded `docker cp` archive and hashes its bytes in the API process; the Xray image need not contain `sha256sum`. HandlerService uses the existing Xray API inbound on `127.0.0.1:10085`; it adds no listener or WAN exposure. The API service includes privileged native mutators, so it remains inside the existing local runtime boundary. Native validation tests use isolated, pinned Xray 26.2.6 and Mihomo 1.19.31 binaries/images and do not imply production runtime acceptance.

The source audit found that the successful staged-finalizer return/checkpoint-close block had been placed after an unconditional return, making it unreachable. That source defect is fixed and covered. The observed initial October 2 recovery exception has no preserved safe exception message, so its historical cause is unproven and must not be attributed to this finalizer defect.

After deployment of source commit `001c6e9`, one authorized ordinary refresh
failed closed during current-projection recovery before an Xray config write
or reload. Its stable reason was `bindings_artifact_mismatch`. Read-only
comparison confirmed that all nine handoff entries had identical target,
listener, endpoint, proxy, port, count, and association membership (including
duplicate counts); only the order of `subject_ids` and `client_emails` differed.
Recovery parity now treats only those two arrays and outer handoff-row order as
unordered for comparison. It preserves types and multiplicity, leaves all
other fields exact, and does not rewrite the persisted bindings artifact.

A subsequent authorized refresh failed closed before writing a recovery attempt
or applying Xray, with the safe exception type `NameError`. The default
`runtime_config_archive` runner used `time.monotonic()` without importing
`time`; the missing import is fixed. Deterministic tests exercise its real
`Popen`/selector loop, timeout and oversize process cleanup, and the pinned
Xray 26.2.6 isolated runtime now reads mounted config through this default
archive action.

A third authorized refresh first proved and closed the prior checkpoint, then
failed in the deferred staged-publication branch with safe exception type
`NameError`, after the new generation reached `projections_cleaned` and before
public promotion. The guarded callee referenced `atomic_write_text` even though
the import existed only in the public wrapper's separate local scope. The
callee now imports it at the use site. An isolated SQLite lifecycle regression
test drives the public wrapper, guarded stage, deferred callback, native
readback finalizer, public proof, and a second idempotent generation end to
end.

Validation evidence for this source change: the focused Xray/recovery tests and
the isolated pinned Xray 26.2.6 HandlerService/mounted-file test passed; the
isolated pinned Mihomo 1.19.31 native validation set passed 20 tests. The broad
cross-area run passed 609 tests, skipped one, and failed 23 tests, all matching
the exact baseline node IDs. The full backend run passed 1306 tests, skipped
one, and failed 52 tests; all 52 failure node IDs matched the same-tree
58e053a baseline, with no new or fixed baseline failures. These suites were run
without the pinned Mihomo binary in the full-baseline comparison environment;
the separate native Mihomo run supplied that binary. Native fixtures were
isolated and do not establish deploy or live acceptance. Deployment and live
verification remain pending.

Follow-up validation for handoff-order parity, safe job-reason propagation,
and the default mounted-config archive reader: the recovery/job-reason focused
run passed 42 tests, recovery publication passed 6, the handoff parity matrix
passed 9, the real SQLite persisted-artifact reordering recovery passed 1,
and default-runner archive tests passed 3. The pinned isolated Xray 26.2.6
HandlerService/mounted-file test passed through the default archive action. The
cross-area run with pinned test Mihomo passed 602 tests, skipped one, and failed
23; all 23 failure IDs were in the full-run baseline set. The full backend run
passed 1321 tests, skipped one, and failed 52. Its failure node IDs match the
exact same-tree `58e053a` baseline set (52/52; no new or fixed baseline
failures). No live changes were made by this follow-up; deploy/live
verification status remains pending.

The Xray status projection checks the complete managed identity set (`sub-*` and `vpn-auto-*`) in the active VLESS inbound against applied bindings and mode directives. Extra or missing managed identities prevent forced-VPN readiness; unreadable active evidence is unknown. Unrelated standalone identities and per-client health remain independent.

Profile node alias and subject-server override materialization is batched in one
transaction with one schema inspection. Existing semantic values are preserved
without timestamp churn; missing subjects retain the existing failure contract.

`fwrouter_api/services/xray_handoff.py` assigns managed egress tags/listeners for Xray handoff into Mihomo; this is an explicit path, not normal LAN transparent ingress.

For concrete server overrides, the handoff listener `proxy` target must use the Mihomo runtime proxy name (`raw._fwrouter_runtime_name`, then `raw.name`, then `server_name`) rather than the human display name. This lets restored legacy profile subjects converge when subscription server names differ from their generated Mihomo proxy names.

## UI Read Model

Public subscription profile nodes may create multiple real `explicit_external_client` subject rows for one logical client. UI/read-model aggregates them into synthetic `xray-subscription:sub-<token-digest>` subjects, independent of the display name and without exposing the token in that ID. Existing label-based group IDs still resolve for compatibility. An enabled profile remains in Settings inventory without recent traffic, but is not reported online without activity evidence. Runtime/accounting detail rows such as `sub-*` and service clients are hidden from normal user lists when they would create duplicate/noisy rows.

Ordinary auto-subscription endpoints retain auto eligibility (`vpn_auto=1`, active, not manually deleted, priority at least zero). A manual-only custom HTTPS proxy is also an explicit VLESS subscription endpoint; this does not add it to automatic selector/watchdog pools. Public `/s` still exports that endpoint only after runtime verification and snapshot promotion.

Settings inventory exposes explicit-client `supported_admin_modes` and
`mode_support_state` so legacy Direct/Selective intent remains visible without
being converted on read. Aggregate profile mode uses its persisted enabled
flag; disabled profiles remain distinct from the retained member mode used if
the profile is later re-enabled. VPN-auto selection projections keep logical
server IDs separate from runtime selector targets and from the effective fixed
global route. `auto_transition.changed` is asserted only from exact runtime
selector readback, while effective-route change is reported independently.
The current verified auto target can include allowlisted reason/source and a
safe matched server label; caller attribution remains unverified.

Managed server preference edits that change the eligible VPN-auto target set
record a durable pending revision. Existing scheduler ticks dispatch it after
the trailing debounce; explicit `POST /api/v2/xray/vpn-auto/reconcile` queues
the same existing reconciliation immediately. `GET /api/v2/xray` includes a
read-only `vpn_auto_reconcile` status object. Completion applies only to the
claimed revision after final runtime and public-profile verification; a newer
revision remains pending.

Staged Xray subscription generations publish Mihomo's UDP policy receipt at
terminal publication, after exact runtime readback and before public snapshot
promotion. Receipt publication revalidates the generation checkpoint,
selection revision, source fingerprint, active config hash and runtime
incarnation around fresh native rule/selector/guard proof. Failed generation
rollback separately republishes a receipt for the restored last-good config
after exact Xray/Mihomo/selection readback and before checkpoint removal; it
uses the restored source fingerprint, fence, config hash and new runtime
incarnation. Any failed proof retains a `restore_failed` checkpoint and does
not report recovery success. These source contracts remain pending hosted
verification; packet/Core re-entry acceptance remains incomplete.

## Boot Relevance

- The configured Docker network must exist before service start.
- Generated config must exist in persistent state.
- API must be ready before the subscription gateway starts.

## Risks

- The Xray unit does not create the Docker network itself. The installer creates it only when a managed runtime component is selected.
- Gateway depends on API readiness rather than direct Xray readiness.
- `latest` images increase nondeterministic runtime behavior risk.
- Non-idempotent config writes can restart clients during accounting/polling.

## Unified fixed completion (source work in progress)

A fixed selection changes the canonical Xray target/source and handoff projection.
A successful Mihomo selector PUT alone cannot establish Xray/Core consistency.
The unified fixed job coordinates the existing selection, Core apply and staged
Xray generation owners; it is not a second generation manager or a physically
atomic update of independent runtimes.

The fixed intent transaction must retain an owned workflow in the existing Xray
pending state before native effects. Intermediate routing-selection cleanliness
does not mean unified completion. Generic startup/generation and legacy admission
must not bypass an unfinished fixed workflow. Newer auto intent supersedes it
through the same revisioned persistence mechanism.

While a fixed workflow is pending, startup checks for an outstanding Xray
checkpoint and leaves convergence to the fixed owner. Generic subscription
publication cannot consume that revision. The scheduler respects the retry
deadline and dispatches the existing fixed revision even when optional Xray
has no authoritative inventory. The fixed owner still checks runtime
applicability and native evidence. An invalid revision blocks dispatch and
generation without discarding the marker.

Fresh source/artifact/active/native proof may avoid an unnecessary Xray apply.
Confirmed readable binding drift is reconciled by the existing staged generation
owner; missing or UNKNOWN proof does not authorize a speculative reload. Original
identities and durable credential mappings/history remain protected. Core is
never implicitly enabled. Its threaded apply owner runs without an outer writer
guard and must enforce expected intent/selection fences before native effects and
completion. A final fresh proof and CAS govern unified SUCCESS; partial failure
retains pending/failed intent and existing recovery/last-good protections.

This section describes the approved implementation contract, not completed
native qualification, merge or production acceptance.

Before reserving a fixed Mihomo generation, the owner checks the input
fingerprint against the captured routing context. The operation's checkpoint
must contain the exact configuration active before replacement. Reservation,
resume and receipt validation check that binding. A failed check leaves the
existing workflow and selection revision intact.

Final fixed completion rechecks the checkpoint under the writer guard before
opening the SQLite write transaction. Inside that transaction the complete
stored workflow must match the verified snapshot, including the original
Mihomo reservation and receipt. A same-revision replacement leaves the
marker pending and does not authorize checkpoint cleanup.

The fixed Xray generation callback proves exact fail-closed REJECT/unselected
Mihomo membership after its owned restart; it does not claim final fixed
selection. It binds the captured runtime target separately from logical server
identity. Only the still-pending `xray_verified` workflow with an exact durable
Xray receipt may restore selection through the fixed owner, with fresh Core,
Xray, Mihomo and revision proofs before and after the selector effect. Earlier
interrupted phases without sufficient receipt remain blocked without a native
write. Final strict selected-target proof and completion CAS remain mandatory.
Native qualification of this correction is pending.

### Fixed routing in staged generation (qualification pending)

The fixed workflow captures its routing projection explicitly for both transition
and final Mihomo candidate renders. Candidate validation, input provenance and
pre-effect checks use that same projection; a renderer default is not fixed
intent. Promotion's exact selection revision is passed to the existing fenced
restart and recorded in the generation checkpoint. The fixed origin revision
remains distinct from stage revisions until the owned publication callback.

The outer fixed callback runs before final Xray publication, after staged native
effects. It may observe only proven REJECT or the captured fixed runtime target;
it must report the actual selection. This supersedes the earlier assumption
that this outer callback always runs inside the restart at REJECT. Final fixed
completion still requires strict selected-target proof and all-owner CAS.

Interrupted fixed checkpoints without qualified preimage recovery remain pending
and block generic rollback. This preserves safety but is a recovery limitation,
not completed native/restart acceptance. Full native qualification is pending.

### Captured routing in admission and clean fixed startup (under qualification)

Proof-only admission uses its captured selection/routing snapshot for private
candidate rendering, validation, fingerprint revalidation and UDP policy receipt.
The existing admission value object carries that context through initial marker
publication and verified retry; final source/selection/Core CAS checks still
reject drift. No candidate comparison or missing marker authorizes native apply.

Ordinary Xray generation after fixed completion has no pending fixed workflow.
It preserves the durable fixed projection using the existing generation owner
and checkpoint, rather than falling back to an auto-shaped renderer. Fixed
native effects require clean enabled/managed Core with fresh owned applied proof,
exact selection revision, source and routing context. Disabled/pending/UNKNOWN
Core blocks before native effects; it is never enabled implicitly. Auto/nonfixed
behavior is unchanged. Unproven interrupted fixed checkpoints remain pending
without generic rollback. These source contracts still require qualified native
strict admission and two actual normal startups.

Ordinary fixed context is revalidated at durable UDP receipt, public snapshot
publication and checkpoint closure, not only around native effects. The original
Core proof and unchanged generation/source receipt remain authoritative; marker
promotion does not authorize adopting a newer source digest. A post-effect proof
failure retains pending/checkpoint evidence and must report runtime unverified,
rather than equating a saved artifact with current last-good runtime.

### Bounded native qualification — 2026-10-20

Exact source `68618d0907e27a47c671d27ee5c3b20d6b3b101a`, GitHub run
[39433679641](https://github.com/Coxf0rd/fwrouter/actions/runs/39433679641):
four isolated application/native cases passed with no failures/skips and clean
owned-runtime cleanup. Fixed unified apply, strict legacy admission and two actual
normal startups completed; the separate auto lifecycle also completed two
startups. Native state and durable synthetic identity mappings remained unchanged
across admission/startups; proof receipt publication was confirmed. This qualifies
that bounded synthetic path, not production state or deployment. Interrupted fixed
checkpoints without qualified preimage proof remain blocked/pending. Destructive
fixed-specific interruption tests remain NOT RUN. Full final PR CI is a separate
gate; production recovery/deployment and Stage 5 remain outside this task.

## Explicit virtual subject target — source correction, 2026-10-22

`POST /api/v2/subjects/{id}/server-override` with `virtual:xray:vpn-auto` retains explicit subject intent and24-hour expiry. It differs from DELETE, which clears the row and restores global inheritance. Schema27 represents this in the existing override owner using target kind plus a NULL real-server FK; DTOs project the established virtual ID. Compatible registered Xray explicit clients alone may select this target; user requests remain locked under admin direct/disabled modes.

The native target is the existing `vpn-global` handoff. Core still controls that selector, including fixed-mode enforcement; virtual selection never authorizes bypassing Core into a raw automatic pool. Scoped readback compares against the same native target mapping as Xray binding generation and requires an actually applied matching binding. Failed materialization keeps desired intent with truthful failure/pending status. Refresh, restart and reconcile preserve active intent rather than replacing it with a derived server assignment. Source snapshots/fingerprints include the discriminator. See the [bounded correction and separate deployment scenario](../audits/virtual_xray_vpn_auto_override_2026-10-22/REPORT.md); no live acceptance is implied.
