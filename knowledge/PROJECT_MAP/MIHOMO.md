# Mihomo

## Role

Mihomo is the VPN egress adapter for transparent traffic. FWRouter owns classification and policy routing; Mihomo should not become the network policy engine.

Mihomo receives already steered traffic and sends it to the selected proxy group/server. Domain-aware rules may be generated into Mihomo for post-sniffing behavior, but the architectural authority remains FWRouter core.

## Main Files

- `/opt/fwrouter-mihomo/docker-compose.yml`
- `/var/lib/fwrouter-v2/generated/mihomo/config.yaml`
- `/var/lib/fwrouter-v2/generated/mihomo/config.next.yaml`
- `/var/lib/fwrouter-v2/generated/mihomo/contours.json`
- `fwrouter_api/services/mihomo_config.py`
- `fwrouter_api/services/mihomo_config_paths.py`
- `fwrouter_api/services/mihomo_config_inbounds.py`
- `fwrouter_api/services/mihomo_config_validation.py`
- `fwrouter_api/adapters/mihomo.py`
- `fwrouter_api/services/mihomo_runtime.py`

## Runtime Contract

- controller: `127.0.0.1:5200`
- mixed listener: `5201`
- selective TCP listener: `fwrouter-redir` on `5202`
- selective UDP listener: `fwrouter-tproxy` on `5203`
- full-VPN TCP listener: `fwrouter-full-redir` on `5204`
- full-VPN UDP listener: `fwrouter-full-tproxy` on `5205`
- selector group: `vpn-global`
- fallback selector target: `vpn-auto`

Selective listeners route through `rule: fwrouter-transparent`. Full-VPN listeners route through `rule: fwrouter-full-vpn`; its generated sub-rule ends with `MATCH,vpn-global` and does not use normal selective rules.

`sub-rules["fwrouter-transparent"]` reapplies domain-aware rules after sniffing. In selective mode, fallback must be direct unless the selected profile explicitly requires VPN fallback. Selective mode must not send every non-direct destination to VPN.

Scoped LAN/Tailscale full-VPN subjects are selected in nftables through the full-VPN contour, not by adding broad source-CIDR rules into Mihomo sub-rules.

### Restart authority (v1 proposal)

The existing `POST /api/v2/mihomo/restart` route delegates to
`services/mihomo_runtime.py::restart_mihomo_container`. Core checks the `vpn`
module through `services/modules.py::managed_runtime_operation_blocked`.
Only `lifecycle_mode=managed` permits further checks. This is not evidence of
runtime readiness, policy application or a successful restart.

For `external` (`installed=true`) and `none` (`installed=false`), the service
returns `ok=false`, `status=blocked`, `stage=lifecycle`, `operation=mihomo_container_restart`
and `error_code=MIHOMO_MANAGED_RUNTIME_REQUIRED` without advancing the selection
revision or invoking the runtime. A missing `vpn` row instead yields `MODULE_NOT_FOUND`.

### Transparent listener health

FWRouter verifies the `fwrouter-redir` TCP listener and `fwrouter-tproxy` UDP socket with a bounded, passive `ss` socket-table snapshot filtered to their configured ports. It does not open test connections to these transparent inbounds: those connections can be interpreted as redirected client traffic and rejected as a loopback path. Health requires the configured protocol, port, and bind to match; an IPv6 wildcard may satisfy an IPv4 wildcard only when `ss` explicitly reports `v6only:0`. Missing `ss`, command errors/timeouts, oversized output, or ambiguous dual-stack information fail closed as listener-not-present. The adapter's `runtime_state=running` still means its controller/configuration checks passed; routing qualification separately requires both listener socket observations. Socket presence proves local bind/readiness only; it does not replace native configuration readback or packet-path qualification.

### UDP capability clarification — 2026-10-11

A successful full-VPN TProxy handoff proves routing classification, not that the selected proxy can transport UDP. Provider capability absent from material remains unknown; native Mihomo capability readback is local runtime evidence, not provider-side support evidence. In pinned Mihomo 1.19.31, if a UDP flow's `MATCH,vpn-global` rule is skipped because its selected proxy/group adapter reports no UDP support, rule processing can exhaust and fall through to the runtime DIRECT path ([pinned source](https://github.com/MetaCubeX/mihomo/blob/v1.19.31/tunnel/tunnel.go#L643-L667), [VLESS adapter](https://github.com/MetaCubeX/mihomo/blob/v1.19.31/adapter/outbound/vless.go#L62-L471)). This is rule-level fallback, not selector-member filtering or selection of the group's DIRECT member. Per-flow attribution in the Phase D packet failure remains unproven. See the [Phase D UDP contract checkpoint](../audits/test_architecture_phase_d_2026-10-09/REPORT.md#vpn-udp-contract-checkpoint--2026-10-11).

### Approved UDP contract — 2026-10-11 (source draft; acceptance pending)

The user approved a scoped production-contract change for source and isolated acceptance; the earlier approval-pending checkpoint above is retained as historical context and superseded for this scope. This authorization does not permit production changes. UDP capability is tri-state: provider-declared `supported`, `unsupported`, or `unknown`; an absent provider field means `unknown`. Declaration, native protocol/transport ability to attempt UDP, and packet-proven remote reachability are distinct evidence. For `unknown`, attempt VPN UDP only when the selected protocol/transport and Mihomo support it; otherwise reject without DIRECT fallback. Capability alone must not mark a proxy DOWN.

Mandatory VPN selectors are owned by FWRouter and must terminate at `REJECT` when there is no eligible VPN candidate; they must not contain an implicit `DIRECT` candidate. Paired UDP guards preserve VPN-required routing across rule processing: transport incapability or unavailable targets cannot convert a mandatory VPN flow into DIRECT. Explicit DIRECT exceptions, protected DIRECT, confirmed Core Emergency Direct, and ordinary DIRECT routes retain their established semantics. DNS remains governed by its separate existing policy: the host resolver's configured DIRECT output is not by itself evidence of a leak and must not be silently converted to VPN routing. DNS acceptance must prove actual port-53 policy handling and bounded egress separately from the existing port-5353 DNS-payload test.

Native proof must bind the generated receipt/configuration identity to the runtime incarnation and loaded Mihomo readback; a matching hash or selector readback alone does not prove per-flow rule/sub-rule packet behavior. Packet captures, counters, endpoint observations, and exact native loaded state remain required. Current implementation is a **SOURCE DRAFT**; tests and packet acceptance are **NOT RUN**; production is unchanged; Phase D remains **BLOCKED**. See the canonical [roadmap](../ROADMAP.md#2026-10-11--approved-vpn-udp-contract-source-only).

## Runtime selection identity proof

For an auto-selected server, Core stores the logical server ID while Mihomo
reports the generated runtime target name. Runtime satisfaction resolves that ID
through the existing active runtime inventory, requires one unambiguous logical
row and runtime alias, and verifies exact expected `vpn-auto` membership before
comparing the native selection. Reserved non-server targets use the adapter's
case-sensitive `NON_SERVER_PROXY_TARGETS` contract. Missing, ambiguous or stale
targets do not satisfy the selected-server proof. This comparison does not admit
inventory, publish generation markers, or trigger native mutation. The existing
empty-pool terminal-REJECT handling is unchanged; fixed-mode runtime satisfaction
is not qualified by the auto-mode check.

## Server Selection

- Runtime `proxies` include active servers with `global_list=1` or `vpn_auto=1`, plus the explicitly approved active fixed target independently of those flags.
- `vpn-auto` contains auto candidates plus `DIRECT`.
- `vpn-global` contains `vpn-auto`, manual global-list targets, and `DIRECT`.
- A JSON `logical_profile` remains one user-visible server. Its persisted
  topology contains concrete member identities; materialization creates private
  member proxies plus one logical `fallback` group under the stable profile
  runtime name. `vpn-auto`, fixed selection, ping, and Xray handoff target the
  group, never an arbitrary first member. Members never cross profile
  boundaries.
- The fallback group is the bounded common runtime behavior for an Xray JSON
  profile whose original `leastLoad` balancer has no Mihomo equivalent. It
  provides viable-member failover, but does not claim to reproduce Xray
  least-load scheduling.
- Logical topology is persisted independently from subscription raw payload:
  logical server rows own normalized member rows and member health observations.
  Raw profile topology remains a read-only transition fallback. The server API
  projects active member and usable/total member counts; member diagnostics use
  the explicit logical-server/member endpoint.
- All subscription-derived user-facing servers are treated as logical servers:
  a single endpoint is a logical server with one member, and a structured
  profile is a logical server with multiple members. FWRouter selects the
  logical runtime target; Mihomo owns concrete member selection inside that
  target.
- The managed adapter exposes normalized logical-group state, effective member,
  member health, and single/bulk refresh operations through the role-based
  runtime capability registry. Core maps runtime identities to canonical
  `member_id` values and never selects a member itself.
- Native runtime health and local FWRouter probing are mutually exclusive for a
  runtime path. Native ownership requires both logical-group state and a refresh
  operation. Runtime observations are imported into
  `logical_server_member_health` with adapter, evidence source, reason, lane,
  and the runtime-provided `checked_at`; import time never refreshes old evidence.
  Adapters without that complete capability use the existing local delay probe.
- Logical latency is the fresh latency of the member that was effective at the
  time of the runtime observation. When the effective member changes and has no
  fresh evidence, the previous member's latency is not projected as current.
- Member health is a canonical evidence layer backed by
  `logical_server_member_health`.
  It distinguishes `healthy`, `failed`, `stale`, and `unknown`; stale or unknown
  evidence is not treated as confirmed failure. Member probing remains bounded
  and diagnostic and does not compete with Mihomo's internal failover.
- Logical health is `usable` when at least one active member has fresh healthy
  evidence, `unavailable` only when every active member has fresh failed
  evidence, and `unknown` otherwise. A stale observation is insufficient for
  either `usable` or `unavailable`. `timeout` is a last-ping result, not a
  logical health state.
- Background selection runs every 300 seconds with a bounded budget of 12
  active-inventory members. Current effective members receive a reserved
  priority share; no-evidence, failed/stale, and due healthy members rotate
  through the persisted cursor. Healthy evidence has a 1800-second TTL and
  failed evidence a 120-second re-probe interval. A native adapter may coalesce
  selected members by logical group and refresh several groups in one operation;
  the cursor still advances over the bounded selected member set. Checks update
  canonical evidence and runtime observation but never select `vpn-auto` or
  choose a member inside a logical group.
- `member_id` remains stable internal identity. API member projection adds
  deterministic `presentation_index`, `is_effective_active`, freshness, health,
  latency, and checked/error fields; presentation labels such as `Node 1` are
  not identity.
- `vpn_auto=true` is VPN-auto membership. It keeps the logical server visible in
  the user-facing VPN-auto picker and eligible for manual/fixed selection.
- `vpn_auto_priority >= 0` is automatic eligibility. It allows selector and
  watchdog to choose the logical server automatically.
- `vpn_auto_priority < 0` is manual-only inside VPN-auto: the logical server
  stays visible in VPN-auto/global/manual target lists, but is excluded from
  automatic Mihomo/watchdog choice, automatic reselect, and automatic
  subscription/Xray auto pools.
- `vpn_auto_priority` `0..5` weights latency for auto-selection using
  direct weight semantics: `0` and `1` are 1x, `2` is 2x, up to `5` as 5x. It
  is not a strict ordering rank.
- `vpn_auto_priority_origin` records whether priority came from automatic
  defaulting, an explicit manual edit, or legacy state. Adding a default-priority
  server to VPN-auto auto-sets `0 -> 1`; removing it resets `1 -> 0` only when
  that `1` was auto-assigned. Manual priorities and runtime failover do not
  change `vpn_auto`, priority, or origin.
- An active `vpn-auto` logical server is valid only when it is still
  auto-eligible, present in the runtime selector, and has non-manual successful
  selector/watchdog/background health evidence. UI/manual ping results are
  diagnostics and must not keep a failed auto target valid.
- Automatic reselect builds runtime membership from Mihomo proxy inventory plus
  `vpn-auto` selector targets reported by controller health, so a logical target
  visible in the selector remains eligible even if the generic proxy inventory
  projection is partial.
- Watchdog failover treats confirmed TX-only upstream failure as unhealthy only
  after the existing debounce/cooldown confirmation. Real RX/response traffic
  suppresses failover even if an incidental probe returns an error.
- Recovery has two levels. After a confirmed problem, watchdog first asks the
  active runtime adapter to reselect the current logical group member and then
  checks for a distinct response-traffic observation. Only response traffic
  keeps the same logical server; latency/probe success alone is not recovery.
  If traffic remains absent, the adapter refreshes all `vpn_auto` logical groups
  and members, after which the existing selector chooses and applies a new
  logical server. FWRouter never chooses a concrete member.
- With active traffic, the default hard-failure timeline is one scheduler tick
  (up to 60 seconds), a second distinct stalled snapshot after the 60-second
  confirmation window, then a current-group refresh and at most four bounded
  candidate checks plus apply/post-check. The operational target is roughly
  three minutes from total group failure to a working logical server. Idle
  synthetic checks remain limited to once per 30 minutes and do not create a
  continuous keepalive stream. The 300-second cooldown starts only after an
  actual logical-server switch, not after internal member recovery.

## Diagnostics

Runtime diagnostics must distinguish TCP and UDP readiness separately:

- transparent listener presence
- transparent listener readiness
- transparent session materialization
- controller health
- selector state

A ready UDP TProxy listener alone is not enough to prove the LAN/Tailscale selective web path is healthy.

## Boot Relevance

- `fwrouter-mihomo.service` depends on network and Docker readiness.
- `/dev/net/tun` must exist before startup.
- Generated config must be valid before container start/restart.
- Backend startup may restore selector state after restart.

## Risks

- Treating Mihomo as the policy owner creates route drift and hides FWRouter classification bugs.
- Missing `/dev/net/tun` breaks the runtime.
- Selector drift can route traffic through the wrong server until recovery.
- Incorrect fallback in selective mode can send too much traffic to VPN.
- Rewriting config on every poll can create avoidable service churn.

Subscription refresh computes a semantic input fingerprint that excludes only
volatile persistence timestamps. A validated candidate is reusable only while
the current input fingerprint and candidate file hash still match; structural
candidate validation remains mandatory before promotion or restart. The
pipeline exposes compact `timings_ms` stage data for operational diagnostics;
preparation and apply totals use distinct keys.


## Fixed generation and publication contract (source branch, 2026-10-19)

The admin fixed API retains the full active independent inventory as its target
domain; auto/global-list preference flags are not admission criteria for that
API. The existing generation owner materializes the explicitly selected target
without adding it to the independent auto pool. With a concrete fixed intent,
`vpn-global` has only the canonical fixed target and `REJECT`, with `REJECT` as
the safe default. Auto/global-list alternatives cannot be retained from a native
selector cache during a pending fixed generation. The independent `vpn-auto`
group and scoped consumers remain available. Returning to auto materializes its
normal membership through the same generation owner before selection.

Fixed apply reserves the shared selection revision, binds Core intent/runtime
context and the owned generation receipt, and revalidates around native effect,
unlocked probes and durable completion. Startup must refuse unsettled,
mismatched, expired or malformed fixed state rather than replay an older applied
target. A failed operation may restore a preimage only while still owning the
fence and with sufficient native proof; uncertain effects remain explicitly
unverified. Enabled, pending and materialized membership are distinct from a
confirmed applied fixed selection.

Owned materialization and ordinary restoration have separate obligations. An
exact-revision generation restart may use its existing owner's verification
callback to prove fresh config/membership while the fixed selector remains
`REJECT`; this does not select a server or complete pending intent. Ordinary
startup/restart still refuses unsettled fixed state. The targetless compatibility
shape is limited to persisted desired/applied Direct and never establishes fixed
VPN proof. Active logical-profile fixed targets need their owned group and
members generated and independently read back, including when explicitly
selected outside the normal inventory window.

Inventory verification and explicit proof-only legacy admission remain owned by
the existing subscription generation mechanism. Missing markers do not permit
native generation preparation. Older loaded fixed layouts with auto/global
alternatives are not automatically accepted by this contract: exact current
candidate/native proof may remain blocked and requires separate disposition.
Source/native qualification and production acceptance are separate gates; this
section does not authorize or claim production deployment.

### Fixed-operation revision handoff (under qualification)

A structural generation can reserve the next selection revision before native
restart. For a unified fixed operation, that reservation and the existing pending
workflow must advance together in the existing owner's SQLite transaction. The
workflow retains both the source revision and the exact reserved operation; a
plain latest-revision match is not ownership evidence.

The existing protected last-good directory holds an immutable operation-keyed
preimage checkpoint. Its identity/hash belongs to that pending workflow, not to
generic runtime discovery. Native/publication/fingerprint verification must
produce a durable exact-operation receipt before the fixed owner commits its
intermediate selection phase. Resume uses the same operation and fresh proof;
UNKNOWN, foreign checkpoint or conflicting intent blocks without forced reload
or stale snapshot compensation. Membership preparation remains distinct from
selected-target proof and final Core/Mihomo/Xray job completion.

Final workflow completion commits before cleanup of its exact own checkpoint.
A retained protected orphan is not a new operation's proof. Raw checkpoint
contents and private paths are not public pending-state data. This section is a
source contract under qualification, not a deployment or native PASS claim.

### Fixed selector membership versus selection proof

Fixed native membership is independent of the requested selected target: a proven `{REJECT, fixed runtime target}` selector may legitimately remain on REJECT before the owned selector write. `require_selected=True` still requires the target to be selected for overall proof success; a valid membership result alone never completes the fixed job or legacy admission. Logical server identity and resolved native runtime name are separate domains and must remain bound by the captured generation/source fences. Native qualification of this correction is pending.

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
