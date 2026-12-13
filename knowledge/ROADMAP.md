## Current project checkpoint — 2026-12-13

**Current baseline.** Main [`f919e27`](https://github.com/Coxf0rd/fwrouter/commit/f919e27f182293b8c395096fe2cca7d3615f30d2) passed [Release Acceptance](https://github.com/Coxf0rd/fwrouter/actions/runs/49150779924) (16/16 jobs). PRs #97 (optional runtime boundaries), #99 (external traffic accounting), #98 (startup and staged validation), and #100 (rollback of a content-verified but unaccepted Stable) are integrated. Installed content is `VERIFIED_CONTENT` and the scoped service-health checks passed, but **native acceptance remains NOT_VERIFIED**. An unchanged startup can replace the existing routed Mihomo receipt with the ordinary input profile. The accepted Stable pin remains `1139714`; content identity, health and CI cannot replace native proof.

**Stage 6.4 remains open.** Preserve source-bound proof and selection fences across unchanged startup; establish a qualified upgrade and recovery path from an unaccepted installation before another release. Distinguish provider inventory visibility from runtime eligibility and Health; keep subscription import, provider discovery, runtime observation and traffic accounting with their existing owners. Qualify Core-only Selective behavior independently of managed-runtime success. LAN/TUN continuity, external-client E2E and host recovery remain separate evidence gates. The broad one-command follow-up and user-facing log-noise work remain deferred. No automation enablement, deployment or other production change is authorized by this plan. No intermediate release; 6.5 waits for 6.4 acceptance. Keep Stage 6A for measured work and the Stage 8 → 8A → 7 dependency order.

**Startup policy.** PR #98 supersedes the older 60-second full worker deadline below. Qualified full startup/recovery must complete within 90 seconds; `SLOW_STARTUP` remains strictly above 45 seconds. Minimal workers retain 15 seconds and the advisory engineering target is 40 seconds. This is not a measured improvement.

## Historical checkpoint — 2026-12-06

**Latest verified deployed baseline (2026-12-05):** Main `0fb684f7b978eb743f31787ed602ebadcdc5020f` qualified with exact-Main Release Acceptance [47556198306](https://github.com/Coxf0rd/fwrouter/actions/runs/47556198306), 16/16 jobs PASS. Its deployer is installed; application content remains accepted Stable `1139714da0363fe1043b7a4655f36e65a3906322` because the later changes were updater-only/content NOOP. Native proof, read-only deployment check, services and timers passed; rollback to `cab1103070e442ae648672f60e6d80615fdfde9f` and its SQLite backup are verified. PRs #94–96 are integrated and their scoped changes applied. This is local operational acceptance, not measured LAN/TUN continuity or external-client E2E. Prior `cab1103` qualification records remain [Release Acceptance 47183461313](https://github.com/Coxf0rd/fwrouter/actions/runs/47183461313) and [L6 47272042402](https://github.com/Coxf0rd/fwrouter/actions/runs/47272042402); these older runs do not qualify the new local package.

**Integrated milestones:** Stage 6.2 PR #80 (`d2d9243`) is integrated. Bugfix V1 PR #88 (`38ae301`) delivered B1–B3, B2.1 version pins and scoped B4 native QA; full LAN/TUN continuity, REALITY end-to-end, ARM64 and full staged rollback remain NOT VERIFIED. Stage 6.3 PRs #89 (`0f94cef`) and #90 (`1bcae58`) completed API documentation/OpenAPI contracts and Swagger UX/validation; UI redesign was outside that scope. PR #92 (`7411139`) separately integrated the secondary read-only UI. Stage 6.4 bounded automation/Xray proof/DNS NOOP work is integrated in PR #93 / Main `cab1103`.

**Current work order:** Stage 6.4 focuses on bounded Core/Services optional-runtime boundaries. Local implementation covers startup selector ownership, DIRECT/disabled override cleanup, unconfigured Xray observations, scoped-aware server-mode apply and VPN read-models. Shared runtime applicability preserves configured adapters, effective VPN dependencies, pending recovery and residual resources; valid terminal history alone is not a dependency. An absent optional runtime is reported as unconfigured/unknown without a controller probe or fabricated freshness, while required but unavailable or unverified runtime cannot count as healthy. Core policy readback, writer/revision ownership and operation-specific settlement remain mandatory; Core-only pending metadata is not itself VPN intent. DEV validation has passed on the installed managed runtime, including native proof, recovery readiness and timer restoration. Main promotion remains pending. Local external/custom VPN observations now follow the selected registration and its actual health capability; unsupported health/readback stays UNKNOWN and transport readiness is not functional or native proof. The established managed fallback policy is unchanged. Remaining promotion gates are one PR with mandatory CI, then Stable only after the user merges and the exact Main Release Acceptance passes. Full Core-only selective/native integration and unmeasured LAN/TUN continuity remain unqualified. The one-command post-install proof/self-upgrade continuation is deferred by the owner (2026-12-05); no automatic deployment is planned. Stage 6.5 stays deferred until 6.4 acceptance. User-facing log noise work is paused. Disabled subscription/selector automation remains disabled; no enablement is implied.

**Historical records below are retained.** Their dated “planned”, “pending”, and “not deployed” statements describe the state at that checkpoint and are superseded only by the explicit current status above.

---

## Historical priority — VPN degradation/recovery critical bugfix (2026-11-18)

`bugfix/vpn-degraded-policy-recovery` takes priority over Stage 6.4 D2.1; D2.1 is PAUSED until this bugfix is qualified. Preserve completed D1 acceptance. Investigate historical LAN connectivity loss with scoped degraded VPN/DNS DROP rules, unexpected drops where DIRECT was expected, and newly reported intermittent Xray-client internet instability with automatic recovery. These are incident observations; a common root cause is not established. Reproduce readiness transitions and stale-rule recovery, independently verify DIRECT/DNS/connection-state behavior and Xray/Mihomo egress dependencies, preserve genuine-outage fail-closed semantics, then qualify minimal corrections with targeted DEV regressions and independent QA. DEV nftables checks use private network namespaces; no Stable tests, networking changes or deployment are authorized. Real client acceptance and any DEV-deployment conflict with shared Stable resources remain explicit gates. Current bugfix acceptance also requires restart/recreate trigger review, unchanged-config reconciliation without runtime restart, lifecycle idempotency, necessary outage recovery and connection-preservation checks; correlate actual Xray/Mihomo incarnations with outages, configuration identity and native generations. Fix only reproduced redundant restarts; preserve required activation/recovery restarts. Do not start D2 or implement the deferred observations below in this bugfix.

## Network Runtime Stability — Bugfix V1 (2026-11-19)

**Initial planning status (2026-11-19; superseded by the current checkpoint above).** See [ROADMAP_BUGFIX_V1.md](ROADMAP_BUGFIX_V1.md) for the November 19 evidence, dependencies and acceptance criteria. **B1** separates subscription refresh, VPN Auto application and health outcomes. **B2** minimizes runtime changes and preserves semantic NOOP. **B3** limits rollback to affected components and rejects stale operations. **B4** qualifies recovery and measures TCP/UDP/DNS continuity in isolation. This plan preserves the existing VPN degradation/recovery priority and D2 contracts. Optional-module architecture remains in Stage 6.4 Core/Services.

## Stage 6.2 integration qualification record — PR #80 (2026-11-05)

The complete 6.2.1–6.2.5 branch is submitted as the single [PR #80](https://github.com/Coxf0rd/fwrouter/pull/80), `stage6/ci-test-architecture` → `main`. Integration preflight verified local and remote main at `cfb0a4540b672b22b43da8da81acdf91385742f6`, clean source at `62c14da1d10a49fe6b96dc970391d4d6421bd52e`, manifest v2/215 suites/16 closed authorized SKIP policies, unchanged dependency/runtime pins, workflow syntax, acceptance catalog and source surface. Product/API/schema/runtime configuration is unchanged. This qualification-record commit carries the existing `ci:full-acceptance` marker; actual hosted outcomes are not inferred from local QA.

**First hosted qualification attempt — FAILED, not accepted:** PR [42033678654](https://github.com/Coxf0rd/fwrouter/actions/runs/42033678654) and branch L6 [42033786873](https://github.com/Coxf0rd/fwrouter/actions/runs/42033786873), source `1bc34a88ad788246f9f83ecf2a9ea3ebeade5954`, fail before producer execution. The shared CLI argparse default references nonexistent `gate.MANIFEST_PATH`; helper-level tests did not exercise process entrypoint construction. This is a CI orchestration source defect, not runtime failure evidence. Correction uses the existing authoritative manifest constant and adds actual CLI subprocess/plan regressions; final required PR/L6 qualification must rerun at the corrected head. Independent correction QA PASSED: actual CLI Main-full-safe and invalid-L6-dispatch subprocess regressions pass (2 focused PASS; full gate contracts 125 PASS / 1 existing local SKIP); the tests do not depend on the checked-out commit message. Failed/superseded receipts never qualify later source.

**Authoritative integration receipts:** the [PR qualification record/body](https://github.com/Coxf0rd/fwrouter/pull/80) and [actual checks](https://github.com/Coxf0rd/fwrouter/pull/80/checks) publish final source SHA, PR and branch-L6 run IDs/attempts, original artifact identities, strict/offline verification and measured job costs. Those external run facts are deliberately maintained there without changing already-qualified Git source just to copy receipts into a self-referential commit. Only matching final PR head evidence is acceptable: required `Affected L0-L5 with hosted profiles` must use trusted full-safe selection, and branch L6 must retain its independent repeats. Branch/Pre-PR success never substitutes. Earlier source-level checkpoints below are historical and do not qualify a different SHA. A later source/documentation commit requires new exact-HEAD qualification.

Stage 6.2 is **not fully complete** before user-controlled Squash & Merge, actual-main CI/evidence and one separately authorized deployment/live acceptance. This task authorizes push, one PR, CI and evidence verification only; no merge, production or destructive host action. Approved host SKIPs remain visible/NOT_VERIFIED; Stage 9/L7/external-client gates remain separate. Stage 6A and Stage 8 → 8A → 7 are preserved; Stage 6.3 is not started.

---

## Current Stage 6.2.5 — measurement and final PR preparation (2026-11-05)

The owner accepted 6.2.1–6.2.4 within their documented source/verification scope and authorized 6.2.5 from `158f5f5725c974622c374ffa20edb1205940c7b2` on the existing `stage6/ci-test-architecture` branch. Current status: local Stage 6.2.5 implementation/review complete; READY WITH DOCUMENTED LIMITATIONS for final PR qualification. Stage 6.2 is not fully accepted. This current section supersedes dated status/attribution text below without deleting historical decisions/results. Stage 6A remains Measured Performance / Server-Wide Compose Audit, separate from Stage 6.2 CI/Test Architecture; Stage 8 → 8A → 7 remains unchanged. No Stage 6.3 work is authorized.

**Verified local outcome:** source/measurement commit `228c3af142e5a318557ebed132c6ad6ee18aa0a2` retains bounded worker measurements through existing sealed handoffs and regular/L6 bundles, without changing the DAG, shard allocation, caches, qualification policies or production code. Independent incremental QA PASSED after correcting routine phase naming and adding a worker→handoff→real producer-verification regression; routine suite totals are explicitly nested/non-additive and command CPU/RSS is not duplicated. Integrated affected/consumer contracts: 509 PASS / 1 SKIP (unavailable `/usr/bin/time`, not waived); safe host-policy execution: 3 PASS / 16 authorized SKIP (15 retired-QEMU, one host unavailable), host qualification NOT_VERIFIED. Manifest schema v2/215 suites/16 policies, all 213 original suite assignments, pinned inputs/Compose/catalog, Actionlint/Ruff/source surface and historical bundle content integrity checks PASS. Seven exploratory installer fixture failures were traced to exactly three preserved ignored `backend/.ruff_cache` entries absent from its pristine clone; clean disposable baseline passed all seven, with no installer/assertion change. Prior 6.2.1–6.2.4 acceptance is inherited within its recorded scope; incremental/integration QA is not a fresh broad audit. Hosted exact-HEAD PR/Main/L6 execution, current bundles/offline replay, granular per-node/cleanup timings and live acceptance remain NOT RUN or NOT MEASURED as applicable. No speedup is claimed.

**Measured decision:** retain the existing DAG, deterministic eight routine shards/max four, runtime boundaries, cache policy and independent L6 repeats. Actual hosted measurements are historical at `cfb0a4540b672b22b43da8da81acdf91385742f6`, not at this branch HEAD: Main run 41833555265 wall 490 s / 35.500 summed job-min; L6 runs 41833603309 and 42025975917 wall 484/464 s / 51.067/53.567 summed job-min. Hosted/packet dominate the observed tail; routine imbalance alone does not prove a workflow speedup from repartitioning. Setup/cache/runner conditions are not controlled matched experiments. See `docs/CI_V3.md` for per-job observations, source/run/attempt identity, cost definitions, receipt integrity and limits. No speedup, billing saving or near-optimality claim is made.

**Implementation direction:** retain bounded worker provision/command/resource measurements inside existing sealed producer handoffs and original regular/L6 bundles. Validate present measurement identity/schema/integrity through existing validators; legacy absence means NOT MEASURED, never zero or qualification PASS. Before/after resource snapshots are observations, not peak runner/cgroup use. Independent cleanup and per-node setup/call/teardown timing remain unmeasured where not recorded. Workflow setup/transfer/critical path use separately observed GitHub job/step metadata. Timings do not replace exact test inventories, native proofs, cleanup receipts or strict results. No competing measurement/acceptance framework or extra artifact family is introduced.

**Final Stage 6.2 boundaries:** manifest schema v2/closed runners and all 215 suites/16 reviewed policies; authorized host SKIPs visible and host NOT_VERIFIED, retired QEMU separate; real safe runtime/native/packet groups retained. Shared Branch/Pre-PR/PR/Main/L6 planning preserves affected selection, trusted PR full-safe promotion, actual-main smoke, L6 independent repeats and source/run/attempt isolation. Compact Job Summary is presentation; required machine bundles and strict offline replay remain authoritative with independent GitHub provenance. Full rerun is the qualifying retry; mixed attempts, missing/failed producers, missing selected tests, corruption and unauthorized SKIPs remain ineligible.

**Remaining gates:** local affected/static/integrated review does not prove hosted execution. After separately authorized push/one final PR, qualify exact final source through required PR checks/full-safe route and complete L6 as required, verify downloaded bundles independently. Only the user Squash & Merges; then verify actual-main CI/source/bundle. One separately authorized deployment and live acceptance follow; no pre-deploy/intermediate production deployment. Deployed-host checks remain manual/NOT VERIFIED until authorized; destructive recovery and physical-host/external-client gates remain separately authorized Stage 9/L7/live obligations. Do not infer a new deployed baseline from this source task.

The previously unpublished mirror/audit content is explicitly included in the final Stage 6.2 documentation scope; the owner-local canonical file remains outside Git. No push, PR, merge, release or production action is authorized by this task. The verified outcome above is a local source checkpoint, not hosted or production acceptance; earlier checkpoints below are historical.

---

## Current Stage 6.2.4 decision — CI Pipeline Consolidation (2026-11-05)

The owner accepted 6.2.1–6.2.3 within their documented scope and authorized 6.2.4 on `stage6/ci-test-architecture` from `66e33b21a3f72fe1d16c674f4aa30e64f23eb87b`. The implementation consolidates existing Python orchestration contracts, not a replacement CI/verifier framework. Status: IMPLEMENTED LOCALLY / independently reviewed; owner acceptance is pending. Hosted qualification and Stage 6.2 overall completion are not established. Stage 6.2.5 is not started.

**Implementation checkpoint:** local commit `158f5f5725c974622c374ffa20edb1205940c7b2` consolidates mode/base/plan preparation, planner outputs and producer-result validation through existing gate/parallel/L6 entrypoints. Optional exact-SHA Pre-PR uses a distinct check and non-promotional scope validated during aggregation, bundle build and offline replay; PR/main contexts and legacy bundle compatibility are preserved. Old/shared real-plan equivalence covers Branch, affected/trusted-full/foreign-fork PR, Main, Pre-PR and both L6 modes. Final independent QA: PASSED; targeted contracts 194 PASS / 1 SKIP (missing `/usr/bin/time`, not waived), safe affected regressions 371 PASS. Ruff/actionlint/manifest/catalog/source-surface checks PASS; 215 suites, 16 policies and existing DAG/limits/pins remain unchanged. Initial verification invocations without pinned Ruff PATH or the manual host-smoke reason failed as harness errors; corrected safe runs passed, and live-host smoke was not authorized or executed. Recommendation: ACCEPT WITH DOCUMENTED LIMITATIONS for source scope; actual hosted rendering/dispatch, exact-HEAD CI and qualification remain NOT RUN. No push, PR, merge, release or deployment occurred. This checkpoint and prior roadmap/audit edits remain local/unpublished; Stage 6A/history are preserved.

| Mode | Selection and qualification boundary |
|---|---|
| Branch CI | Existing fast affected L0–L1 selection and explicit unchanged-source NOT RUN; non-promotional, no full qualification claim |
| Pre-PR CI | Optional exact-SHA manual full-safe qualification on a non-main branch, explicit `RUN PRE-PR FULL` acknowledgement; the existing parallel workflow/DAG is reused, with a distinct `Pre-PR full safe qualification` terminal check and non-promotional evidence |
| PR CI | Preserve affected selection and the existing same-repository `ci:full-acceptance` trusted full-safe route; keep the exact `Affected L0-L5 with hosted profiles` required-check context for PR events. Pre-PR evidence cannot satisfy this event/check |
| Main CI | Full mandatory safe qualification of the actual merged SHA, independent main smoke, and separately verified actual-main evidence |
| L6 | Existing scheduled/manual full-safe regression, two independent hosted/provider/packet repeats and unchanged native proofs; branch L6 remains non-promotional, main L6 remains distinct from actual-main CI |

Share actual duplicated mode/context/base/plan preparation, planner outputs, producer requirements, exact source/run/attempt validation and failure/report handling through the established gate/parallel/L6 entrypoints. `gate.py` remains the manifest/test-selection authority and existing strict/offline validators remain authoritative. Bind Pre-PR mode to sealed machine evidence, not just an outer label; reject scope relabelling and wrong event/ref/SHA/run/attempt. Preserve external GitHub provenance verification: content hashes alone do not authenticate a run.

Keep existing parallel boundaries: routine shards depend on plan, build runs concurrently after plan, native/functional/browser/provider/packet jobs depend on immutable plan/build inputs, and final qualification waits for every required producer. Preserve shard counts, runner limits, cleanup ownership, native pins, all 215 registrations, 16 reviewed SKIP policies and compact 6.2.3 reporting. No QEMU, speculative sharding or timing optimization. Compare old/new selection, requirements and repeat policies before retiring duplicated paths; intentionally separate L6 layouts/semantics and diagnostic/L7/dependency workflows are not hidden promotion alternatives.

One stage branch and one final PR remain the workflow. The distinct Pre-PR check must not emit the protected PR name even as a skipped alias. No repository-settings or branch-protection change, push, PR, merge, release or deployment is authorized here. Actual deployed-host acceptance and destructive Stage 9/L7 remain separately authorized. Stage 6A and Stage 8 → 8A → 7 dependencies remain unchanged. Earlier canonical/mirror/audit text is retained below as history; these changes are local/unpublished.

---

## Current Stage 6.2.3 decision — CI Reporting & Evidence Simplification (2026-11-05)

**Implementation checkpoint:** local commit `66e33b21a3f72fe1d16c674f4aa30e64f23eb87b` on `stage6/ci-test-architecture` implements the compact native Job Summary and removes only the unused fast-lane download artifact. Original main/PR/L6 machine bundles, sealed handoffs, strict/offline verification, DAG/permissions/native pins and all 215 suite registrations / 16 approved SKIP policies are preserved. Final targeted reporting tests: 66 PASS; selected workflow/operator-contract tests: 97 PASS. Independent final QA: 269 PASS / 1 SKIP (existing unavailable `/usr/bin/time`, not waived); Ruff/actionlint/catalog/source-surface checks PASS. Static acceptance catalog remains 57 IDs. Final review corrected false human PASS from rehashed invalid SKIPs/non-passing outcomes and replaced unbounded L5 anchor dumps with counts. Recommended **ACCEPT WITH DOCUMENTED LIMITATIONS** for 6.2.3 source scope; actual hosted rendering, Actions artifact lifecycle and full qualification are NOT RUN. Stage 6.2 overall and final PR/main/L6 gates remain open; 6.2.4 is not started. No push, PR, merge, release, production operation or deployment occurred. This roadmap/audit checkpoint remains local/unpublished alongside preserved earlier edits.

The owner accepted 6.2.1 and 6.2.2 within their documented source/verification scope and authorized 6.2.3 on `stage6/ci-test-architecture` from `50d0c2ef577a7b1e94a607a554929ca5631ad8d6`. This decision supersedes only the earlier assumption that a downloadable final artifact is intrinsically required: retention now follows traced consumers. Stage 6.2 overall remains IN PROGRESS; 6.2.4–6.2.5 are not started.

**Human report:** native GitHub Actions Job Summary is the primary compact interface. Report PASS/FAIL/INCOMPLETE, execution scope, exact source/run/attempt, separately labelled suite/case counts, unique cases/repeated outcomes, active manual-host SKIPs versus retired-QEMU SKIPs, host NOT VERIFIED, available coverage/durations and bounded failures with attempt/log links. Aggregate successful suites; do not dump all node IDs, raw JSON or logs. Missing or invalid evidence cannot display PASS, including the accepted 6.2.2 visibility regression. Uncollected case counts and unavailable coverage are unknown, not zero or invented coverage.

**Artifact disposition:** retain exact original sealed producer handoffs for parallel consumers (1 day), one complete successful machine-verification bundle per qualifying PR/main/L6 run (7 days), and bounded failed/incomplete diagnostics (3 days). The main bundle is required by the maintained external UI-wrapper/operator contract (`installer/tests/fixtures/manual-deployment-contract.json`) and independent exact-source offline qualification; the private wrapper implementation/invocation is not verified here. The current public `installer/local_deploy.py` / `fwrouter-deploy` updater uses approved local Git source and has no artifact download consumer. PR/L6 bundles preserve independently replayable qualification after handoff expiry. The summary cannot replace original native/packet/producer/recovery evidence. FWRouter application source remains Git at the exact approved SHA; these artifacts are not application delivery. Remove only the presentation/debug-only fast-lane download artifact after tracing no machine/promotion consumer; keep its summary and bounded job logs. Phase-D, L7 and dependency-publication evidence have independent scoped consumers and remain unchanged. No new artifact cleanup service, write permission, retention waiver or competing evidence framework.

**Boundaries:** extend existing reporting/verification entrypoints, preserve strict aggregate/offline provenance, native proof, immutable inputs, CAS/fencing, cleanup, manifest assignments and exact approved SKIPs. Full rerun remains the qualifying retry; stale or mixed attempts and hard cancellation cannot pass. A summary is best-effort when final workflow execution is prevented. Pipeline DAG consolidation remains 6.2.4; measured sharding remains 6.2.5. One branch/one final PR and the existing user-merge/main-CI/separately-authorized deployment workflow remain unchanged. Stage 6A remains separate; no production operation or next-stage implementation is authorized.

Consumer details and implementation contract: `docs/CI_ARTIFACT_LIFECYCLE.md`; maintained plan: `knowledge/audits/STAGE6_2_CI_TEST_ARCHITECTURE.md`. Prior roadmap/audit bytes and decisions below are retained history; these local edits are not published CI or live evidence.

---

## Current Stage 6.2.2 decision — CI/manual-host boundary (2026-11-05)

**Implementation checkpoint:** local source commit `50d0c2ef577a7b1e94a607a554929ca5631ad8d6` on `stage6/ci-test-architecture`; correction implemented, independent source QA PASSED after fixing the visibility-status contradiction. Targeted contracts: 389 PASS / 17 SKIP / 0 FAIL (15 explicit retired-QEMU IDs, one explicit manual-host environment SKIP, one existing unavailable `/usr/bin/time` check, not waived). Gateway loopback HTTP: 15 PASS. Manifest v2 `2026.11.05.2`: 215 suites; all 214 prior suite registrations and 18 prior host-contract IDs retained; 213 unrelated rows, runner/profile/selection contracts unchanged. Static acceptance catalog: 57 IDs. Final visibility QA: 9 PASS. Recommended ACCEPT WITH DOCUMENTED LIMITATIONS for this source package; actual host smoke/full CI/live acceptance remain NOT RUN, and Stage 6.2 overall/final PR/main qualification remain open. Stage 6.2.3 is not started and needs separate authorization. No push, PR, merge, production operation or deployment. This roadmap/audit reconciliation remains local/unpublished alongside preserved earlier pending edits.

**Owner decision; supersedes the earlier QEMU/TCG proposal and its BLOCKED feasibility checkpoint only.** QEMU/TCG is rejected: no guest controller, image/overlay/QGA dependencies or planned virtualized-host CI qualification. Earlier dated decisions and evidence below remain historical. The owner accepted 6.2.1 at `56a825cc6cc600dc829b76e72f83c718df38605c` and authorized the 6.2.2 correction on `stage6/ci-test-architecture`; Stage 6.2 overall is still IN PROGRESS, with 6.2.3–6.2.5 NOT STARTED / separately authorized.

**Execution policy.** All tests that safely run in isolated GitHub Actions remain required there, including native Xray/Mihomo, Gateway/HTTP, Docker/runtime, packet/DNS/network, browser, security and recovery contracts under their existing profiles. Host-only classification requires an exact reviewed test identity, owner, environment/capability requirements, machine-readable skip reason and manual acceptance phase. CI discovers/selects these tests and retains explicit SKIP results; missing/duplicate/unregistered results, unauthorized skips and capability mismatches still fail closed. CI policy completion never implies host PASS. Emulator-specific retired test identities remain registered with retirement SKIPs, separate from genuine host acceptance.

| Package | Updated dependency / bounded exit |
|---|---|
| **6.2.1 — Inventory & Discovery Enforcement** | Accepted source checkpoint; schema v2, discovery, closed runner registry and existing assignments preserved |
| **6.2.2 — Execution & Integration Contracts** | Remove QEMU implementation; preserve generic identity/admission contracts and existing test IDs; validate exact authorized host/retirement SKIPs end-to-end through execution, strict aggregation/offline verification and visibility; document safe post-deployment entrypoints. QEMU qualification is no longer an acceptance requirement |
| **6.2.3 — Unified Result Bundle** | Unchanged sequence; extend the existing bundle with approved SKIP identities/reasons alongside PASS/FAIL/NOT RUN, diagnostics and applicable projections; never upgrade SKIP to host PASS |
| **6.2.4 — Pipeline Consolidation** | Unchanged dependency on 6.2.1–3 and existing qualification semantics; no virtualized host producer |
| **6.2.5 — Measured Parallel Optimization & Acceptance** | Unchanged dependency on 6.2.4; measured optimization and final PR/main/L6 qualification |

**Separate acceptance.** Actual deployed Debian/systemd/configuration/native state and physical network/client checks belong to separately authorized post-deployment acceptance; report PASS/FAIL/NOT RUN per observation. Read-only smoke is partial evidence and does not establish external VPN E2E. Daemon/service fault injection, missing binaries, destructive interruption/corruption and unsafe reboot remain separate Stage 9/L7 gates on qualified disposable infrastructure with explicit authorization, never ordinary production checks. Existing L7 inventory, profile, selection and acknowledgement are unchanged.

The maintained boundary/procedure document is `tests/acceptance/HOST_QUALIFICATION.md`; the Stage 6.2 audit contains the revised implementation disposition. No deployment or host execution is authorized by this decision. All five packages stay on ONE branch / ONE final PR. The agreed Audit → Implementation → One PR → Required CI → User Squash & Merge → Main CI → One separately authorized Deploy → Live Acceptance workflow remains unchanged, with no pre-deployment or intermediate production deployment. Stage 6A remains Measured Performance / Server-Wide Compose Audit; Stage 8 → 8A → 7 and the recorded Stage 6.1 deployed baseline remain unchanged.

---

# FWRouter — active roadmap

The authoritative canonical roadmap is `/решения/roadmap/fwrouter/ROADMAP.md`; this repository file is a deliberately maintained engineering mirror and may lag owner-local decisions, including newer roadmap checkpoints. Do not overwrite the canonical roadmap from this snapshot. The canonical Stage 6A Unified CI & Test Architecture design is `/решения/roadmap/fwrouter/designs/STAGE6A_UNIFIED_CI_TEST_ARCHITECTURE.md`. Stage 6A remains planned; this pointer does not mark it implemented or complete.

The pre-existing canonical pointer above is preserved verbatim; its CI-as-6A label is superseded by the current clarification below.

## Current Stage 6 decomposition and Stage 6.2 plan — 2026-11-04

**Current authority / planning clarification.** CI Pipeline & Test Architecture is **Stage 6.2**, not Stage 6A. The original **Stage 6A — Measured Performance / Server-Wide Compose Audit** remains a separate stage. Older “Stage6A — Unified CI” headings, 6A.1–6A.5 CI tables and the `STAGE6A_UNIFIED_CI_TEST_ARCHITECTURE.md` filename are retained historical planning inputs; this clarification supersedes only their stage attribution. Their accepted safety, inventory and evidence objectives are carried into 6.2 rather than discarded. The original 6A is not merely a companion backlog.

| Substage | Owned scope | Current status / dependency |
|---|---|---|
| **6.1 — Backend Restructuring** | Database lifecycle/schema-27 compatibility, lifecycle/state ownership, backend/security boundaries | Integrated and deployed; preserve recorded external VPN-client E2E limitation and accepted residuals |
| **6.2 — CI Pipeline & Test Architecture** | Discovery/runner/integration contracts, qualified CI, unified result bundle, shared pipeline and measured parallelism | PR #80 integrated; actual-main and L6 qualification are recorded in the current checkpoint |
| **6.3 — API Documentation / Swagger** | OpenAPI contract accuracy and Swagger UX/validation; secondary UI is a separate PR #92 scope | PRs #89/#90 integrated; no claim that the separate UI redesign is part of 6.3 |
| **6.4 — Core / Services / Internal Boundaries** | Bounded deployment/proof lifecycle work and internal authority/call-path ownership | PRs #93–97 and #100 integrated within scope; native acceptance and Core-only qualification remain open. No automatic release. |
| **6.5 — Repository Structure / Legacy / Final Integration** | Placement, reachability-backed legacy disposition and combined internal integration | Deferred until Stage 6.4 acceptance; no deletion based solely on age/name |

**Workflow for each Stage 6 substage:** Audit → separately authorized Implementation (possibly several internal tasks on one substage branch) → **one final PR** → Required CI → **User Squash & Merge** → Actual-main CI and required qualification → **one separately authorized Deploy** through the existing updater → Live Acceptance. No pre-deployment stage or intermediate production deployment. Past Stage 6.1/hotfix events remain historical facts, not authority to repeat deployment.

### Stage 6.4 work item — One-Command Deployment & Native Proof Lifecycle

**Current status (2026-12-05):** bounded deployment/proof and cleanup corrections through PR #96 are integrated and applied within their scope. The complete one-command post-install proof/self-upgrade continuation remains open and is deferred by the owner. Core/Services optional-runtime boundaries are the active bounded implementation work. The original design below remains a constraint set and future follow-up, not evidence that the full work item is accepted or authorization for automatic deployment.

**Objective.** A normal qualified production upgrade should complete through `sudo fwrouter-deploy`. Extend the existing updater and authoritative owners to handle required validation, protected backups, eligible owner operations, deployment, post-install native proof and final acceptance. Verified benign source updates or Docker container recreation must not require separate manual maintenance commands. Exact approved source identity and production authorization remain mandatory.

**A. IP-policy digest stability.** Audit all semantic digest inputs and their security relevance. Separate stable routing-policy semantics from ephemeral Docker veth names/ifindices so interface recreation alone does not invalidate Core attestation. Preserve detection of unauthorized RPDB rules, priorities/marks, routing tables, nftables semantics, IPv6 policy and other security-relevant changes. Preserve strict owner authority and fail-closed verification; never simply exclude interface facts without proving the replacement security contract.

**B. Source-bound native-proof lifecycle.** Audit invalidation when backend manifests or adapter fingerprints change. Make the existing updater complete eligible post-install reproof through the authoritative generation owner. Never reuse stale or old-source receipts as evidence for the new source. Preserve exact source/build identity, generation/inventory, revision, native-runtime and CAS/fencing contracts, with independently verifiable final proof.

**C. One-command deployment.** Audit unnecessary manual interventions across the existing updater/owner lifecycle. Integrate eligible Core reattestation, generation reproof and final acceptance into that same workflow. Safely coordinate background jobs through existing ownership/admission barriers during proof and deployment; do not disable jobs, bypass active-job checks or introduce a competing scheduler. Keep protected WAL-aware backups, CAS/fencing, checkpoints, rollback/recovery and strict admission intact. Stop safely on genuine drift, failed proof, ambiguous state or unauthorized change. No competing deployment framework, duplicate orchestration, unnecessary gates, background service or unconditional receipt refresh.

**D. Required regression and acceptance coverage.** Use disposable qualified fixtures/environments for failure injection; plan tests for:

- Normal source upgrades with changed backend/adapter fingerprints and current post-install proof.
- Docker veth recreation with unchanged policy, versus actual RPDB/nftables/IPv6 policy drift.
- Missing, stale, malformed and mismatched native receipts; unsafe source mismatches.
- Interrupted deployment and checkpoint recovery; failed owner operations, active-background-job conflicts and fencing conflicts.
- Post-install proof failure that cannot produce false deployment acceptance.
- Successful one-command deployment followed by independently verified native proof and a read-only updater NOOP.

**Acceptance criteria.** A standard qualified update completes through one user-facing deployment command; verified benign runtime changes need no separate manual reattestation. Post-install native proof is current and independently verifiable. Real policy drift and unsafe source mismatches still fail closed. Existing data, authority, recovery and administrative-access guarantees remain intact. The result adds no unnecessary architectural complexity. Stage 6A and Stage 8 → 8A → 7 remain unchanged; this item does not authorize starting Stage 6.3/6.4 now.

#### Approved deployment architecture and bounded plan — 2026-11-12

**Original planning decision (2026-11-12; implementation status is stated above):** the approved architecture and scope below remain applicable. They do not establish that the work item is fully complete or authorize unrelated Core/Services changes.

**Current capability and gaps.** Extend the existing `fwrouter-deploy`; do not create another deployment engine. Today its public updater requires a clean root-owned Git checkout and does not itself require actual-Main CI/trusted evidence or integrate the required backup and post-install native-proof lifecycle. `NOOP` checks installed backend/UI/host/readiness content. UI has content-addressed atomic publication, but there is no general live backend rollback. `safe_recovery.py` owns isolated backend recovery stages, not whole-release rollback. Native proof is not fully integrated into ordinary deployment. The installer self-match/deploy-component integrity guard prevents candidate self-upgrade without a compatible bootstrap path. The repository Xray Compose tag uses mutable `latest`; actual runtime image identity must be independently pinned/verified, so the tag alone does not establish runtime identity or reproducible rollback. Staged recovery tests do not establish production rollback.

**Stable mode.** The default `sudo fwrouter-deploy` selects current GitHub `main` by exact SHA and requires successful actual-Main CI plus trusted qualification evidence bound to that SHA. Reuse local Git objects/source content and fetch only missing content. Return `NOOP` when qualified selected content matches installed content, while reporting mandatory health and native-acceptance status separately; content identity/NOOP is never a health PASS. Explicit selection may use another qualified local source or verified release artifact. Preserve component deployment and compatibility checks. Stable denotes qualified Main provenance, not runtime health. No GitHub Releases workflow or manually maintained semver is required.

**Development mode.** An explicit command such as `sudo fwrouter-deploy --mode development --source /srv/fwrouter` consumes an approved local project directory, including uncommitted changes, without CI. Require explicit acknowledgement before replacing active Stable. Record source path, optional base Git SHA, dirty status, captured installed-content digest, and deployment operation. Never edit the developer’s directory. Do not create persistent Development snapshots or duplicate source repositories: prefer direct manifest/content verification and change fencing. Use immutable temporary staging only when direct-source fences cannot satisfy a demonstrated existing multi-file manifest/install-verification or atomicity contract; stage only the selected scope, never create an extra Git clone, disclose exact storage, and clean it after success unless an unfinished recovery operation pins it. Do not weaken trust checks to avoid copying.

**Retained application versions.** Keep at most Active plus the last successfully installed and accepted Stable rollback target. Do not delete source, backups, or evidence referenced by Active, rollback, or unfinished recovery. Temporary staging, caches, SQLite backups, and recovery evidence follow their own contracts and are not counted as retained application versions.

| Transition | Required result |
|---|---|
| Stable A → Stable B | After B passes installation and acceptance: B active, A retained as rollback. Do not promote B or discard the pre-update recovery baseline before acceptance. |
| Stable B → Dev X | X active; B retained as rollback. |
| Dev X → Dev Y | Y active; B remains the rollback Stable. |
| Dev Y → Rollback | Restore B through the verified rollback owner and compatibility plan. |
| Dev Y → Stable C | Require explicit confirmation; C active and B remains the rollback Stable. |

**Local rollback.** Provide `sudo fwrouter-rollback`, initiated locally by an administrator over SSH; no Git revert is required. Reuse updater, lifecycle owners and recovery contracts. Before execution show exact target, component differences, compatibility and affected state; require confirmation bound to the approved rollback plan. Validate source/runtime identity, structural SQLite compatibility (not schema number alone), backup integrity, routing/configuration, native proof and recovery eligibility. Preserve current database/user intent when compatible. Restore an older database only when necessary, safely supported, and explicitly authorized; never silently discard newer clients, credentials, assignments or configuration. Fail closed if rollback safety is not demonstrable. Merely switching SHA or replacing files is not rollback.

**SQLite backup and storage policy.** Audit every existing backup creation path and preserve mandatory pre-mutation/WAL-aware owner contracts. Do not create redundant database backups for ordinary code-only deployment unless required by migration, incompatible state change, rollback protection or another mandatory recovery contract. Preserve the backup needed by the retained Stable and never delete the only valid recovery material. Do not allow unbounded backup history. Align ordinary retention with Active/rollback lifecycle only where owner contracts permit; exact counts/ages and cleanup eligibility remain UNDECIDED pending the D4 owner-contract matrix and approval. Never invent a cap or waive mandatory backups. No backup cleanup runs while referenced by rollback/recovery lineage.

Stable identity is primarily the exact Git SHA. Every deployment and rollback must report backup, source/staging copy, temporary file, release-artifact/cache download status (`CREATED`, `REUSED`, or `NOT CREATED`), exact locations, bytes/disk use where measurable, cleanup performed, retained versions, and backup retention/cleanup eligibility. Report `NOT CREATED` explicitly; do not create hidden copies. Reuse existing storage/backup owners.

**Partial deployment.** Stable and Development may retain existing component-level deployment. Use existing installer contracts; compute dependency closure only when permitted by the approved plan. Bind exact source identity per installed component. Stable component vectors must be qualified and compatible; reject an unsafe mixed-version state. Preserve generated-configuration ownership, database compatibility, native-proof invalidation, checkpoints and recovery semantics.

**Deployment identity and read-only audit.** Implement/extend `fwrouter-audit` and `fwrouter-audit --full` over existing collectors. Maintain one authoritative deployment metadata record, not a parallel diagnostic source of truth. Record mode, authoritative version label, exact source SHA/path or artifact, dirty-at-deploy status, actual installed-content digest, deployment time/operation ID, component versions/source identities, native-proof freshness/source binding, service health, SQLite schema/integrity, routing consistency, pending operations, Stable rollback target/eligibility and its reasons. Detailed mode includes the storage report above. Labels must derive from authoritative metadata, never directory names or guessed tags. Audit remains read-only.

**One-command lifecycle.** A normal qualified deployment should complete through the existing updater command: source qualification; backup and compatibility admission; lifecycle/job coordination; component installation; authoritative post-install native proof; runtime acceptance; metadata publication; and safe retention cleanup. Preserve CAS/fencing, checkpoints, last-good, rollback/recovery, and fail-closed behavior. Coordinate background jobs through existing owners; do not bypass or disable them. The updater self-upgrade path must gain a compatible bootstrap while retaining source-integrity checks. Do not reuse stale proof or suppress genuine IP-policy drift: the Stage 6.4 digest work must distinguish stable policy semantics from ephemeral Docker veth identity while still rejecting RPDB, marks, routing-table, nftables, IPv6, or other security-relevant drift.

**Bounded implementation sequence.** All production-changing tasks use the common authorization and safety rule below; each task has its own disposable verification and does not imply a production deployment.

| Substage | Scope, reuse and dependency | Verification and measurable exit |
|---|---|---|
| **6.4.D1 — Deployment identity and updater self-upgrade** | Add authoritative operation/source/content identity and compatible updater bootstrap; reuse current installer integrity checks. First dependency. | Test clean/dirty and source-integrity cases, self-upgrade interruption/recovery, and Development source identity; exact deployed identity is reproducible and integrity checks remain fail-closed. Resolve trust when `_find_source_commit` cannot identify an uncommitted Development source without creating a persistent Development archive. Production authority: source/backup admission and separate deployment authorization. |
| **6.4.D2 — Stable/Development source policy** | Add exact-SHA qualified Stable and acknowledged local Development selection to `fwrouter-deploy`; reuse Git objects, manifests and installer. Depends on D1. | Test exact-Main and verified-artifact provenance/evidence, NOOP with separate health/native status, unavailable source, dirty input, acknowledgement, source mutation fences and no writes to developer source; selected content identity is exact and rejected input never installs. Define how an uncommitted Development active release can be trusted as the installed-side OLD input for lifecycle transfer/recovery from installed content metadata, without treating it as a Stable rollback target or creating a hidden persistent source archive. Production authority: common rule. |
| **6.4.D3 — Native proof, IP policy and lifecycle coordination** | Integrate eligible Core reattestation, generation reproof and job admission via existing owners; depends on D1–D2. | Test benign veth recreation versus actual RPDB/nftables/IPv6 drift, current/stale/malformed/source-mismatched receipts, active-job and fencing conflicts, proof failure; only exact-current proof permits acceptance. Production authority: common rule. |
| **6.4.D4 — Two-version retention and SQLite/storage policy** | Track Active and accepted Stable; derive cleanup from backup/recovery owners; reuse WAL-aware backups. Depends on D1–D3. | Test all five transition rows, backup created/reused/NOT CREATED decisions, referenced-evidence retention and interrupted-operation cleanup; no referenced or sole valid recovery data is deleted. D4 must propose and obtain approval for backup retention counts/ages from actual owner contracts before implementing cleanup; ordinary retention must not become unbounded. Production authority: common rule; approve retention rules before cleanup. |
| **6.4.D5 — Local Stable rollback** | Add plan-bound local rollback through updater/lifecycle/recovery owners; depends on D1–D4. | Disposable tests cover compatible current DB, incompatible structural schema, missing/corrupt backup, newer user intent, confirmation mismatch, interrupted rollback, and rollback FROM Development whose original directory was later changed or removed TO the retained Stable; unsafe rollback fails closed. Define trusted installed-content/temporary-owner-input handling without persistent Development snapshots. CI tests do not claim physical-host rollback verified. Production authority: explicit separately authorized rollback. |
| **6.4.D6 — Read-only deployment audit** | Add concise/full output using the authoritative record and existing health/proof collectors; depends on D1 and metadata from D2–D5. | Tests prove exact identities/storage/eligibility are accurate, missing metadata is explicit, and both modes perform no writes. Production authority: none for read-only audit; live data access must follow existing redaction/access contracts. |
| **6.4.D7 — Integrated deployment and recovery qualification** | Verify end-to-end updater, source switch, proof, acceptance, metadata and retention; depends on D1–D6. | Exercise Stable→Stable, Stable→Dev, Dev→Dev, Dev→Rollback and Dev→Stable in disposable fixtures; interruption/recovery and false-acceptance cases fail closed; successful run ends with independently verified exact identity and `NOOP`. Hosted tests do not establish live rollback. Production authorization: one separately authorized post-merge deployment, no pre-deployment. |

**Common production safety rule for D1–D7.** No task authorizes production mutation by itself. Before each separately authorized production operation require qualified exact source where applicable, existing admission, a backup decision/evidence of CREATED, REUSED, or NOT CREATED under mandatory owner contracts and the approved D4 policy (never waive a required backup), independent administrative access, and a supported recovery path. Preserve owner authority, source identity, data/configuration and fail-closed fences; stop on ambiguity. Use disposable fixtures for destructive/interruption tests. No task authorizes a pre-deployment or intermediate deployment.

**CI/CD disposition.** Initial implementation remains administrator-initiated over local SSH; Stable CI qualification remains mandatory. Only optional pull-based GitHub-button plus server-poller integration is deferred until local Stable/rollback exists and receives separate approval. Initial deployment remains manual SSH with no automatic deployment. Do not introduce public deployment APIs or inbound SSH ports, and do not use production self-hosted runners; any later trigger must retain GitHub-hosted runners and outbound-only server polling.

#### Deferred CI simplification policy — approved 2026-11-12

This is an approved future cleanup direction, not a D1 workflow change or a reopening of accepted Stage 6.2. Separately authorize and qualify its implementation before retiring any current selection, transport, repeat, required-check or evidence contract.

| GitHub event | Future mode | Required purpose |
|---|---|---|
| Feature-branch push | Smoke | Fast affected checks; no full qualification claim. |
| Pull request to Main | Regression | Complete required safe regression; failure blocks merge. |
| Merge/push to Main | Release Acceptance | Exact actual-Main qualification required for Stable deployment; PR/branch success cannot substitute. |

Each mode must have a concise GitHub Actions Job Summary with PASS/FAIL/INCOMPLETE, accurate test totals, failures and authorized SKIP reasons. Successful Main qualification must retain one final independently verifiable acceptance artifact. Eliminate unnecessary uploaded intermediate artifacts and duplicated reporting workflows only after proving equivalent transport, producer completeness and offline verification; required cross-job handoffs remain until a qualified alternative exists. Preserve exact source/run/attempt identity, strict inventory/completeness checks, native/network qualification and fail-closed acceptance. Destructive host/recovery testing remains separately authorized on qualified disposable infrastructure. Existing PR/Main/L6/manual/scheduled profiles, required check names and machine evidence remain unchanged in D1. This policy does not authorize production CD.

#### D1 authorization checkpoint — 2026-11-12

The owner separately authorized only 6.4.D1 from qualified Main `ef35495188e25457ef0a4f61ded879ce6eb4b5d5`: authoritative deployment identity and a qualified explicit updater self-upgrade transition, with focused tests/independent QA/required PR CI. D2–D7, Stable/Development selection, retention, rollback, audit CLI and workflow refactoring are not implementation scope. Existing Stage6.1/6.2 closure and maintenance acceptance remain recorded in the canonical roadmap; Stage6.3 and the rest of Stage6.4/6.5/6A/8→8A→7 are not silently reordered or started. No merge/deploy or production owner operation is authorized by this source task. D1 source checkpoint (2026-11-13): one deployment identity record separates requested source, content-verified components and incomplete operations. UI-only retries finish the same owner stop before publication even when the backend digest is unchanged. Git lookup/export and the trusted evidence verifier use a sanitized Git context, preventing inherited repository/configuration or replacement-object overrides from redirecting lifecycle code. The explicit exact-Main qualified transition atomically replaces only the updater module while preserving the wrapper and application provenance. Legacy metadata is UNKNOWN; native proof and deployment acceptance remain NOT_VERIFIED. Local regression and independent review qualify source behavior; merge readiness additionally requires the PR's exact-HEAD required CI. Source/CI qualification never establishes live deployment.

**Stage 6.2 baseline and direction.** Source `cfb0a454`: 213 registered tracked test files, 212 safe main/L6 selections, 3,501 unique IDs / 3,547 L6 executions. Exact-main CI `41833555265` and L6 `41833603309` passed as recorded; their successful final bundle is already one per run. Confirmed gaps: missing `tests/acceptance/test_*.py` discovery glob; implicit runner/adapter contracts; no current host/systemd/reboot qualification; separate success/failure result schemas; absent final JUnit/coverage projections and per-node timing. No existing current test suite outside the manifest was established. Existing invariants and exact-source evidence remain authoritative; historical L6 success is not a source-wide discovery proof.

Use the existing manifest, gate/qualified runners, strict aggregates and offline verifier. Reuse `execution_group` as owner and the existing profile selector; introduce a closed runner/capability/identity-adapter contract. Preserve exact native/packet/browser/security/recovery evidence, source/run/attempt identity, CAS/fencing, cleanup, repeat minima and fail-closed acceptance. Extend one final result bundle to collectible completed failures, with canonical test outcomes PASS/FAIL/SKIP/NOT RUN and run qualification PASS/FAIL/INCOMPLETE. Retain required temporary handoffs and 1/7/3-day transport/success/diagnostic policies. Hard cancellation may prevent a final artifact and cannot qualify. Full rerun is the supported qualifying retry; partial reruns remain nonqualifying without an equivalently strict approved provenance contract.

| Implementation package | Dependency and bounded exit |
|---|---|
| **6.2.1 — Inventory & Discovery Enforcement** | Accepted audit; fix discovery, add explicit runner registry references and reconcile owned file/case identities. Unassigned/duplicate/excluded/unknown/incorrectly skipped fixtures fail closed |
| **6.2.2 — Execution & Integration Contracts** | 6.2.1; preserve proven isolated native/packet/HTTP coverage, implement only missing component × failure-mode cells. First prove a disposable Debian QEMU/TCG guest capability with an independent controller, isolation, clean reboot and cleanup; no KVM assumption or production fallback |
| **6.2.3 — Unified Result Bundle** | 6.2.1 identities and 6.2.2 producer contracts; extend existing envelopes/aggregator/offline verifier for PASS/FAIL/INCOMPLETE, partial diagnostics, JUnit/applicable coverage and adversarial provenance/completeness checks |
| **6.2.4 — Pipeline Consolidation** | 6.2.1–3; share orchestration while retaining PR/main/L6/L7/release semantics and required check. Retire old routes only after same-source inventory/evidence equivalence |
| **6.2.5 — Measured Parallel Optimization & Acceptance** | 6.2.4; collect per-node/provision/cleanup/transfer cost before scheduling changes, then benchmark justified partitions/caches and independently qualify final PR/main/L6. No arbitrary browser shard, job count or coverage-dropping exemption |

**Acceptance / deferred gates.** Every required non-live test has a resolvable owner/runner/profile and exact result; no missing/corrupt/mixed-attempt/unauthorized-SKIP evidence can pass. Final bundles remain independently replayable and failures remain ineligible. Required host capabilities must be qualified or explicitly reviewed as a scope blocker, never silently waived. Host-guest feasibility/cost is NOT VERIFIED until 6.2.2 executes its admitted spike. Stage 9 retains broader supported-host/configuration and real physical/deployment acceptance; destructive L7 stays separately acknowledged on a qualified disposable environment. Synthetic DHCP/IPv6 can become CI where supported; real external client/NIC/router/provider facts remain separately authorized live checks. Source/CI never establishes live acceptance.

**Original Stage 6A preserved:** matched performance measurements and the server-wide multi-project Compose/service-ownership audit remain after Stage 6. Audit dependencies, networks, volumes, secrets, startup, health, updates and per-service recovery, with Core/routing/admin/rescue independently operable. Mass migration stays deferred until the accepted Stage 8/8A/7 and host/recovery boundaries; it does not block FWRouter Stage 7. **Subsequent dependency order remains Stage 8 → Stage 8A → Stage 7**, with existing Stage 9/release obligations unchanged. No Docker migration or later-stage implementation is authorized.

Detailed evidence, component/failure-mode matrix, host feasibility contract, package scope/tests and decisions: [Stage 6.2 audit and implementation specification](audits/STAGE6_2_CI_TEST_ARCHITECTURE.md). This is an owner-local/uncommitted documentation update, not published implementation or completion.

---

## Stage 5 closure: preserve simple local deployment (2026-10-30)

The final source package preserves the small, manually selected local deployment
workflow through the existing installer, lifecycle/source transfer, selected host
publication and atomic UI publisher. The public command adds `--check`, explicit
local source selection and completed-checkpoint NOOP without private orchestration,
automatic backups, schema migration or automatic rollback. It does not fetch or
deploy a newly merged main automatically.

Live Stage 5 services and all four scheduled timers have been restored; native
proof is PASS and the installed generation is verified. External VPN client E2E
remains NOT VERIFIED, so production acceptance is PARTIALLY VERIFIED. The generic
command in this source package is not yet installed on production; its source
qualification and owner-only merge are separate from the existing live result.
The older one-operation installed command requires its historical pending
checkpoint and cannot perform another update after normal checkpoint completion.
This source package removes that limitation; publishing it does not claim that
the running command has already been replaced. Stage 6 is outside this closure.

## Explicit reproof for verified subscription generations missing native receipt — source implementation (2026-10-26)

The strict native-proof reader can report `INCOMPLETE` for a verified
subscription generation created before native owner receipts existed. The
operator-confirmed `admit-legacy` path already collects fresh source, runtime,
Core and Mihomo evidence for this case, but its already-verified branch closed
the private checkpoint after writing only the Mihomo UDP receipt. It skipped
the existing generation promoter, so `generation.native_proof` remained absent.

The bounded source correction adds a strict opt-in that issues a private
capability only for an exact verified digest/revision reproof and routes that
path through the existing promoter and its final durable/runtime fences. A
complete strict-reader compatible receipt is mandatory only for this opt-in.
The default verified legacy reproof keeps its established Mihomo receipt
behavior and does not require the newer full Native Generation tuple. Any
incomplete strict capture, revision change or stale fence leaves the checkpoint
and last-good marker intact; an existing good proof is not overwritten. Normal
pending generation promotion retains its existing optional receipt behavior.
Regression coverage reads the persisted SQLite field with the strict native
proof validator and preserves the default legacy reproof behavior. This records
source/test scope only; no production admission, reproof, deployment or live
proof is claimed.

## Preserve host traffic collector readiness guard — source implementation (2026-10-25)

Historical source `69bc636` added an API and database readiness check to the
host traffic collector, but that shell change was absent from the current main
source while the installed host retained it. Since the host installer copies
`host/libexec/fwrouter` into `/usr/local/libexec/fwrouter`, a later standard
host deployment could replace the working installed guard with the unguarded
source wrapper. The source now restores the bounded health gate: unavailable
`jq`, unreachable API, and non-ready health defer this timer run successfully;
healthy status continues through the existing traffic collection API. A
private curl and real-jq subprocess regression covers defer and ready paths. This is a
source-only correction; no host install, live check, commit, or push is claimed.

The historical commit also changed backend startup scrub behavior, startup
tracing, and event contracts. These are separate backend changes and are not
part of this host preservation package; compare each against current source
before considering any further port. The historical accounting test and shell
readiness change are distinct: no accounting rewrite is included here.

## Core rollback snapshot-state correction — implementation (2026-10-25)

`CORE-ROLLBACK-SNAPSHOT-STATE` is a high-priority prerequisite of Manual Verified
Deployment completion, not Stage 5. Apply saved the prior nft table but did not
persist the metadata consumed by rollback. Missing metadata could cause a
false-success rollback that removed policy without restoring the saved table.
Source review and isolated actual-shell control flow reproduced the defect;
this does not establish a production outage or real-kernel failure injection.

The separate fix preserves the existing Core owner/revision/CAS contract, adds
durable prior-state capture and validation before destructive recovery, and
qualifies atomic owned-nft replacement and prior routing restoration. Actual
shell negative tests and a real hosted packet recovery scenario are required.
Exact-HEAD CI and independent QA remain pending until final results are recorded.
No live host-helper installation, Core apply, generation reproof, timer catch-up
or private wrapper activation is authorized. Historical checkpoints are retained.

## CI V3 integration complete on main — 2026-10-23

PR40 and PR41 are integrated in actual main `ada32a1d350d20fd3b2246a4ca1ab050231d0b86`. Actual-main mandatory CI run [39960680360](https://github.com/Coxf0rd/fwrouter/actions/runs/39960680360), attempt 1, passed all 16 runner jobs, strict aggregate, main smoke and final evidence publication. Full main-mode L6 run [39960739951](https://github.com/Coxf0rd/fwrouter/actions/runs/39960739951), attempt 1, passed all 19 runner jobs and offline evidence verification: 2,659 unique test IDs, 2,702 executions, all PASS. Native, packet, hosted/provider repeats, cleanup and safe-recovery qualification passed. This supersedes the implementation-pending CI V3 wording in the chronological checkpoints below without changing their historical results. It does not establish Debian/systemd/reboot parity, L7, private wrapper qualification or production deployment authority. PR35 remains Draft; its private F3/F5 gates and deployment STOP are separate.

## CI V3 — visible parallel qualification (2026-10-23, in progress)

Owner-merged PR39 is now main `ccb8de81be68585d95a327e6d1835ea7387de24a`. Actual-main [39912198441](https://github.com/Coxf0rd/fwrouter/actions/runs/39912198441), attempt 1, passed all eight jobs; its main Evidence Bundle passed trusted-source offline replay including main smoke and safe recovery. This supersedes only the pending-main-verification wording of the historical PR39 checkpoint below.

Owner-merged PR40 is now main `21b68e479f0a92e136714a75d251d7dfac920881`. Actual-main [39956032026](https://github.com/Coxf0rd/fwrouter/actions/runs/39956032026), attempt 1, passed all 16 jobs; its downloaded main evidence bundle passed offline verification with exact-main requirements. PR41 was rebased onto this main without losing its two implementation commits. Its pre-retarget final source `3ad7bf5bd0dc7108276ab570056aece7160cfeed` had successful mandatory PR and branch-L6 runs plus offline bundle replay, but those runs predate the rebase. Current PR41 requires fresh exact-head mandatory CI and L6 after retargeting, then final independent review; actual-main L6/release qualification remains distinct. CI PR trigger is restored to main-only. No production, PR35, deployment wrapper, or automatic CD change.

CI V3 PR A is a separate source-only workstream: deterministic manifest-owned routine partitions, visible Unit/Contract/Integration/Smoke execution, separate native QCP/Xray jobs, exact node/coverage reporting and preserved strict required check/artifact lifecycle. Implementation checkpoint `d7421ee` passed full CI [39949236288](https://github.com/Coxf0rd/fwrouter/actions/runs/39949236288), all 16 runner jobs, strict aggregate/safe recovery and downloaded-bundle offline replay. Observed execution: 2,646 unique IDs, all PASS, no missing selected file. Wall452s versus baseline458s; runner-minutes29.08 versus26.0, a single-run comparison without a speedup claim. Exact final-head CI/review remains required after this documentation checkpoint; owner merge and actual-main verification remain separate. No production or private-wrapper changes, no CD, no automatic merge. The owner confirmed the separate production rollout was complete before implementation began; this is not a new production acceptance claim.

Initial PR B design-only sequencing was superseded by explicit owner authorization to implement parallel full safe L6 on a separate stacked branch above qualified PR A. Preserve two independent hosted repeats, strict regression aggregation and complete evidence. Stacked qualification does not substitute for actual-main verification; only the owner merges A then B. Existing L6/L7 and feature-push contracts remain separate. See [CI V3](../docs/CI_V3.md). PR35 remains Draft; private qualification and installation authority are unchanged.

### CI V3 PR B — parallel full L6 implementation (2026-10-23, qualification pending)

Owner-authorized PR B is being implemented as a separate stacked branch above PR A. The current design expands the existing scheduled/manual full-regression workflow to 19 GitHub-hosted runner jobs across eight logical jobs: plan/build, eight deterministic routine shards capped at four concurrent, two independent repeats each for ordinary hosted/provider/packet profiles, two independent native profiles, and one strict aggregate/publisher. It preserves complete safe-manifest selection, exact-ID and L5-anchor coverage, two independent receipts per hosted profile, the existing strict aggregate, safe-recovery qualification and L7 exclusion. No additional baseline authority or deployment path is introduced.

Cross-job handoffs expire after one day, bounded failure diagnostics after three days and the complete strict-replay L6 bundle after seven days. Branch-mode bundles are non-promotional and all L6 bundles set deployment eligibility false. Release qualification still requires fresh L6 for the exact main SHA plus independent actual-main CI for that SHA; neither L6 nor this change proves host-native L7 or production acceptance. **The current stacked implementation has not yet passed a real exact-head L6 GitHub run and downloaded-bundle offline replay.** Implementation/workflow summaries, source tests and earlier L6 evidence are not substitutes. Performance/resource comparison remains pending; no speedup claim is made. See [CI L6 contract](../docs/CI_L6.md).

## CI V2 artifact lifecycle — proposed source contract (2026-10-23)

A separate infrastructure package from main `0a0ce14` preserves the eight CI V2 jobs, required check and strict exact-SHA/attempt aggregation while separating runner-local files, one-day cross-job evidence and seven-day complete successful evidence bundles. PR evidence is distinct from actual-main deployment evidence; bounded failed-run diagnostics retain three days. No writable PR token or privileged cleanup workflow is introduced. Historical artifacts are inventoried conservatively; policy changes do not retroactively delete prior evidence. See [artifact lifecycle contract](../docs/CI_ARTIFACT_LIFECYCLE.md).

Qualification, independent review and exact-HEAD PR CI are required before review readiness. The new actual-main bundle path must be confirmed after an owner merge; a PR event is not actual-main verification. Expired/missing evidence means NO DEPLOY, never a fallback to a green badge. Private wrapper adaptation/pins and PR35 F3/F5 remain separate and blocked; no private files or production resources are modified. Only the owner merges; this package creates no deployment authority or automatic CD. This checkpoint is proposed in the feature branch, not published in main.

## Sequential Atomic UI / Native Proof integration — 2026-10-23

PR36 was Squash and Merged by the owner into main `765a355e57c70935fd54699b04ee01f2fb82709e`; the actual-main workflow [39845388758](https://github.com/Coxf0rd/fwrouter/actions/runs/39845388758) passed. PR37 is being integrated from that exact main. Its existing Native Proof implementation and PR36's atomic UI publisher, shared installer lock, safe-recovery dependency closure, tests and catalog entries are retained. Cross-contract regressions run the real publisher through initial directory-to-pointer and managed-pointer-to-pointer transitions. One fixture lacks its owner native receipt and stays `INCOMPLETE`; another uses explicitly synthetic stable component readers to exercise the collector's complete `PASS` contract and checks unchanged backend, durable owner-fence and component-proof hashes across both switches. The synthetic `PASS` is test-contract evidence only and does not claim real Xray/Mihomo/Core fingerprints or live proof.

Focused integration tests and manifest/QCP inventory validation pass locally. Full mandatory CI V2 and independent review are still required on the final integrated PR37 commit; prior PR37 CI does not qualify this combined tree. PR37 remains Draft until those gates complete. Production is unchanged; PR35 remains Draft and its private wrapper stays uninstalled and execution-blocked.

## Atomic UI publication — bounded implementation qualification (2026-10-23)

The owner authorized a separate installer fix from main `64f3cc7802244c056e2bb1ea156b37e8318e6465` after PR34. Main CI39765147823 passed the exact squash with mandatory main smoke. The confirmed tar-overlay interruption defect can expose a mixed static UI tree. This package prepares and validates a complete immutable release before an atomic same-filesystem pointer exchange, preserving the previous complete tree. Backend compatibility and protected-file/lifecycle ownership remain required; browser requests spanning releases are not a transactional browser session.

Source implementation, isolated interruption/security tests, independent review and exact-HEAD CI are separate gates reported in the feature PR. Production is unchanged and this entry grants no deployment or merge authority. PR35 stays Draft; its private wrapper remains outside Git, uninstalled and production-blocked pending exact-chain requalification with both this fix and the separate read-only fenced native-proof contract. Existing manual wrapper results remain 138 isolated tests and independent QA PASS with the two deployment blockers identified, not production readiness.

Final review of PR36 later reproduced a backend check-to-switch race: an overlapping installer could write backend files after UI compatibility validation but before pointer exchange. The current PR36 worktree adds a common lock for cooperating backend/UI installer calls and direct publisher restoration. The focused installer test file passes 34 cases, and two exact disposable chroot runs with the lock helper passed separately. Independent source review passed; full exact-HEAD CI for this correction remains pending, so the earlier PR36 readiness statement is superseded until that gate passes.

## Manual verified local deployment — owner decision (2026-10-22)

This checkpoint supersedes the proposed Secure Gated CD implementation direction without rewriting earlier decisions. CI V2 is implemented; automatic production CD is not. The owner selected a manually invoked, root-controlled local deployment verifier. GitHub provides read-only remote-main and exact-main CI evidence only: no GitHub-to-production administrative access, pull agent, root broker, scheduled deployment or merge-triggered deployment.

The privileged wrapper and configuration must live outside the public repository and must never update through PR/merge/pull. Preparation and qualification occur in private isolated staging; installation into its final root-owned location and first production execution require separate owner GO. Deployment code must come exclusively from verified already-local Git objects/checkout; remote mismatch means STOP, never fetch/pull/checkout. Unsupported schema/backend/network/native/recovery scope must defer to the existing controlled manual procedure. Implementation, negative security tests, independent QA and exact-source qualification remain open; a Draft PR is not activation permission. The implementation/public-contract PR will be separate from this documentation reconciliation PR, with no competing edits to this roadmap before the documentation PR is merged by the user.

GitHub security debt remains: the inspected active ruleset requires PR/squash and strict required CI with no bypass actors, but approving-review count is zero, Code Owner review is disabled, Actions permits arbitrary actions and administrative SHA-pinning enforcement is off. No settings were changed. CI PASS proves the declared tests, not the safety of arbitrary code. See [manual deployment architecture decision](audits/manual_verified_deployment_2026-10-22/DECISION.md).

## Final post-rollout audit — 2026-10-22 (PARTIALLY VERIFIED; external gates open)

Read-only initial/final checks confirmed installed main `d313dcf`, schema27 integrity/FK, the original65 native identities, preserved93 node credentials,7 accounts,7 clients,12 node identities and83 override targets/TTLs, generation18 verified and routing in_sync. Public subscriptions returnedHTTPS200 with verified TLS; protected host configuration and normal services/timers remained stable. No new rollout, restart, migration, CRUD, reconcile or checkpoint mutation was performed in that audit.

The owner subsequently reported successful client connectivity from an external device. This is recorded as owner-reported external connectivity, not as instrumented comprehensive acceptance. Complete DNS-leak and fresh authenticated external SSH/Rescue/SFTP evidence remain unavailable. Formal acceptance stays PARTIALLY VERIFIED and recovery external-evidence closure remains open. Historical server-originated public VLESS HTTPS/UDP DNS PASS is retained with its original scope. Private raw evidence remains with the operator and is not published. No new functional milestone is activated by these reports.

## PR33 manual production rollout — completed (2026-10-22)

PR33 was user-merged into `d313dcf4f4dc997527c505aa8fbb746c29870c63`; [main CI39680667412](https://github.com/Coxf0rd/fwrouter/actions/runs/39680667412) passed full qualification including main smoke. The controlled full installer `--deploy --all` exited0. Guarded source transfer, offline SQLite26→27 dry-run/apply, integrity/FK, historical-row preservation and already-current no-mutation verification passed. Consistent backup and restore-copy checks were verified before mutation. No old-backend/schema rollback was attempted.

Normal startup, Gateway, subject worker and four timers resumed. Protected host files and backend configuration were preserved, including the reviewed local traffic-collector readiness guard. StealthSurf VLESS, Core routing intent and existing native identities were retained without forced selection or provider-side changes. The initial controlled-stop systemd observation declined safely; its bounded retry completed.

An isolated temporary alias-only Xray client passed virtual POST, repeat, desired/applied readback, physical NULL FK/kind vpn_auto and native vpn-global checks. An actual systemd subscription refresh preserved explicit intent. DELETE restored inheritance; API deletion removed the temporary client and restored exactly the original65 native identities. Generation18 is verified with candidate/verified digest parity and no active recovery checkpoint. Credentials/accounts/clients, original override targets/TTLs and Core routing were preserved; refresh observation/apply timestamps legitimately changed. These historical acceptance results do not authorize another deployment.

## Read-only fenced native proof — bounded owner contract (2026-10-23)

The owner authorized this independent correction from qualified main `64f3cc7802244c056e2bb1ea156b37e8318e6465` to unblock private manual-deployment qualification. Existing verified inventory metadata does not by itself establish full current native parity. The supported read-only proof must bind SQLite generation/ownership, Xray, Mihomo and Core evidence to stable fences; missing legacy evidence, concurrent mutations and unavailable runtime readback must block PASS. No admission, candidate staging, apply, refresh, reconcile or new generation owner is permitted in the proof path.

Implementation, native/security regression tests, independent QA and exact-HEAD full CI remain separate feature-PR gates. See [bounded source correction](audits/read_only_fenced_native_proof_2026-10-23/REPORT.md). This does not activate the private wrapper or close production/external acceptance. PR35 remains Draft, uninstalled and production-blocked; source changes require separate exact-chain private qualification and eventual user-reviewed integration.

## Virtual Xray VPN-auto override POST — source correction (2026-10-22)

Bounded defect correction from actual main `e1c4aa9` after merged PR31/32. PR32 squash is single-parent with exact qualified feature-tree inclusion; main CI39670417991 passed including mandatory main smoke. This supersedes the pending-integration gate below without changing its historical receipts. [PR33](https://github.com/Coxf0rd/fwrouter/pull/33), `fix/virtual-xray-vpn-auto-override`, fixes virtual target persistence without starting Stage5 or changing production.

Explicit virtual target and DELETE differ in durable intent/TTL/audit and Xray binding projection; preserve Core-owned `vpn-global`, including global fixed enforcement. The existing override row now has a minimal discriminator, atomic schema26→27 migration and API projection of the virtual ID; real-server FK and historical NULL semantics are preserved. Baseline API negative control reproduced the FK defect; final targeted tests52 passed, independent QA passed with7 synthetic checks. Source/local review is complete; exact-HEAD hosted/native/packet qualification is the required PR33 CI V2 gate and is reported there. Serial POST/DELETE leaves global selection revision unchanged; no endpoint expected-revision parameter is invented. Deployment/live acceptance require separate GO; no deployment or merge. See [bounded correction report](audits/virtual_xray_vpn_auto_override_2026-10-22/REPORT.md).

## CI Pipeline V2 — source and reference qualification complete (2026-10-22)

Separate infrastructure task in [PR32](https://github.com/Coxf0rd/fwrouter/pull/32), `feat/ci-pipeline-v2`, from main `059f49bfe130529607a5f49153d592cf487754dc` (PR31 merged). Eight isolated jobs implement immutable plan/build inputs, parallel unit/ordinary/provider/packet/native execution and the unchanged required check. Full reference `5a44a59`/run39665954573 attempt1 passed2121 registered nodes, exact178-file selection, native proof, three hosted partitions, cleanup and safe-recovery qualification. Required check rejected both a real unit failure and the attempt2 partial rerun with missing current-attempt artifacts despite retained upstream SUCCESS. No protection/fencing/coverage weakening.

Measured reference workflow wall7m57s versus V1 21m23s; total runner-minutes23.93 versus21.32 (12.3% higher summed runner time for62.8% lower observed wall). Single qualified observations, not a repeated CPU-matched benchmark. Final optimization removes redundant host dependencies while retaining full unit/native locks and pinned Ruff/build inputs; independent review passed. Latest PR32 required SUCCESS remains the final optimized-HEAD/review-readiness gate, with final run measurements retained in its artifacts and PR report. Only the user may Squash and Merge; actual main-event qualification follows that event. No product/runtime change, production operation, CD, deployment or agent merge. See [CI V2 report and results](audits/ci_pipeline_v2_2026-10-22/REPORT.md). Earlier refresh checkpoints retain their historical status.

## Scheduled refresh correction — deployed acceptance 2026-10-22

This checkpoint supersedes the IN PROGRESS gates below without removing historical results. PR31 remains OPEN; no merge/CD was performed. Qualified runtime source `e0069978357c9c3bf10c628c12871c6315b2c009` passed full mandatory CI39653755064: aggregate eligible, no blocked/missing/not-run qualification levels, native/hosted/packet receipts and safety gates passed,42 qualified-child cases with no skips. The ordinary local subprocess-lock omission was exercised in the qualified cohort. The cancelled742eda2 run is not qualification.

- Full clean-export `installer/install.sh --deploy --all` exited0, installing backend/UI/Mihomo/Xray/host/docs. Controlled lifecycle stop and expected operation/old/new manifest CAS source transfer completed; final rollout6cdbaba6-6618-4805-b467-2af9a763e747 is complete, no pending units. Installed backend manifest isf7410de86c5debec27bcad92a43d0d0efe910e70e11b0ca1530b08df94e3fea1. Normal API startup, Gateway/subject worker and four timers resumed. The reviewed local traffic-collector readiness guard and all27 protected host files plus backend.env were preserved exactly. No runtime-engine mass restart, provider-side mutation, forced selection or manual SQLite/marker edit occurred.
- Three consecutive actual systemd subscription-refresh oneshots (requested_by=systemd_timer) succeeded: b1d7672a-04ae-49c9-ba8b-fef3929c27e2,0a9fc3ed-278c-4726-abfa-ee56d7bf9630,a0e14750-033e-4489-be79-fea06d7e4979. Each applied/promoted/runtime_verified=true, preserving65 native identities and all durable account/client/provider/identity/credential rows. During each cycle the legacy all-subject hash changed across sampled observations while the version3 owned-subject hash stayed stable; all three jobs passed native publication.
- Final generation16 is verified, digestf69035de4587792965250095450088d5c9dc8e1351e9b16c0e56359a294c6d2f, equal to an independent digest of current571-entry historical inventory. Candidate and verified revision/digest agree; no active generation checkpoint. Each observed cycle had a changed inventory digest and received fresh native proof before publication. These cycles do not establish a wholly unchanged-provider no-op benchmark; no stale candidate or unjustified verified assignment was accepted.
- Final Core enforcement is global_selective_enforced; traffic enforcement/intent/native context match, selective/VPN egress readiness true, no missing requirements, no degraded state and no live/artifact routing drift. StealthSurf remains exclusive with saved/observed/applied VLESS and binding/applied revision5. Both public subscription domains return200 with TLS verification; server-originated public VLESS→Xray→Mihomo→StealthSurf passes HTTPS204/200 and UDP DNS after all cycles. UI/API health/state return200/healthy. No systemd failed units remain.
- SQLite schema26 integrity/FK passed. All93 credential rows, one provider credential, seven accounts, seven clients and12 node identities remain exact against quiescent pre-install backup. Native65 users match runtime/config after each cycle. Protected LAN/Tailscale SSH banners passed; StrongSwan/DNS/Tailscale remain active. External client FWRouter E2E, exhaustive DNS leak/arbitrary UDP audit and authenticated external Rescue/SSH remain NOT VERIFIED.

Causal evidence includes transition candidate write16:00:55.690Z, successful local validation16:00:56.427Z, persisted network-none Mihomo validator subject16:00:57Z and refresh failure16:00:57.996Z. Historic pre/post fingerprint categories were not retained, so the complete old delta is not claimed reconstructed. An isolated negative control using the old table-fingerprint function fails the transient-validator regression as expected; corrected source passes. Initial negative-control harness was rejected by safety bootstrap before tests; only its corrected isolated run is causal evidence.

Private receipts/backups: `/root/fwrouter-recovery/refresh-fence-20261022/` (CI_RECEIPT.json, deploy/DEPLOY_RECEIPT.json, live-scheduled/RESULTS.json, FINAL_LIVE_ACCEPTANCE.json). This final update changes documentation only; installed runtime code remains the qualified e006997 version. Future optional-module architecture and the unrelated virtual-target POST defect remain in their owning roadmap gates.

## Scheduled refresh input-fence correction — 2026-10-22 (IN PROGRESS)

PR30 was Squash and Merged at `29295706b97e63ea050727227e5b909282e47147`; its single parent/tree inclusion and mandatory main CI39631621189 passed. The prior pre-merge checkpoints below remain historical. This bounded follow-up uses `fix/scheduled-refresh-input-fence` from that actual main; merge is not authorized.

Production remains on qualified runtime source7f88192. The scheduled refresh at2026-10-21T16:00:30Z failed at16:00:58Z with `MIHOMO_STAGE_INPUTS_CHANGED_AFTER_VALIDATION`, leaving candidate12 pending and verified11 retained. No active Xray recovery checkpoint existed. SQLite/job history identifies a new network-none subject for the pinned Mihomo validator image at16:00:57Z, recorded by Docker inventory during native validation, with no IP or server override. The fingerprint currently includes every subject row although unrouteable validator inventory cannot generate a Mihomo subject route. Historical pre/post fingerprint payloads were not retained; the exact full delta cannot be reconstructed from that job. Safe diagnosis records only category/column hashes, never secret-bearing payloads.

Standalone native validation, shadow rendering and full shadow staging passed with stable input categories. A subsequent ordinary API scheduled-refresh job9e0ece60-2ea4-4704-8bce-3f36e7b3f7e6 passed native/runtime verification and publication through existing ownership/fences. This recovers the pending state to verified revision13 but does not establish a source fix. The scoped correction must preserve every actual server/mode subject route dependency, source/base/routing fences and fresh native validation; no blind retry or stale-candidate acceptance. Initial tests/QA passed307 full affected tests plus22 staged-candidate/exclusive-source tests, but root final review identified a missing no-override Xray activity/deletion dependency; the initial742eda2 CI was cancelled and no deployment occurred. The bounded correction now retains Xray/vless subject rows as well as server/user override subjects and passed13 focused regression/review tests, including direct binding activation/deletion projection. One subprocess-lock test is NOT RUN locally and requires qualified hosted acceptance. Exact-HEAD mandatory CI/native qualification, authorized full installer deployment and multiple consecutive normal refresh/live preservation checks remain pending. No provider-side change, forced VPN selection or manual database/checkpoint edit is permitted.

## Current PR30 acceptance and integration authorization — 2026-10-21

This checkpoint supersedes the pending-policy, Mainboss-primary and merge-held statuses preserved below. The user accepted removal of the expired Proxen generated profiles and explicitly authorized Squash and Merge after this roadmap update. PR30 is still open at the time of writing; final documentation-HEAD mandatory CI, merge and actual main CI remain separate pending gates. Qualified/deployed runtime source is `7f881920fc170176ea2396758c091ef561959880` (mandatory CI39606876545 SUCCESS); the final documentation update changes no runtime code.

- StealthSurf is now the exclusive VPN-auto provider through its canonical API operation, with valid native selector readback. Its existing remote VLESS/REALITY/gRPC configuration is preserved; no provider-side PATCH, protocol/server switch, new engine or official Linux client was used. Server-originated public automatic VLESS tests passed HTTPS204, egress HTTPS200 and UDP DNS; both public subscription domains passed HTTPS200 with TLS verification.
- Expired `sub.proxen.app` was removed through the supported API, after30 canonical API override removals returned those subjects to global automatic selection. No direct SQLite mutation was used. The initial source DELETE saved intent but failed runtime publication with `MIHOMO_STAGE_INPUTS_CHANGED_AFTER_VALIDATION`; targeted canonical StealthSurf refresh then passed native validation and published verified generation revision11, digest `369a65c8a2aa9218da117d01a25c5b3760c5cafda2c1343a4a9d6ca30ecd292c`. The exact transient input-change cause is UNKNOWN; the fence was retained. First-attempt DELETE runtime convergence is not claimed as PASS.
- Source-owned generated Proxen subjects/profiles were retired: native identities95→65, exactly30 removed; all other65 retained exactly. The user accepted this outcome before authorizing merge. All93 credential rows, one provider credential, seven accounts, seven clients and12 node identities remain exact; credentials were not revoked/rotated. SQLite schema26 integrity/FK checks passed. The571-entry inventory count includes historical rows and is not an active-identity count.
- Normal API startup, Xray, Mihomo, Gateway, subject events and four timers were restored. Direct qualified backend/docs redeploy7f88192 completed through the installer; controlled rollout `b0c42560-64b6-405b-b1e5-9e76cf83d7b1` completed with no pending units. Protected host configuration and administrative access were preserved in the recorded acceptance scope.
- Remaining confirmed API defect (Stage5 server/subject contracts): POST of the synthesized `virtual:xray:vpn-auto` target is accepted by validation but fails transactionally on the server-override foreign key because no persistent server row exists. It was not fixed or bypassed; supported DELETE override was used instead. Add a bounded regression/correction in its owning milestone before claiming this virtual POST works. No routing/credential/data loss resulted from that failed transaction.
- External-device FWRouter E2E, exhaustive DNS-leak/arbitrary UDP acceptance and authenticated external Rescue/SSH remain NOT VERIFIED. Working standalone Happ is not external FWRouter acceptance. Future simultaneous active runtime adapters remain a deferred Stage8/8A/7 requirement; no Runtime Registry was implemented.

Evidence: [protocol stabilization report](audits/protocol_compatibility_stabilization_2026-10-21/REPORT.md); private redacted-receipt sources under `/root/fwrouter-recovery/protocol-stabilization-20261021/` and `/root/fwrouter-recovery/stealth-primary-delete-proxen-20261021/`. Backups/private profiles are not published. Earlier exact checkpoints remain historical evidence; their local/uncommitted labels describe their original recording time. Merge authorization does not enable CD or imply another production restart.

## Historical source and roadmap state before PR30 — 2026-10-21

PR29 is merged in main at `0bf8a031940c32615883a1b29a322477ac76b353` (PR #29, “retain resource diagnostics and adopt 60s startup readiness”); main workflow [39491652809](https://github.com/Coxf0rd/fwrouter/actions/runs/39491652809) completed SUCCESS. Its source qualification was exact commit `7c181cc3c9e35747c32f8fd41d8d86c832166fd3`, required workflow [39487766109](https://github.com/Coxf0rd/fwrouter/actions/runs/39487766109) SUCCESS, including hosted startup42.7113s. These are source/CI results, not production/live acceptance. PR24–PR27 and their exact historical evidence remain preserved below and in their handoffs; this checkpoint does not rewrite or replace those outcomes.

PR24–PR27 are merged in main at `94724aaa221aac90af08c3affef7a59acae76de1`, a single-parent squash of PR27 head `17b1ecfd1cedd31047406f9b866e04e5ad5270ae`. Main workflow [39438911410](https://github.com/Coxf0rd/fwrouter/actions/runs/39438911410) completed SUCCESS: mandatory suite required, exact source/plan/profile bindings, three hosted receipts and cleanup, aggregate eligible, 2047 PASS/0 FAIL/0 SKIP. This source/CI result is not production or full host acceptance.

The PR24–27 handoffs record qualified last-good recovery, durable Core intent/apply fencing, selective-auto transition and migration qualification, then fixed-mode lifecycle and strict admission. See [PR #24](https://github.com/Coxf0rd/fwrouter/pull/24), [PR #25](https://github.com/Coxf0rd/fwrouter/pull/25), [PR #26](https://github.com/Coxf0rd/fwrouter/pull/26), and [PR #27](https://github.com/Coxf0rd/fwrouter/pull/27). The server-only controlled deployment stop report (`knowledge/audits/controlled_deployment_94724aa_2026-10-20/FINAL_HANDOFF.md`, not published in Git) remains the boundary for production facts: current installed state and preflight were not read there, so production eligibility is not inferred.

**Stage 5 is READY but NOT STARTED.** Its server configuration and persistence contract work awaits a separate authorized production review and explicit user decision. This readiness authorizes no production read/write, deployment, admission, restart, migration or release acceptance. The interrupted fixed-mode checkpoint without a qualified preimage remains **BLOCKED**; destructive fixed-mode L7 recovery is NOT RUN. Full Debian host/reboot/recovery, external-client E2E, long-soak and Production Live Acceptance remain separate open gates. The P0 security and positive external-E2E residuals remain tracked in the [decision register](PROJECT_MAP/DECISIONS/ROADMAP_DECISION_REGISTER_2026-10-15.md).

Exact superseded active checkpoints are preserved in [the original mirror archive](history/roadmap_reconciliation_2026-10-20/MIRROR_BEFORE.md) and [canonical archive](history/roadmap_reconciliation_2026-10-20/CANONICAL_BEFORE.md). The reconciliation evidence is summarized in [the dated report](audits/roadmap_reconciliation_2026-10-20/REPORT.md). The canonical roadmap is `/решения/roadmap/fwrouter/ROADMAP.md`; this file is its Git mirror. Earlier evidence and its scope are not rewritten.

## Approved target architecture and active sequence

The approved target is a native Debian/systemd Core that independently owns durable intent, routing, apply, CAS/fencing and recovery. Docker, UI, Xray and Mihomo are not required Core dependencies. Optional specialized runtimes integrate through versioned adapter contracts. This is a future architecture decision, not a claim that the target has been implemented. Preserve the existing ownership, native proof, fail-closed, last-good and recovery contracts as each stage defines its interfaces.

1. **Stage 5 — Server Configuration and Persistence Contracts (READY, NOT STARTED).** Define supported server parameters and durable configuration through a headless API and API-first normal CLI. Keep the strict offline maintenance CLI separate. Then perform a separate Database Architecture & Integrity Audit and implement only evidence-based DB changes. Preserve the existing configuration/security matrix and expected outcomes.
2. **Stage 6 — Internal Restructuring.** Refactor large internal areas in bounded packages while preserving behavior and public APIs. At this source snapshot, `xray_subscription_service.py` is 7,647 lines, `services/selector.py` 2,415, `settings.js` 4,400, and `admin.js` 1,772. This stage is internal restructuring, not physical extraction.
3. **Stage 6A — Measured Performance and Server-Wide Compose Audit.** Measure performance before optimization. Audit Compose and service ownership across multiple functional projects, with host-critical services independently operable. Defer mass migration until after Stages 8/7 and host qualification. Server-wide migration is not a blocker for FWRouter Stage 7.
4. **Stage 8 — Core/Adapter Contracts.** Define small versioned contracts while specialized internals remain independent. Specialized formats, protocols, provider models, runtime configuration and lifecycle stay distinct; do not create a global subscription model or universal parser. Direct transformations are acceptable only when unsupported input fields are not silently discarded.
5. **Stage 8A — Adapter Registry and SDK (mandatory before Stage 7).** Specify the registry, SDK, manifests, capabilities, compatibility, errors, security, examples and contract tests. Third-party code must not run inside privileged Core or receive arbitrary SQLite access. Give each adapter least authority and explicit ownership.
6. **Stage 7 — Physical Extraction.** Extract Xray, Mihomo and UI only after Stage 8 and 8A contracts are accepted, then run a Post-Extraction Audit. UI control is a separate Docker component and remains a client; it has no routing authority and is not a runtime adapter.
7. **Late telemetry.** Go/Docker telemetry and traffic accounting follow Core/DB stabilization and extraction. Use bounded collectors, buffering, deduplication, backpressure, retention and redaction with least privilege. Do not migrate Core to Go or grant telemetry routing authority.

Do not expose an external API before a reviewed security design exists. Preserve Stage 9 host/recovery and Stage 10 release gates. Source or CI success does not prove production acceptance. The [decision register](PROJECT_MAP/DECISIONS/ROADMAP_DECISION_REGISTER_2026-10-15.md) owns detailed dependencies, priorities, security findings and unresolved gates.

## Test Architecture & CI Stabilization — CLOSED; ongoing event policy

PhaseA/B completed, PhaseC completed in agreed scope, PhaseD/E accepted. The earlier PR5 PRE-MERGE/BLOCKED/main-pending wording is historical and is preserved in snapshots/reports. Wrong third-party PyPI `backend` packaging was replaced by content-verified local `fwrouter-api`; GHCR publisher/independent digest-pinned fresh-source consumers and real isolated Network Testbed were verified in the agreed scope. Independent native proof, packet captures/counters, CAS/fencing, cleanup and false-green rejection remain required.

| Event | Required policy |
|---|---|
| Feature branch push | Fast affected L0–L1 |
| PR to main | Affected L0–L5 with selected native/browser; final explicitly marked trusted PR uses full mandatory safe L0–L5 |
| Actual main push | Full mandatory safe L0–L5, exact-source packaging/integration/native smoke as required by workflow |
| Nightly/manual/release policy | Separate L6 full regression; record actual run, not inferred PASS |
| Authorized manual/release | Separate qualified L7 failure/recovery; never automatic production fault injection |
| Dependency image changes | Trusted GHCR publisher; read-only digest-pinned consumers with current checkout code |
| Diagnostic branch | Explicit targeted diagnostics without unnecessary duplicated expensive tests |

Stable required check: `Affected L0-L5 with hosted profiles`. Required proof missing/FAIL/CANCELLED/TIMEOUT or unjustified SKIP blocks acceptance. `ci:full-acceptance` selects all existing safe primary L1–L4 suites plus L0 and L5 anchors; it is not scheduled/manual L6 or L7. A post-merge main event can only be checked after merge and is not an impossible precondition for it. Reverify settings/event checks when changed; the last accepted policy is not a new live GitHub-settings audit by this documentation task.

## Development workflow — Git and release policy

One independent task/milestone → one feature/fix branch → one PR → one single-parent squash commit in main. Intermediate branch commits are allowed. Source/tests/docs/roadmap travel together. Required checks precede user-controlled Squash and Merge; no agent merge or direct main push. Completed head branches are deleted under the accepted auto-delete policy only after inclusion is verified; unfinished operational work is preserved. Historical retain-branch wording is superseded, not an alternate current policy.

| Repository setting | Last accepted policy; not changed here |
|---|---|
| Squash merging | ON |
| Merge commits / rebase merging | OFF / OFF |
| Automatically delete merged head branches | ON |
| Main protection | PR + strict up-to-date stable required Actions check; no ordinary bypass/direct push |
| Production auto-deploy | Absent; CD DEFERRED |

CI → PR review/required checks → user Squash and Merge → actual main verification → RC → applicable release/manual/host acceptance → separately approved deployment → Production Live Acceptance. Merge/approval is not deploy authority. `/AGENTS.md` is not edited in this task.

## Test policy for subsequent implementation milestones

Use [Test Architecture contract](PROJECT_MAP/TEST_ARCHITECTURE_AND_CICD_FOUNDATION.md): affected L0/L1/L2 plus necessary L3/L4, L5 for shared contracts; full required PR safe scope at final promotion and every main push; L6 scheduled/manual/policy only; L7 qualified disposable/release only. Report exact Source/Tests/Commit/Deploy/Live receipts and PASS/FAIL/SKIP/NOT RUN/BLOCKED, never classify missing work as PASS.

## Operational Performance Fixes — accepted source scope; residual evidence tracked separately

The former PR22 closure block is superseded by later exact-source PR24–27 qualification and merge evidence above; PR29's subsequent startup-policy and diagnostics change is recorded in the current checkpoint above. Operational source work is accepted in its demonstrated bounded scope; this does not close production, full Debian host, external E2E, long-soak or release gates. Preserve historical package measurements and dispositions in the dated audit handoffs. Do not reopen completed packages or start optimization from this roadmap alone. D-12 is PARTIALLY EXPLAINED only as to observed work at two historical deadlines; the underlying 30–45s startup variability cause remains UNKNOWN. Retain bounded resource-only sampling; temporary paired diagnostics are removed. This provides no evidence of acceleration.

### Timeouts & Thresholds Audit — PARTIALLY EXPLAINED; startup policy revised 2026-10-21

P1, owned by the same Operational re-audit, coordinated with Stage5 lifecycle and Stage9 host acceptance. The user explicitly approved a 60s qualified API-readiness deadline with a 45s warning threshold on 2026-10-21; this is an operational policy revision, not measured acceleration or a waiver of startup/recovery failures. Earlier45s outcomes remain historical evidence. Healthy qualified startup at or below 45s passes normally; strictly above 45s and at or below 60s passes with `SLOW_STARTUP` and measured elapsed/resource evidence; unready beyond 60s is TIMEOUT/FAIL. Any safety, integrity or recovery failure is FAIL at every duration. The 40s goal remains advisory. The change does not explain historical 30–45s variability. Resume D-12 causal work only on >60s startup timeouts, a failure trend, new matched evidence, or an approved performance budget. Optional optimization remains within existing Stage6A measurement/approval; none is implemented here. Other timeout changes are not authorized by this decision. Trace each value to introduction/history, intended failure outcome, event boundaries, environment/workload and test evidence. A time budget does not replace CAS, fencing or native proof.

| Historical value | Confirmed current meaning / remaining audit |
|---|---|
|40 seconds|Advisory hosted startup engineering target; not a hard PASS assertion. PR11 startup41.4643s did not meet this target |
|45 seconds|Historical hosted hard ceiling; now the slow-startup warning threshold. Healthy qualified readiness at or below45s passes normally; strictly above45s and at or below60s passes with `SLOW_STARTUP` and measured elapsed/resource evidence |
|60 seconds|User-approved qualified API startup/readiness hard deadline. Healthy readiness must actually complete within60s; unready after60s is TIMEOUT/FAIL with retained diagnostics. Safety/integrity/recovery failure remains FAIL regardless of elapsed time; this is not a universal Debian live-start SLA |
|120 seconds|Source systemd `TimeoutStartSec` operational API start budget; distinguish unit/readiness scripts and historical installed versions |
|20 seconds|Source systemd `TimeoutStopSec` operational stop budget; not a benchmark target or permission to cancel durable writers |

Sources: `tests/application_acceptance/test_runtime_scale.py`, its conftest and `host/systemd/fwrouter-api.service`; these are source facts, not a new inspection of installed unit limits. Exit: reviewed threshold register with provenance, measured p50/p95/tail/headroom, environment sensitivity, timeout/error/cleanup behavior and change justification. Preserve truthful unready/failed state and bounded shutdown; never increase a timeout solely to hide a regression. Historically, Package1 hosted startup40.1817s passed the then45s hard ceiling but misses40s advisory by0.1817s; live journal startup26.104s is a different workload/environment. Historical PR11 values remain in evidence. No new universal SLA is invented.

## Stage 5 — Server Configuration and Persistence Contracts — READY, NOT STARTED

**Entry:** after the separate authorized production review and explicit user decision; inventory supported server parameters, ownership and current intent/generated/native representations first. **Work:** define parameters for interfaces, IP/subnets, gateways, ports, DNS/DHCP, paths, domains, runtime parameters, module configuration, Docker networks/mounts/volumes, secrets and permissions without hard-coded deployment assumptions; specify validation, headless API, API-first normal CLI, separate strict offline maintenance CLI, installer/defaults, update/migration, confidentiality, backup/restore and rollback. Version configuration and migrations; keep user intent, generated configuration, applied/verified state and last-good distinct. Update and restart contracts preserve state. Generated output is not user intent. **Exit:** reviewed parameter schema and security/configuration matrix, API/CLI examples marked planned until implemented, idempotent persistence/migration contracts, and a separate Database Architecture & Integrity Audit plan. Stage5 is READY but NOT STARTED; this roadmap authorizes no production operation.

### Configuration Matrix & Security Acceptance — retained Stage 5 contract

Priority: high release correctness; Stage5 defines supported contracts, Stage9 executes acceptance after relevant Core/config/module interfaces stabilize. This expands future coverage, not accepted Phase D scope. Use parameterized boundary cases and risk-based pairwise/combinatorial coverage; do not enumerate every cross-product. Record expected outcome, environment, exact case IDs and required proof in the future matrix before implementation.

| Scenario class | Expected contract / method | Level and conditions | Acceptance / evidence |
|---|---|---|---|
| Custom LAN IP/subnet/mask, gateway, DHCP/DNS, interface names and ports | Valid supported values persist/generate correctly; invalid/overlapping/incomplete input rejected before unsafe apply | L1/L2 boundaries; L3/L4 isolated Compose/kernel where supported | API/config/DB intent and native readback, isolated DHCP/DNS packet observations |
| Custom domains, `.test`/`.invalid`, local records, DNS capture/nft sets | Correct answers and routing; no forbidden DNS leak/loop | L2 contracts, L3 kernel packet tests, L5 affected regression | Captures/counters, endpoint observations and exact set/state proof |
| Selective DIRECT/VPN, mandatory VPN, empty pool, unavailable/incompatible endpoints | Explicit/protected DIRECT remains valid; mandatory VPN rejects safely without implicit DIRECT; unknown capability/evidence is not remote DOWN | L1/L2; L3 native packet; L5 shared contracts; L7 authorized recovery only | Desired/generated/applied/native parity; forbidden-egress observations; no false success |
| IPv4/IPv6 within supported functionality | Supported modes route/isolate correctly; unsupported combinations explicitly rejected/documented | L2/L3 qualified network environment | Native routes/packet proof, supported-platform matrix; no unsupported IPv6 claim |
| RU/EN, locale change, missing translations | Correct locale state and documented fallback; no raw secrets or false operation success | L1/L2 locale registry; L3 real browser; L4 smoke | Browser UI→API→state and error assertions, actual locale/fallback evidence |
| Restart/update/recovery persistence; malformed/incomplete configuration | User intent preserved; failed apply retains last-good or truthful failed/unconfirmed state | L2/L3 isolated data, L5 fences/migrations; L7 authorized crash gate | Migration/recovery receipts, revision/incarnation/CAS, rollback/idempotency proof |
| Reboot persistence | Supported host boot restores verified intent/runtime without unsafe access loss | L7 separately qualified Debian host; never production fault injection | Console/recovery plan, boot/systemd/routes/native proof; NOT covered by Compose |
| Secrets and component isolation | Test-only canary secrets absent from API/UI/logs/traceback/exports/artifacts; components lack unauthorized access | L0 static, L1/L2 negative contracts, L3 isolated API/browser; L7 only if qualified | Bounded redacted canary scans and access-denial evidence; never production credentials |

Entry: supported config inventory, deterministic owned fixtures, isolation admission and reviewed expected outcomes. PASS requires all mandatory selected cases to execute with truthful failures/skips, configuration persistence and no secret/routing violations; archive source/version/plan, JUnit, native/packet/browser receipts and cleanup. Missing host environment remains an explicit release gap, not fabricated PASS.

## Database Architecture & Integrity Audit and evidence-based fixes

P1, PLANNED after Stage5. Inventory tables/relations, canonical versus derived/cache data, constraints/indexes/scans, orphan/stale rows, transactions/WAL/fsync/CAS, growth/write contention and supported migrations/rollback. Entry: accepted persistence/ownership contracts and representative isolated data. Exit: measured findings, integrity/migration/compatibility evidence and prioritized proven fixes. Keep Core/runtime/network/selector/recovery/Health/provider ownership out of database triggers. Do not implement future traffic analytics schema in advance.

## Stage 6 / 6A — internal restructuring and measured execution

**Deferred incident observations (2026-11-18), within existing stages; investigation required, no fixes claimed:**

- **Stage 6 — User-Facing Logs & Diagnostics:** verify logging timestamps against the server's configured timezone rather than a fixed timezone; investigate excessive recurring “Изменения настроек” events and avoid duplicate events when settings have not actually changed. Preserve event identity, attribution and diagnostic evidence. Preserve UTC storage. Distinguish stale evidence from a confirmed failure or offline client; keep the title concise and put the reason in the details. Do not recast all audit entries as warnings.
- **Stage 6.3 — Frontend/UI:** review and correct the Settings section layout/design after verifying concrete usability defects; preserve supported settings and API behavior.
- **Stage 6A — Measured Performance:** investigate slow Admin UI element loading with matched latency/request baselines before optimization; perceived slowness is an observation, not yet an attributed defect.
- **Stage 6.4 — Core/Services/Internal Boundaries, future lifecycle improvement:** review broader Xray/Mihomo lifecycle stability and supported hot-update/reload opportunities against immutable config identity, generation/recovery fences and connection continuity. A no-op must not restart unchanged healthy runtime; any wider redesign requires separate scope and qualification, not blanket replacement of necessary restart/recreate operations.
- **Stage 6.4 — Core/Services/Internal Boundaries:** investigate why Provider VPN shows one server instead of the previously observed multiple entries; verify actual provider responses, inventory/filtering and UI projection before assigning cause. Locate the actual Provider VPN API implementation, its callers and component ownership, and document the verified boundary in existing authoritative project documentation. Do not assume a provider-side defect or introduce another API implementation. Test A → B → rediscovery of A and C: a re-advertised historical alternative must be visible in expanded Admin without changing Health, runtime eligibility or selection.
- **Stage 6.4 — Provider configuration ownership:** verify that resubmitting unchanged settings without a replacement credential preserves the binding revision, applied state and existing evidence. Check the expected revision first; distinguish real credential, policy and configuration changes from a no-op. Retain required audit attribution without reporting a false change. This path is not a confirmed cause of the recurring events.

The [single legacy candidate register](audits/operational_roadmap_legacy_2026-10-16/LEGACY_REGISTER.md) owns SAFE TO REMOVE / NEEDS MIGRATION / KEEP / UNKNOWN decisions. Classification alone never authorizes deletion. Operational may propose narrow measured early packages; schema/config contracts remain Stage5/Database Audit, module authority remains Stage8→7, physical cleanup Stage6. Optional adapters are not obsolete because absent from one installation. Each removal needs reachability/history/upgrade/recovery review and applicable regression/native evidence.


**Stage6 entry:** Stage5 contracts accepted; trace current call paths, ownership, duplicated work, circular dependencies, compatibility shims, dynamic imports, tests and docs before each bounded restructure. Audit package/directory placement, naming, mixed responsibilities, tests and documentation structure. Current large audit targets include `services/xray_subscription_service.py`, `services/selector.py` and UI JavaScript; line count alone never justifies abstraction or file fragmentation. **Stage6 exit:** internal modules have explicit responsibilities, behavior and public APIs remain compatible, callers and extension paths are covered, migration/security/native contracts stay intact, and affected tests/docs pass. No physical extraction occurs here.

**Stage6A entry:** matched baseline and current server-wide project/service ownership inventory. Measure CPU/RAM, I/O and relevant workload costs before optimization. Audit Compose across multiple functional projects, dependencies, networks, volumes, secrets, startup, health, update and recovery. Host-critical Core, routing, access and rescue functions remain independently operable. **Stage6A exit:** measured changes have comparable evidence and bounded overhead; Compose audit has ownership, dependency and per-service recovery maps. Defer mass migration until after Stages8/7 and host qualification; it does not block FWRouter Stage7.

### Server-Wide Docker Compose Migration & Service Orchestration — PLANNED

P1 planning/audit within Stage6A; this is a multi-project, server-wide audit. Any mass migration is deferred until Stage8/7 interfaces and host qualification; it does not block FWRouter Stage7. Scope is server-wide, not only FWRouter: establish ownership/dependencies for eligible services, independent Compose projects versus shared orchestration, networks/volumes/secrets, startup/readiness/restart/update ordering, observability and per-service rollback. Do not assume one giant Compose stack or migrate host-critical networking/Rescue without its own approved design.

If a separately designed optional Docker-management adapter is retained, specify least-privilege authorization, explicitly owned resources, independent recovery and no circular dependency on Xray/Mihomo. Do not expose an unauthenticated Docker API or infer that a read-only socket mount provides read-only Docker authority. Core administration and routing must remain usable without Docker API access. Preserve unrelated services and multiple external integrations.

Entry: read-only service/config/storage inventory, ownership/security review, stable application/adapter contracts, protected administrative access and proven restore points. Execution requires separately approved per-service migration windows; no blanket compose down/prune/reboot. Exit: reproducible manifests with immutable inputs, independent API/discovery/lifecycle tests (including absent runtime modules), same data/config/identity semantics, no cross-project mutation, retained DNS/Rescue/access and measured resource overhead/downtime; negative/recovery cases run only in qualified isolation. Final supported-host qualification belongs to Stage9, live approval to Stage10.

### Server-Wide Cleanup & Storage Audit — PLANNED

Scope: the entire Debian12 server named `minis` in this request (earlier evidence calls it `minisk`; verify identity before any future operation), not only FWRouter. Priority: pre-release maintenance after component stabilization, final action near release; read-only inventory may accompany Stage6. Inspect disk allocation, backups/snapshots, duplicate configs, Docker images/containers/volumes/build cache, systemd journal, app/debug logs, temp files/dumps, dev/test artifacts, staging/deployment copies, generated files and diagnostic retention.

Classify each object **keep / archive / delete after confirmation** with owner, purpose, dependencies, restore method and retention requirement. Protect production DB/active volumes/current backups, Rescue, certificates/keys/credentials, Home Assistant/Vaultwarden, historical audit reports/raw investigation evidence and current CI/release artifacts. No blanket `docker system prune -a --volumes` or deletion without separate reviewed authorization.

Entry: stable release candidate and storage/backup ownership map. Acceptance: approved deletion candidates, independent rollback/restore, measured space before/after, service/data integrity proof and justified log/backup retention. Evidence: inventory/classification, approvals, backup/restore receipt and bounded before/after measurements. No cleanup is authorized by this plan.

## Stage 8 → Stage 8A → Stage 7 → Post-Extraction Audit

**Stage8 entry:** Stage5 persistence contracts and DB audit accepted; Stage6 ownership/call-path audit provides current boundaries. Define small versioned contracts while internals stay specialized and independent. Cover registration, capabilities, configuration, lifecycle, health/readiness, module instances, managed and external runtimes/connections, observations, native apply/proof, recovery, jobs and events; specify lifecycle, ownership, security, API/UI projection and compatibility boundaries. No universal subscription representation or parser is required: provider formats, protocols, provider models, runtime configuration and lifecycle remain distinct. A direct transformation must not silently discard unsupported fields. Preserve stable instance/connection identity and exclusive ownership for shared Core targets. **Exit:** contract versioning and capability/error semantics reviewed, with absent/disabled/incompatible and multi-instance isolation contracts and executable acceptance plan.

### Stage 8A — Adapter Registry and SDK — mandatory before Stage 7

Define a discoverable Adapter Registry layout and SDK; specify manifests, capability declarations, compatibility, errors, security, examples and contract tests. Capabilities must distinguish required from optional operations; no adapter must implement every possible operation. Third-party code must not execute inside privileged Core or receive arbitrary SQLite access. Include an API audit for authentication, roles, rate limits and UI projections. Mark planned CLI examples as planned, not implemented. Design adapter authority and data access explicitly, with specialized provider formats/protocols/runtime configuration kept distinct. Before extraction, perform a final placement audit confirming registry, SDK, manifests, examples and contract tests are discoverable and in their approved locations. **Entry:** Stage8 boundaries and actual adapter consumers reviewed. **Exit:** an independent test implementation plugs in through the accepted contracts without changing Core routing business logic or imitating Xray/Mihomo internals; developer documentation and negative security/isolation/compatibility tests pass. Stage8A is mandatory before Stage7.

### Specialized adapters and discoverable extension points — Stage 8A

The registry discovers/registers adapters, declares capabilities, selects compatible
implementations and transports boundary results/typed diagnostics. Runtime-specific
logic stays in its implementation. Parsing, validation, import, export, generation
and transformation are separate optional capabilities; adapters implement only
supported operations. Subscription encodings/formats (for example VLESS URI,
Clash YAML or sing-box JSON), transport/proxy protocols, provider APIs, runtime
configuration generators and runtime lifecycle are different responsibilities.
No mandatory global canonical subscription/configuration model is approved.
Local intermediate representations and direct transformations are permitted when
useful and lossless; unknown/incompatible/unsupported parameters must be rejected
or explicitly reported, never silently dropped. Each format gets independent
fixtures, validation and contract tests. A new format should normally add an
adapter and tests rather than change Core business logic.

Audit current `backend/fwrouter_api/adapters`, `services`, `subscription`, runtime
packages, imports and installer before choosing directory names. A possible
`adapters/{runtimes/{xray,mihomo,custom},subscriptions,protocols,collectors,external}`
and `sdk/{contracts,examples,tests}` layout illustrates discoverability only.
Distinguish public API contracts, adapter implementations, runtime internals,
server/user configuration, module packaging and tests; do not create this tree
or build a framework before real consumers justify it.

### Independent management clients — Stage 5 / Stage 8 / Stage 7 ownership

Stage5 owns headless configuration and safe local administration. Stage8 owns
public `/api/v2` completeness/versioning/authentication/authorization/client roles,
error/jobs/events, client compatibility, rate limiting and the separation of
UI-specific projections from Core contracts. API exposure outside the approved
local boundary requires a separate security design. UI, CLI and external API
clients use the same authorization, jobs, confirmations, revision/CAS, fresh proof
and auditing; no client gets direct SQLite/native access.

Develop the existing `fwrouter` CLI as an API-first normal management client.
`fwrouter status`, `modules list`, `routing show`, `clients list`, `jobs list`,
events and diagnostics are **planned examples**, not claims of implemented
commands. Keep existing API-independent offline migration/recovery maintenance
as a separate strictly controlled local mechanism. A dangerous action cannot
bypass safety by switching clients or entering offline mode.

Stage7 owns physical UI extraction after Stage8/8A: separate installation,
updates, lifecycle and full disablement, communicating through the public API.
The approved target is a UI Docker container in a suitable functional Compose
project; no frontend framework rewrite or membership in the runtime Compose is
required. UI loss/update must not affect routing. UI is a control client, not a
runtime adapter; telemetry and external integrations need their own appropriate
contracts rather than one forced interface.

### Stage 7 — Physical Extraction

**Entry:** Stage8 and 8A accepted, migration/rollback plans reviewed, and separately authorized implementation scope. Physically extract Xray, Mihomo and UI through accepted contracts while preserving public behavior and migration compatibility. UI control is a separate Docker client component with no routing authority and is not a runtime adapter. **Exit:** optional components can be absent or unavailable without disabling native Core intent/routing/apply/recovery; API behavior and supported migrations are compatible; native proof, fail-closed and rollback criteria pass. Run an independent Post-Extraction Audit of authority, persistence, CAS/native proof, recovery, security, instance isolation and failure behavior. Verify loss of Docker API/UI does not prevent headless API/CLI administration or Core recovery.

### Reference Architecture Audit — PLANNED study strictly after post-extraction acceptance

P2, existing post-extraction follow-up, not a new stage. Compare **3x-ui and analogous systems** only after Stage7 and Post-Extraction Audit are completed. Study traffic accounting/statistics, subscriptions, credential continuity/security/rotation, performance/resource cost, APIs and monitoring. Earlier external-UI research is background, not completion of this new qualified comparison.

Entry: accepted extracted architecture, supported feature inventory and comparison questions. Exit: versioned references, evidence-backed tradeoffs, applicability/licensing/security notes and adopt/reject/defer recommendations mapped to existing Core/Modules contracts and measured costs. No integration of3x-ui, hard dependency on any reference service, code transplant or implementation authorization is implied. Accepted Core ownership and independent adapters remain authoritative.

### External Integration Framework & SDK — delivered through mandatory Stage 8A

The required adapter SDK and registry contracts belong to Stage8A before extraction. Later integration-specific work may add versioned APIs/events/config/lifecycle/authorization without duplicating Core authority. Keep this separate from late telemetry and future-version UI/analytics/schema work.

## Hardening — Network/DNS Reliability & Security

Entry: configuration/persistence and relevant Core/Modules interfaces stabilized, before final production release. Existing Stage9 validates failure behavior. Neither DNS optimization nor expanded security matrix is an additional current PhaseE blocker without a demonstrated dependency.

### DNS Performance & Reliability — PLANNED

Priority: measured network reliability before release. Recorded infrastructure includes dnsmasq DHCP/DNS/local records/domain rules, FWRouter-generated dnsmasq config, installed BIND9, Mihomo/Xray and nftables routing. These are planning inputs, not a new live inspection; reverify actual configuration/ownership on entry.

Audit full DNS request chain and generated-config ownership; cache behavior, cold/warm p50/p95 latency, hits/misses/upstream traffic, CPU/RAM/disk I/O/background requests, upstream/VPN failures, DNS capture/nft sets and DIRECT/VPN/fail-closed priorities. Compare dnsmasq-only, dnsmasq+BIND9 and justified alternatives; assess cache size, TTL, prefetch, serve-stale/fallback and loop/leak risks. Existing BIND9 is not mandatory: retain/change role/remove only based on measured evidence and reviewed dependencies. Complexity is not performance, and reduced DNS latency alone does not prove faster websites.

Acceptance: DHCP/DNS correctness, preserved routing/fail-closed, no new leaks/loops, comparable before/after performance/resources, demonstrated benefit or confirmed risk removal, justified complexity and ready rollback. Evidence: topology/ownership, bounded query/packet/counter measurements, failure scope and restore plan. No changes now.

### Rescue isolation — classification correction accepted; residual safety audit PLANNED

P1 safety follow-up. The previous unconfirmed-LAN-classification wording is superseded: PR6/PR10 source and rollout evidence confirmed the classification fix and later live LAN/DNS/DHCP generation exclusion. External Rescue is PASS by user-confirmed manual verification; do not invent a fresh handshake. Legacy two Rescue DNS NAT rules remain unchanged, with zero counters in the recorded scope; neither exposure/leak nor complete isolation is established by zero counters alone.

Entry: read-only ownership/classification/DHCP/DNS/firewall audit and safe dependency/independent access review. Exit: actual boundary evidence, scoped isolated tests and a separately authorized reversible action for any proven residual defect. No cleanup or change to strongSwan/IKEv2/SSH/Tailscale/Rescue is authorized by this roadmap. Preserve earlier security findings and handoffs.

## Metrics Ingestion Optimization and Final UI/UX — PLANNED, late

**Entry:** persistence/DB, module contracts and physical extraction accepted. FWRouter Telemetry is planned as a separate Go module in Docker; Core is not migrating to Go. Collect Xray-client and LAN-client traffic, Mihomo data, logs, system/container events and other sources through specialized collectors; identify clients and handle counter reset/restart continuity. Logs, metrics and events remain distinct. Send observations to Core or explicitly authorized external destinations. Go/Docker collectors and traffic accounting follow DB/Core stabilization and physical extraction. Keep telemetry outside Core routing authority. Define event-versus-log semantics, counter reset/continuity and delivery guarantees. Design bounded collection, buffering, deduplication, backpressure, retention and redaction with least privilege, and measure ingestion correctness, CPU/RAM/SSD writes and failure behavior before optimization. Do not prepare a future analytics schema, traffic DB or top-domain graphs now. **Exit:** measured collection/delivery correctness, bounded allocations/queues/resources, explicit delivery semantics, client identity continuity, deduplication and failure/restart tests, least privilege and secret redaction. Telemetry cannot mutate routing intent, switch VPN, write Core SQLite or present observations as confirmed actions. Final UI/UX follows stable contracts; the control client remains a separate Docker component without authority.

**FWRouter Telemetry (Go) — future Docker attribution requirement (2026-10-23):** Design a separate Go traffic collection/attribution component including Docker. Count external exchange only; distinguish Direct/VPN and TX/RX; exclude local Docker/LAN traffic and double counting; handle container restarts, IP changes and counter resets. Integrate with Core through a versioned contract that grants no routing authority to telemetry. This is a future requirement, not implementation; the Docker policy precedence fix does not change collectors, traffic history/schema, monthly deltas or statistics UI.


## Production Documentation & Open-Source Presentation — PLANNED

Entry: mature UI/API/architecture and supported install/release contracts; before release. Keep `README.md` English and `README.ru.md` Russian with easy switching, concise purpose/features/architecture, verified screenshots and useful badges/diagrams/demos only. Put full navigable user/engineering documentation in `docs/`; keep internal handoffs/agent instructions/architecture working notes separate.

Deliver Installation/Quick Start, Initial Configuration, User Guide, Network/VPN and DNS guides, API Reference, Developer/Contribution guides, Security Policy, Troubleshooting, Backup/Update/Recovery/Rollback, supported platforms/limitations and full Test/CI technical documentation. Add implemented External Integration Framework/SDK docs when available; no unsupported feature claims.

Acceptance: both READMEs usable, coherent navigation, actual UI images, installation/update/recovery instructions verified in supported isolated environments, links/examples working and content matching application behavior. Evidence: reviewed docs/source versions, screenshots and instruction-validation receipts; no production operation merely to validate docs.

Public documentation must not become an exported directory of internal Codex sessions, private server notes, backups or raw investigation evidence. Audit public/internal placement and links deliberately; retain required history privately or as sanitized engineering records. This is a planned documentation restructuring, not deletion or a cosmetic overhaul in this reconciliation.

## Stage 9 — Recovery/Staging and Debian Host Acceptance

Preserve separately authorized L7 failure/recovery/crash gates and Configuration Matrix validation. Distinguish **Application Acceptance**, **Kernel Dataplane Acceptance** in isolated Linux namespaces and **Debian Host Acceptance**. Docker Compose does not prove host systemd, boot/reboot, physical interfaces, production-kernel compatibility or system-failure recovery.

Host gate: dedicated safe environment with independent console/access/rollback; inspect systemd lifecycle, boot/reboot restore, real interfaces, host routes/nftables/kernel compatibility and recovery. Destructive injection requires disposable qualified host/VM and authorization. If unavailable, record exact NOT RUN scenarios, impact and release disposition; never substitute mock/Compose PASS. Required evidence: environment qualification, boot logs, native route/state/packet proof and cleanup/recovery receipts.

Stage9 also verifies that native Core intent/routing/apply/recovery and headless API/CLI administration remain available when Docker management or UI control is absent; include these as explicit outage cases. Review host activation/API-dependent timers, readiness-guard preservation, interruption/partial-apply rollback, code/data/native compatibility and the SQLite projection-commit/postimage-fsync crash window. Entry requires a genuinely qualified environment and independent console/restore access; a host label or Docker container is not PID1/systemd qualification. Never restore the unsafe generator with implicit DIRECT fallback. Evidence-limited release decisions must be explicit; no host/deployment qualification is fabricated by documentation.

## Stage 10 — Release / Production Live Acceptance

Entry: reviewed RC, applicable CI and separately authorized L6/L7/manual/host release gates; no automatic deploy. Prepare a safe production baseline, independent tested rollback and confirmed Rescue VPN/SSH/admin access. User approves exact deployment separately. Use the existing documented installer; deployment and needed managed restarts are explicit operations, not a consequence of PR approval/merge.

After deployment require Core desired/applied/native parity; Xray/Mihomo and bindings; DIRECT/VPN/DNS/DHCP; API/UI/local services; routes/resources/errors and bounded stability/no-oscillation observation. Capture exact deployed source/schema/config hashes, health/readiness/native/packet evidence, provider counters and access checks; rollback if critical invariants fail. Protect newer intent/data; no blind old-DB restore or provider mutation. No production destructive failure injection.

**CI Acceptance ≠ Production Live Acceptance.** Release acceptance uses safe isolated fault tests; live acceptance verifies the installed server after separately approved deployment. PASS requires healthy verified convergence, unchanged protected access and explicit treatment of residual host/manual gates. CI PASS, PR approval and merge never grant deployment authority; CD remains DEFERRED.

Before release, complete approved server-wide cleanup only against owner-classified safe candidates with protected backups/evidence and per-service restore; do not turn its Stage6 inventory into deletion authority. Keep three distinct receipts: **Synthetic Functional Acceptance**, **Production State Acceptance**, and **Controlled External E2E Acceptance**. Real credential/state inspection is authorized read-only evidence, not a synthetic fixture. External positive traffic requires an explicitly selected authorized available upstream; an intentionally unavailable test asset is a negative case only after purpose is proven. Do not waive a required positive E2E or call unavailable upstreams product bugs by default. The interrupted fixed-mode checkpoint without a qualified preimage remains BLOCKED; this does not reopen the separately qualified PR24 last-good recovery. Stage9 host and Stage10 production/release gates remain distinct and open.

## Preserved evidence gaps and deferred work

- P1/Stage8→7: confirm every External Connections registry/Rules typed-audit and multiple-active-instance application path. Existing lifecycle/adapter unit contracts and named native profiles are not full optional-module qualification.
- P1/Stage9: direct manual removal of the active VPN-auto member followed by fixed-target transition; SSH15-second timer clean-address readiness and Gateway/API lifecycle coupling; projection-commit/postimage-fsync crash consistency. Re-audit current implementation before proposing changes.
- P2/Stage6A or Final UI: reproduce Settings inventory/locale race before calling it a defect; measure LAN activity TTL without extending it to Xray/external/service clients.
- P2/Stage8: evidence-based Tailscale peer admission/inventory/per-subject policy; offline peers alone are not defects.
- P1/Stage5/security: token/client-token semantics and backup confidentiality/access/retention/restore. Current disclosure disposition is P0 above, not postponed by future planning.
- Historical October2 exception, Xray86→85 count change, unattributed provider counters and prior WAN reset causes remain UNKNOWN unless exact causal evidence is obtained. They are not new active product bugs or approved baseline exceptions. Original reports remain intact.
- The former changed-profile recovery/78-restoration tasks are complete in the recorded PR10 rollout scope. Separate positive client E2E and partial source availability remain open; neither is erased nor substituted by old refresh receipts.
- Future-version-only branch: removal of User mode/Admin-only controls, top-domain/traffic analytics/history graphs, expanded Xray accounting and new traffic schemas remain DEFERRED until the current version is released. No architectural prework now.

Each open item requires current-code reproduction/contract evidence, an owner and an approved bounded scope at entry; no inferred historical task starts automatically. [Decision register](PROJECT_MAP/DECISIONS/ROADMAP_DECISION_REGISTER_2026-10-15.md) retains priority/dependency/exit detail; [October 15 reconciliation report](audits/roadmap_decision_reconciliation_2026-10-15/REPORT.md) records earlier decisions; [October 20 report](audits/roadmap_reconciliation_2026-10-20/REPORT.md) records this update.

## Reconciliation changelog

2026-10-16: synchronized canonical/Git active plan; archived exact divergent inputs; accepted bounded deployedPackage1, distinguished currentPackage2/3 from6004400; linked single Stage6-owned legacy register and explicit remaining closure gates. Runtime/config/security unchanged.

2026-10-20: superseded PR22 operational-closure/Stage5-blocked active checkpoint with PR24–27 merged source and exact main-CI evidence; recorded Stage5 READY/NOT STARTED and approved native Core / Stage8A-before-Stage7 sequence. Preserved original mirror and canonical snapshots, handoffs, configuration/security matrix, security findings and residual acceptance gates. Documentation only; no production state or runtime behavior changed.

2026-10-21: recorded PR29 merge at main0bf8a031940c32615883a1b29a322477ac76b353 and successful mainCI39491652809, with exact source7c181cc and startup42.7113s qualification. Clarified the approved60s/strictly-over45s-warning policy, D-12's partially explained/underlying-cause-unknown status, bounded resource-only diagnostics retained, temporary paired diagnostics removed, and causal-work resume triggers. PR24–27 outcomes, architecture/reconciliation, and all production/release gates remain preserved; no performance improvement or runtime change is inferred.

Canonical source: `/решения/roadmap/fwrouter/ROADMAP.md`. Relative documentation links in this synchronized text resolve from the Git mirror `/srv/fwrouter/knowledge/ROADMAP.md`; canonical placement does not imply copies of private evidence beside it.


## Authorized PR30 deployment checkpoint — 2026-10-21 (live acceptance PARTIAL)

- Source/Review/Tests: branch `fix/production-recovery-large-mihomo`, PR30 remains OPEN/unmerged. Installed HEAD `f2a3b88d731440556a51ba368243d7e982b36be0`; mandatory CI39591615114 SUCCESS at that exact HEAD. Aggregate eligible; no blocked reasons/missing levels/not-run qualified children. Hosted/native/packet receipts and all safety qualification gates passed. Independent bounded source QA passed for active-Xray source deletion protection and fenced explicit provider recovery. No merge/CD occurred.
- Deploy: clean immutable Git export; controlled stop and CAS source transfer; verified online/quiescent backups; complete `installer/install.sh --deploy --all` exit0. Installed backend448 files plus UI/runtimes/host/docs verified. Preserved the provenance-checked local traffic collector readiness guard and all27 protected host files. Normal API startup is active without the temporary maintenance override; Gateway, docker subject events and four persistent timers restored. Controlled rollout operation `98747a26-1bf8-4e51-b3dd-b076e100ad6c` is complete, no pending units.
- Legacy admission: original571-entry inventory digest `923c763b9e825b53f583fb2677b7d42a652d6187aeb43d76ebe0d6733f8c0425` obtained real native proof and verified revision1. Original proof-only Xray checkpoint was owner-completed/removed. Subsequent inventory is candidate revision4, status pending, digest `a1515fe4df1c862ef26c79054d0c65b05b8bcbf8796d833b1676bd0e665b5812`; it has NOT been promoted or waived. No active generation checkpoint file; source-change checkpoint gate is clear.
- Live PASS scope: API/UI, public subscriptions on both domains (HTTP200, existing identities), Core native routing/enforcement proof, selected fixed profile HTTPS through public VLESS ingress, and UDP DNS exchange. These are server-originated tests, not external device E2E or arbitrary UDP/leak acceptance. SQLite schema26/integrity/FK checks passed; all86 loaded identities retained exactly, including original78; all84 credentials, seven accounts, seven clients, eleven node identities and backend .env retained exactly. Static nftables, rules/routes and protected host configuration preserved; SSH banners via LAN/Tailscale passed; StrongSwan/Tailscale/DNS active.
- Live FAIL/open: vpn_auto TCP and UDP DNS fail on retained local Hysteria2 binding. The user intentionally changed the same provider resource externally to extended VLESS/REALITY/gRPC and explicitly required preserving it; user reports that profile works in Android Happ with client Xray26.9.9. Remote server version is UNKNOWN. Current provider xray_config is a server-side envelope, not a client outbound, and URI parameters spx/seed/no-SNI lack a qualified lossless representation in the current adapter. Do not silently discard fields, infer a server version, disable verification, revert the provider profile, PATCH it or route outside the exclusive source without authorization.
- Safe alternative prepared, NOT applied: an existing Austria node owned by cdn.mainboss.net passed isolated HTTPS200 by IP, HTTPS204 with an explicit current-router-DNS hosts mapping, and non-DNS UDP STUN. The first isolated domain probe without that mapping timed out; production DNS was never changed. StealthSurf remains the exclusive source. User approval for a temporary exclusive-source change is pending; this is a policy decision, not another deploy/restart approval.
- sub.proxen.app remains present/enabled and was never deleted. Former generation-checkpoint blocker is clear. Twelve exclusively-owned active servers are still referenced by30 active Xray client overrides; neither current global fixed nor current auto target depends on the source. Deletion now correctly requires clearing/reassigning these overrides (`SUBSCRIPTION_DELETE_ACTIVE_XRAY_OVERRIDES`), with localized UI guidance and concurrency protection. No DELETE request was used for verification.
- Remaining acceptance: approved upstream/policy convergence and pending inventory publication; external FWRouter client E2E; authenticated external Rescue VPN/SSH handshake; full DNS-leak/arbitrary UDP acceptance. Service activity or user-reported standalone-provider connectivity does not close these gates.

Private evidence/backups: `/root/fwrouter-recovery/deploy-689b912-20261021/` and `/root/fwrouter-recovery/deploy-f2a3b88-20261021/`; not Git/public artifacts. This checkpoint is a local canonical/Git-mirror documentation update, uncommitted and not published/deployed. The installed/CI-qualified HEAD remains f2a3b88.


## Authorized PR30 recovery continuation — 2026-10-21 (runtime restored; source refresh PARTIAL)

This checkpoint supersedes the earlier pending-policy and pending-generation status above; historical evidence is preserved. The user approved temporary exclusive source cdn.mainboss.net and existing Austria, preserving the user-modified external StealthSurf VLESS profile and sub.proxen.app. Installed/source HEAD remains f2a3b88d731440556a51ba368243d7e982b36be0, qualified by mandatory CI39591615114; PR30 remains OPEN/unmerged. No further source edits or deploy occurred for these runtime intent changes.

- Canonical exclusive-source job saved approved intent but initially stopped on pending inventory. Targeted Mainboss refresh 37d2050c-2f46-497d-80bc-86d42a6560ba then succeeded with native runtime_verified/promoted/applied. Existing Austria was enabled at priority5 and selected through the canonical selector; exact native readback and HTTPS post-check passed. No provider PATCH, protocol conversion, credential rotation or source deletion occurred.
- Final inventory571 generation is verified revision8, digest faca2bbb762ed7b91cd27dcdfb9de5da7110ddebf3e6690fbc346470a8ac405e. Controlled rollout 98747a26-1bf8-4e51-b3dd-b076e100ad6c remains complete with no pending units; no active Xray generation checkpoint remains. Recovery used owner/native publication, never manual marker edits.
- Final current Core proof: latest applied generation is owned at current Core intent revision; runtime context stable; current live/artifact routing drift absent; global_selective_enforced, traffic_enforcement_guaranteed=true, active_mode_matches_intent=true. Austria is selector-owned and native target/config consistent. The strict legacy-admission collector reports historical active_auto_server_id mismatch after legitimate selector change; independent source-contract QA confirmed it is not a generic current Core health collector. Same-mode canonical set_global_mode returned a correct no-op; no manifest editing/forced Core reapply occurred. Preserve both receipts and this limitation.
- Live server-originated public VLESS self-client passes HTTPS204, egress HTTPS200, UDP DNS and non-DNS UDP STUN; observed TCP/UDP egress agrees and differs from host. Four consecutive HTTPS204 checks passed after one earlier intermittent timeout; a final post-refresh HTTPS204/DNS check also passed. Both public subscription domains return HTTP200/TLS verified with12 existing generated nodes. Browser User/Admin and API read-only checks pass. This does not establish external device FWRouter E2E, authenticated external Rescue/SSH acceptance or exhaustive DNS leak absence. User reports their separate provider VLESS works in Android Happ with client Xray26.9.9; remote server version remains unknown.
- SQLite26 integrity/FK pass. All86 predeployment loaded identities, including original78, retained unchanged; native/config now94 with8 legitimate active durable additions from publication. All84 previous credentials and all account/client/identity rows preserved; credentials now92, node identities12 (previous11 retained). Backend env and27 protected files preserved; static nft/rules/routes unchanged, LAN/Tailscale SSH banners pass. Verified final SQLite backup saved privately in addition to verified deploy archives.
- Normal API startup active without maintenance override, NRestarts0; Mihomo/Xray/Gateway/docker subject events and four timers active. Normal subscription refresh was explicitly exercised: first contention failure was recovered through checkpoint owner; sequential retry f4f5ccf0-593d-4de0-8dae-fe448060bf75 verified runtime but honestly returned SUBSCRIPTION_REFRESH_PARTIAL. Mainboss success; sub.proxen.app transport_error and StealthSurf PROVIDER_PROTOCOL_MISMATCH retained last-good. The subscription-refresh oneshot remains failed for this reported partial outcome, timer remains active; do not claim all workers/source refreshes PASS or hide it with reset-failed. Current adapter cannot safely/losslessly import the user-changed extended VLESS server envelope/seed/spx contract; no speculative conversion or rollback was performed.
- sub.proxen.app remains enabled,12 active source servers,30 active Xray client overrides, no current global fixed/auto dependency. The original generation recovery blocker is clear; correct deletion is still blocked by the newly qualified localized SUBSCRIPTION_DELETE_ACTIVE_XRAY_OVERRIDES until the user clears/reassigns those overrides. No DELETE was attempted.

Private evidence: /root/fwrouter-recovery/deploy-f2a3b88-20261021/ (final-checkpoints.json, final-current-core-enforcement.private.json, final-core-selector-ownership.private.json, network-final-acceptance.json, network-acceptance.json, mainboss-credential-preservation.json, final-source-delete-readiness.json, normal-refresh-retry-job.private.json). This roadmap continuation is local/uncommitted, not published or included in the deployed documentation manifest. Remaining acceptance is PARTIAL for source-refresh failures and external client/leak checks, while the authorized temporary production routing recovery is operational.

Additional live acceptance limit: current native readiness reports selective_degraded=true, selective_vpn_ready=false, vpn_egress_ready=false and vpn_udp_fail_closed_policy_unconfirmed. The read-only installed dataplane-check command returns ok=true, but that does not supply the missing full selective VPN UDP/fail-closed proof. Passing public VLESS self-client DNS/STUN is narrower. No firewall/routing policy was changed or proof weakened to clear this gate. Full selective VPN/fail-closed acceptance remains NOT VERIFIED.


## Protocol compatibility stabilization — opened 2026-10-21

Continue PR30 in fix/production-recovery-large-mihomo without merging. Preserve operational temporary Mainboss/Austria, verified generation, credentials, identities and the30 Proxen Xray overrides. Investigate actual StealthSurf provider material and pinned Mihomo semantics before importing; no provider PATCH/protocol/member change, Linux provider client, second VPN engine or implicit downgrade. Native configuration validation is distinct from a real handshake. Proxen authoritative DNS currently returns NXDOMAIN; the user confirms the subscription expired and no replacement URL exists. Do not present that external endpoint failure as a Mihomo protocol defect or delete the source automatically. Improve confirmed adapter diagnostics and test safe isolated real configurations. The future concurrent-runtime requirement is recorded in PROVIDER_MANAGED_SUBSCRIPTIONS_AND_ADAPTERS.md under Stage8/8A/7; Runtime Registry implementation remains out of scope. Source/tests/review/CI/deploy/live gates are pending for this new package.


## Qualification registration checkpoint — 2026-10-21

HEAD9381a1ce2fcc81fb0a77c37124eb173cfd1dd1a7 passed mandatory CI39602690637, all declared aggregate/native/hosted/packet receipts and cleanup. Clean-export backend/docs installation completed with exit0; controlled rollout source manifest is80058baa732f7715caf85fe2860b83c105f42def16c62824a40f9f7e29142c8a and normal startup/dependents are restored. Local VLESS intent adoption is explicitly authorized but has not yet occurred.

Detailed receipt inspection found the new native-generation regression absent from the explicit qualified-child scenario registry. It is NOT counted as run in that CI. The correction adds exactly that node and updates the existing contract from20 to21 protocol cases,41 to42 total; independent QA and three gate-contract tests pass, with no assertions/timeouts/resources weakened. A new full CI is required before adopting VLESS. Backend adapter/runtime source remains identical to9381a1c; this follow-up changes qualification metadata and documentation only. Transient parser seed/query provenance is intentionally removed by the existing provider-to-canonical normalizer except the canonical UDP capability marker; no durable seed/runtime meaning is claimed. Mainboss/Austria, verified generation and all Proxen overrides remain preserved.


## Protocol compatibility stabilization — live checkpoint 2026-10-21

Final qualified source HEAD is7f881920fc170176ea2396758c091ef561959880; mandatory CI39606876545 is SUCCESS with all aggregate/native/hosted/packet/safety receipts passed, including the explicitly registered StealthSurf native-generation regression (42 qualified-child cases, no skips). Backend/docs deployment at9381a1c completed via installer and controlled source transfer; final HEAD only changes test registration/docs, and all448 installed backend files match its80058baa732f7715caf85fe2860b83c105f42def16c62824a40f9f7e29142c8a manifest exactly. Docs were then installed from7f88192 (709 knowledge+1 docs files verified); another backend restart was unnecessary.

The user separately approved adopting their existing remote VLESS into local protocol intent. Local configuration CAS updated only protocol intent, no API credential/resource/member/auto-switch-policy change or provider PATCH. Targeted StealthSurf refresh5d7b82cf-ac24-4fae-a602-98ac66f34b1c succeeded with runtime_verified=true. Saved/observed/applied protocol are VLESS at binding/applied revision5. Existing pinned Mihomo1.19.31 handles the tested REALITY/gRPC/no-SNI profile; unknown extended variants remain fail-closed. Source metadata `seed` remains transient parser provenance, not a new canonical runtime option. Mainboss remains exclusive; refresh reconciliation briefly selected its Netherlands candidate, then the canonical selector restored the approved Austria and native post-check passed. No source-selection policy was changed.

Actual live verification passed through an existing public StealthSurf VLESS identity: HTTPS204 plus3 repeats, egress HTTPS200, UDP DNS and non-DNS STUN; observed TCP/UDP egress agrees and differs from host. After restoring Austria, its public automatic identity also passed HTTPS204/200 and UDP DNS. Both public subscription domains return HTTP200 with TLS verification. Existing Chromium read-only User/Admin checks passed65 responses, no failed requests/page errors/writes. Current Core latest apply is owned at the current intent revision, native context stable, live/artifact drift absent, global_selective_enforced; selective_vpn_ready/selective_vpn_policy_ready/vpn_egress_ready=true, selective_degraded=false, missing_runtime_requirements=[]. This readiness is not exhaustive DNS-leak or external-device E2E proof.

SQLite26 integrity/FK passed. All92 previous credentials, provider API credential,7 accounts/7 clients,12 node identities and112 override rows remain byte-for-byte equivalent in their durable rows. Canonical publication added one unrevoked epoch1 StealthSurf credential and matching subject/override; no existing row was revoked/rotated/changed. Native/config now95 identities: all94 previous retained plus that one durable credential. All30 Proxen overrides remain unchanged; source remains enabled and was not deleted. Installed read-only fetch now correctly reports SUBSCRIPTION_DOWNLOAD_FAILED / dns_resolution_failed for its authoritative NXDOMAIN; user confirmed expiry/no replacement, so no working Proxen endpoint can be claimed. No remote protocol/server change, official Linux client or second VPN runtime was added.

Normal API startup, Xray, Mihomo, Gateway, docker subject events and four timers are active. Controlled rollout312e2248-beda-4300-95b1-4cf02106aeb0 is complete, no pending units/active Xray checkpoint; generation571 entries verified revision9, digest ea0e406f5127406cd92ddd7567676315e743e4608d57181a282009bea25133fe. All27 protected host files, backend.env, static nftables, IP rules/routes and LAN/Tailscale SSH banners passed preservation. Verified backups and a final SQLite snapshot are retained privately. Full subscription refresh still encounters the expired Proxen source; its prior failed oneshot is not hidden/reset, and the timer remains active. Future concurrent runtime-adapter requirement is documented for Stage8/8A/7; no Registry implementation occurred.

Private final receipts and report: /root/fwrouter-recovery/protocol-stabilization-20261021/ (CI_RECEIPT_7f88192.json, INSTALLED_SOURCE_EQUIVALENCE.json, stealth-production-network-acceptance.json, mainboss-production-network-acceptance.json, FINAL_PRESERVATION.json, FINAL_CORE_PROVIDER_READBACK.private.json, BROWSER_ACCEPTANCE.json). External FWRouter client E2E, exhaustive DNS-leak audit and authenticated external Rescue/SSH acceptance remain unverified. PR30 remains open/unmerged. This post-live checkpoint is local/uncommitted and is not included in the published/deployed7f88192 documentation snapshot.


## API source removal checkpoint — 2026-10-21 (merge held)

User authorized StealthSurf primary, Proxen source removal through HTTP API only and conditional squash merge. StealthSurf exclusive API job8c88be0b-e816-4b37-83d6-641ac875b046 passed native runtime verification.30 canonical DELETE subject override API jobs succeeded and initially read back VPN-auto/applied. An attempted POST virtual:xray:vpn-auto failed transactionally on the servers FK; this is an existing uncorrected API contract defect, not a successful reassignment. No SQL mutations were used. Source DELETE API accepted and removed Proxen registry intent, but first native generation stopped on MIHOMO_STAGE_INPUTS_CHANGED_AFTER_VALIDATION. Exact changed input is UNKNOWN; no fence weakened. Targeted StealthSurf refresh6c9e7fe3-322b-4af6-9f47-0b4f2e7c07ab completed applied/promoted/runtime_verified and generation11 is verified; no active recovery remains.

Final source list is Mainboss+StealthSurf; StealthSurf primary VPN-auto HTTPS/UDP DNS passed. SQLite26 integrity/FK passed, all93 credentials/provider credentials/seven accounts/seven clients/twelve node-identity rows retained unchanged. Actual source deletion lifecycle removes its30 generated published VLESS identities and their generated subject projections; native identities95->65, and all other65 exactly retained. Earlier promise of retaining operation of all30 UUIDs by clearing overrides was incorrect: generated profile ownership removes them on source removal. Credentials are retained but those links are no longer loaded. User has been asked to choose leaving obsolete generated links removed or separately preserving their operation; merge is held pending that decision. No main merge performed. Independent API DELETE coverage is partial-first-apply plus successful canonical recovery, not unconditional first-job PASS.

Private evidence: /root/fwrouter-recovery/stealth-primary-delete-proxen-20261021/ (30API job receipts, delete-source-job.private.json, successful recovery receipt, FINAL_ACCEPTANCE.private.json). Prior working-tree documentation additions remain local/uncommitted.


### CI V3 parallel L6 — branch qualification checkpoint, 2026-10-23

PR #41 is stacked on qualified PR #40; source `c2f9defbfee5fbb654646c50c1ac33d2a8cd3007` passed full mandatory CI39952092975 (16 jobs) and full L6 branch dispatch39952099257 (19 jobs), attempt1. All186safe manifest files accounted for:2658unique/2701PASS executions, zeroFAIL/SKIP/BLOCKED/NOTRUN; six independent hosted-family receipts and both native profiles, strict aggregate, safe recovery and independent downloaded-bundle replay passed. Independent review found no source blocker and rejected eleven resealed adversarial bundles; stale pending-run documentation was corrected. Final follow-up HEAD qualification/review is recorded in the PR, not inferred from this historical source checkpoint. Measured branchL6 wall462s/46.07runner-min; same-source mandatory446s/31min. Historical one-job L6 used a different source/inventory; no controlled speedup claim. Retention1/3/7days and stable required check unchanged. Owner-only merges; fresh actual-main CI and L6 remain separate release prerequisites. No production/PR35/privatewrapper/CD change.


### Manual deployment prerequisite refinement — 2026-10-23

PR35 adds an explicit separately authorized backend/readiness prerequisite contract: old installed source controls stop, new source transfers ownership through operation/manifest CAS, schema27 remains unchanged, missing native owner capability means STOP. UI-only scope is unchanged. Private disposable-host F3 and trusted OS execution closure F5 remain required; no synthetic readiness or automatic pin approval. The reproducible private testbench and bounded execution-closure correction remain separate from public CI and do not authorize installation/deployment.


### Manual deployment native-proof prerequisite correction — 2026-10-24

PR35 remains Draft and private UI-only deployment remains STOP. Backend code availability and healthy startup do not create legacy Core/generation native receipts. Controlled backend preparation was performed under separate owner authority; that result is not full native-proof or wrapper acceptance. The actual collector returned INCOMPLETE for a missing generation owner tuple. A separate exact stateless nft readback exposed a parser defect: owned named counter declarations were rejected as unsupported objects.

The PR35 prerequisite correction includes named counter declarations in canonical Core semantics, preserves stable identity/ownership and ignores only volatile packet/byte values and handles. Malformed/duplicate/foreign/ambiguous objects fail closed; no-counter historical digests remain compatible. Pure regressions and an existing real packet-profile scenario exercise the shared reader/owner-receipt path. Exact-HEAD CI/native qualification and independent review are required before adopting the correction; source changes do not update the installed backend or approve new pins.

Genuine existing-owner receipt establishment, final private hash-bound qualification, wrapper installation/invocation and timer restoration remain distinct decisions/gates. Owner accepted non-destructive live-host qualification rather than a separate disposable-host requirement; destructive staging/L7 scenarios remain NOT RUN and are not waived into PASS. No receipt is fabricated, no observer becomes an owner, and no UI wrapper, Core apply/refresh or timer catch-up is authorized by this source change.

### Native-proof named-counter prerequisite correction — 2026-10-24

A read-only native-proof qualification identified that the owned nft table contains named counter declarations which the canonicalizer rejected. This follow-up preserves their stable identities/ownership while ignoring only volatile packet/byte values and handles; malformed, duplicate, foreign and ambiguous objects fail closed. No-counter semantic digests remain compatible. The existing real packet startup profile checks exact stateless readback and the Core owner receipt; no additional owner is introduced. This source correction requires exact-HEAD mandatory CI and independent review, then owner merge and actual-main qualification.

PR35 remains a separate Draft manual-deployment contract. The correction must be integrated before its final private qualification; supporting counters does not create missing Core/generation receipts or authorize apply/admission, deployment, wrapper installation or timer catch-up. Non-destructive live-host qualification is separately owner-authorized; destructive L7 remains NOT RUN. Production is unchanged by this source follow-up.


## 2026-10-25 verified PR42 merge and PR35 integration

This checkpoint supersedes only earlier PR42 merge/main-verification-pending and PR35 a302 CI-pending statements; prior results remain historical. The owner squash-merged PR42 as main `e960dddb1100144ede6971365e35840c973e7d6b`, with one parent `ada32a1d` and a tree identical to qualified PR42 HEAD `486f56e`. Actual-main run [40113831263](https://github.com/Coxf0rd/fwrouter/actions/runs/40113831263), attempt 1, passed all 16 jobs, strict qualification, Main Smoke, native Mihomo/QCP and Docker Xray, hosted/provider/browser, kernel packet and safe recovery: 2666 unique cases and 2666 PASS, zero FAIL/SKIP/BLOCKED/NOT RUN in the requested scope. Actual-main bundle `12567279917` passed independent trusted-local offline verification at that exact main SHA. PR35's previous HEAD `a302e8d` run [40112432988](https://github.com/Coxf0rd/fwrouter/actions/runs/40112432988) also completed 16/16 SUCCESS with 2761 PASS; its earlier pending state is historical.

PR35 integrates that actual main without rewriting history. The prerequisite backend correction is already in main and is excluded from the resulting PR35 diff; the remaining eight paths contain only the public manual-deployment contract, documentation, synthetic tests and manifest registration. Focused contract tests: 95 PASS. The final integrated HEAD still requires its own full mandatory CI and independent review; earlier runs do not qualify that new HEAD.

Private deployment remains IMPLEMENTED, QUALIFICATION INCOMPLETE and this PR remains Draft. A source merge does not update the installed backend or establish genuine Core/generation native receipts. New exact source/pin approval, an authorized corrected backend operation, real existing-owner receipts, applicable private execution-chain/security qualification and live acceptance remain separate gates. The owner accepted bounded non-destructive live-host qualification; lack of a separate VM is not reintroduced as a prerequisite, while destructive L7 remains NOT RUN. No wrapper installation/invocation, Core apply/admit/refresh, timer catch-up, production deployment or merge is authorized by this checkpoint.


## Owner decision: public-contract merge only — 2026-10-25

The owner explicitly authorized preparing PR35 for merge as **public documentation, a declarative deployment contract and isolated synthetic tests only**. This supersedes the earlier requirement to keep this public PR in Draft until private/live deployment qualification. Public merge readiness requires final exact-HEAD mandatory CI, strict evidence verification and independent public-source review. It does not require performing or claiming the deferred production operation. Earlier Draft checkpoints and private test results remain historical evidence.

This decision does not approve private implementation bytes or pins and does not qualify or activate deployment. Private status remains **IMPLEMENTED, QUALIFICATION INCOMPLETE / STOP**. Genuine installed native-proof and existing-owner receipts, complete applicable private execution/security qualification, source/pin approvals, controlled backend preparation, wrapper installation and first invocation, timer restoration/catch-up and live acceptance remain separate uncompleted gates and owner decisions. The owner declined a production backend update during this source-only continuation. No production command, private policy update or automatic CD is added by this PR. The privileged wrapper remains outside Git and is not distributed by the public contract.


## Multi-address Docker Direct and terminal rules failure projection — 2026-10-26 (IMPLEMENTATION IN PROGRESS)

The authorized source correction addresses two blockers observed before native Core proof. Docker Direct under global VPN/selective policy must classify every validated IPv4 address from the collector-owned complete inventory, while preserving the scalar primary matcher for existing readers. The bounded manifest carries a safe projection of the existing collector snapshot, explicit runtime coverage, and the canonical matcher set; nft rendering requires these facts to agree and fails closed on partial, malformed, IPv6-present, over-bound, or conflicting Docker sources. The projection excludes raw Docker config/environment and is not an independent discovery/provenance claim. Full VPN Docker multi-IPv4 remains unsupported. Secondary-address policy collisions must not depend on rule order. No immunity bypass, provider-specific exception, parallel owner, accounting redesign, or production address deletion is in scope.

A manual rules apply that fails before kernel work must persist the terminal rules-domain failure only while its `last_apply_job_id` and running state still belong to that job, then re-raise the original exception for the job manager. Prior active and last-good rules remain intact; lazy read repair is not the completion mechanism.

The hosted packet scenario keeps the established single-address VPN phases intact, then expands only the synthetic collector inventory for a native secondary-address Direct proof. Its isolated client role validates its fixed address, interface, and route surface before installing the fixed alias, and endpoint TCP/UDP observations must bind to that alias. This does not claim Docker discovery E2E. The bounded source package and regressions are implemented; exact source hashes, independent QA, mandatory hosted packet/native qualification, and source integration remain separate pending gates. Production/live state is not changed by this source task.

## Native proof host-compatibility correction — source work in progress (2026-10-26)

The private qualification identified that the Core applied-manifest receipt path used the generic 16 MiB artifact default for an observed approximately 24 MB manifest. The source correction gives only this Core owner artifact a streamed 64 MiB bound; the proof parses the same bounded bytes and checks the closing hash against its initial read. Other artifact limits remain unchanged. Synthetic tests cover large success, over-bound rejection and replacement across the receipt fence.

The Core IP proof also needs to support the already documented host IPv6-disablement model. The bounded source design accepts disabled IPv6 only after exact interface-name/index and sysctl inventory agreement, `disable_ipv6=1` for `all`, `default`, `lo` and every interface, and empty IPv6 address/all-table route readbacks; those facts enter the receipt semantic hash and closing fence. Active/partially enabled IPv6 retains the existing mark-rule and local-route checks. Disabled mode reports the absent local-route fact as false and separate disabled-proof/policy-enforced facts, avoiding a false claim that a route exists. This does not configure IPv6. Focused source tests pass; no native proof PASS, live modification or deployment is claimed. Exact-HEAD review and hosted/native qualification remain open.

Review tightened the IPv6 JSON subprocess boundary: the proof now drains both pipes with explicit 4 MiB stdout and 64 KiB stderr limits, and a three-second deadline that kills and reaps the child. Overflow, timeout, nonzero exit, invalid JSON, or process denial remains fail-closed. Focused regressions cover the reader's pipe/process contract; safe real-child synthetic checks are run separately because routine pytest intentionally blocks child-process execution. No native proof PASS or host-side action is claimed.

## Mihomo native-proof large-config bound — source correction in review (2026-10-26)

The observed generated Mihomo config is approximately 20.8 MB, above the generic native-proof reader's 16 MiB default but within the established Mihomo YAML helper's 32 MiB bounded contract. `_mihomo_readback` now obtains text from that no-follow stable reader, hashes and parses the same UTF-8 content, then requires a matching closing helper hash. Parsing remains tied to the proof-owned file snapshot rather than alternate adapter-supplied text; a regression injects a stale adapter override while the production adapter continues to use its strict file reader. Generic artifact limits are unchanged. Focused large-config, over-limit, symlink, replacement and injected-override regressions pass. Independent source review and exact-HEAD CI remain pending; no native proof PASS, production action or deployment is claimed.

### Mihomo owner receipt routing-profile compatibility — source correction in review (2026-10-26)

The strict native reader now matches only the finite routing-input profiles used by current receipt owners: ordinary full routing or `None`, proof-only legacy admission's exact ten-field durable snapshot, and the existing fixed-generation eight-field projection. Shared tables/files/source inputs are fingerprinted once; profile payloads are canonicalized and only one distinct complete fingerprint may match the receipt. The proof-only profile is cross-checked against its direct owner capture and the opening read-only database routing/selection snapshot. Missing required fields, semantic routing drift, unknown profiles, malformed receipt version, or a changing receipt/config/runtime fence remain fail-closed. No fingerprint/receipt version migration, persisted intent change, production receipt edit or runtime operation is introduced. Focused synthetic contracts cover owner projection parity, full receipt writer-to-reader matching, error metadata exclusion, routing drift and malformed/ambiguous evidence. Source remains uncommitted and unpublished pending independent review and exact-HEAD qualification; production native proof remains incomplete.


### 2026-10-26 — Native proof logical selection target correction

PR49 source/main `2a97285` was installed backend-only, but live strict owner reproof remained BLOCKED (`native_generation_receipt_incomplete`); no deployment PASS. Read-only diagnosis identified a supported logical VPN proxy-group omitted from the native reader's concrete-target set. A bounded source correction and synthetic negative regressions are being qualified separately; runtime routing, native selection and receipts are not edited. Gateway-only recovery was separately owner-authorized and both subscriptions returned HTTP200. Events/four timers remain held. Private wrapper and Stage5 remain outside scope. Further live proof requires qualified source and the existing controlled deployment/owner contracts.

Qualification checkpoint: focused native-proof/admission/Mihomo regressions252PASS; Ruff, manifest189-file catalog, clean surface and independent frozen source/security review PASS. PR https://github.com/Coxf0rd/fwrouter/pull/50 is Draft while complete exact-HEAD mandatory CI runs. Local/PR source qualification is not installed native proof or live acceptance.


### 2026-10-27 — Stage 5 bounded WAL-safe database backup correction

The owner authorized the first bounded implementation package: replace `database_admin.backup_database_file()` raw main-file copying with an SQLite read-snapshot online backup, validation of actual snapshot contents plus integrity/FK, private no-replace publication and durable receipt. See [contract](../docs/DATABASE_BACKUP.md). The defect is demonstrated on synthetic WAL-active SQLite; it is not evidence of production data loss or a failed independently qualified rollout backup.

This package does not approve the proposed configuration D2/D4 contracts, change existing rebuild selection/routing eligibility, implement maintenance admission, start the general Database Architecture & Integrity Audit, or authorize deployment/real restore. Separate local inventory/design/revision work remains architectural input; historical READY/NOT STARTED entries describe their dated checkpoints. Exact-HEAD source/tests/review/CI and owner Squash and Merge are separate gates; no production acceptance is claimed by this roadmap entry.


### 2026-10-27 — Stage 5 maintenance admission / restore qualification boundary

The WAL-safe backup prerequisite is merged as PR51 (`b15db5a3`). The next source-only package introduces an independent API-verified `control-plane.import` capability before resolver/schema/writer side effects and preserves domain selection/CAS fences. See [maintenance admission contract](../docs/CONTROL_PLANE_MAINTENANCE_ADMISSION.md). Caller attribution, root API process identity and proxy roles are not maintenance authentication.

Full restore qualification remains **BLOCKED**: the existing importer publishes individual rules files before its SQLite commit without a qualified forward-completion journal, and current lifecycle/Xray locks do not establish a held global offline exclusion. Rebuild refuses before backup/unlink until that context is qualified; isolated legacy-body tests do not prove admission. Future managed-resource validation/incarnation rebase must be implemented with its actual domain owner inside the existing import transaction; no `show_inactive` metadata or generic registry is introduced early. The next architectural decisions are a lifecycle-owner held exclusion and an import-specific commit/forward-recovery contract, not weaker guards. Source/security tests and CI are separate from restore/live qualification. No production operation, deployment, migration, routing change, or subsequent configuration slice is authorized by this package.

## Stage 5 presentation first slice — implementation under qualification (2026-10-27)

The authorized bounded slice manages `show_inactive` through the existing
presentation owner and SQLite row, with field-local incarnation/revision,
conditional HTTP writes, a separately scoped presentation capability, API-first
CLI, in-memory browser unlock and revision-fenced read projections. Existing
maintenance import/rebuild owners from PR52 perform value validation and local
incarnation rebase; no new recovery/generation owner or eligibility is added.
WAL-safe backup PR51 and maintenance PR52 are merged prerequisites.

Source/tests/QA/CI are under qualification, not deployment. Deployed proxy/TLS,
canonical origin, script integrity and credential custody remain UNKNOWN;
browser/CLI production activation remains BLOCKED until separately qualified.
See [client-list configuration contract](../docs/CLIENT_LIST_CONFIGURATION.md).
No routing, adapter, host service or private deployment code is changed.

## Stage 5 — client registry package (2026-10-27, qualification pending)

Implement the approved credential-bound identity prerequisite using protected
host policy and existing presentation admission, separate from maintenance.
Bounded root provisioning, distinct UI/CLI/integration credentials, scoped
identity, policy CAS/leases and durable no-fallback cutover are the source scope.
Client audit integration/log rendering/retention and Stage8 delegation remain
separate. Production activation, custody/proxy/origin qualification and deployed
client migration are NOT performed or authorized by this package. Local canonical
roadmap contains newer audit/design context; this append preserves prior source
history and is not a claim that its full local contents were published.


## Stage 5 — audit attribution integration (2026-10-27, qualification pending)

PR54 is owner-merged at main `cb36797238e3198ca90363413c93bd2c3ea7e996`;
actual-main mandatory CI and trusted-checkout offline evidence verification PASS.
This next bounded source package adopts verified registry identity in the existing
presentation-owner audit and request/job correlation, while excluding identity
from existing unprivileged event/log/diagnostic/job projections. See
[attribution contract](API_CLIENT_ATTRIBUTION.md). Existing unadopted management
operations remain explicitly unverified. No new log store, access-log subsystem,
registry scope, retention or native/recovery owner is introduced.

Implementation, independent review and exact-HEAD PR CI remain separate gates.
Production activation and rich HTTP identity reads remain BLOCKED until separately
qualified proxy/TLS/origin, credential custody, worker compatibility and log-access
authorization. No deployment, production changes or later package is authorized.
This source checkpoint does not claim to publish all newer local canonical evidence.


### Stage5 logging access and retention — bounded source package (2026-10-27)

Base main `7bf1a79ac8fe28b71def9f06e75a1c7e1c1cd1d2`, actual-main run40519112883
passed16mandatoryjobs and independent offline bundle verification. Source package
protects audit/security from blanket operational expiry and coordinates JSONL
append/rewrite ownership. Extended identity stays host-admin-only; source/CI
qualification and production access/retention capacity remain separate.
See [contract](LOGGING_ACCESS_AND_RETENTION.md), [audit](audits/stage5_logging_access_retention_2026-10-27/REPORT.md),
and [read-only CI timing recommendation](audits/stage5_logging_access_retention_2026-10-27/CI_PERFORMANCE_AUDIT.md).
Canonical roadmap remains `/решения/roadmap/fwrouter/ROADMAP.md`; preserve its newer
local decisions rather than overwriting them with this source checkpoint.


### Stage5 secure event reading — source package (2026-10-28)

Base mainbe5395541b1417bb76316179e9c43673d5254dfa has qualified actual-main CI40559068515, main smoke and offline evidence verification. The next bounded package is [secure event reading](SECURE_EVENT_READING.md): independently issued events.read, registry-only admission, safe bounded projection, unchanged legacy-reader redaction. Source/QA/exactHEADCI must be separately recorded; no production activation, retention or workflow changes follow. The canonical local roadmap remains `/решения/roadmap/fwrouter/ROADMAP.md`; this repository checkpoint is not its full mirror.


## Maintenance — Mihomo transparent health and unavailable fixed nodes (2026-11-11)

This bounded maintenance task is separate from the closed Stage 6.2 and does not start Stage 6.3. Its source baseline is qualified Main `756f6996cacc7e6ea601e9e2904ac3906fa00a84`; production still selects `d2d92436efc0a713cdb8db913e6bd947d5278429` (`fwrouter-deploy --check`: NOOP). No deployment, reconcile, restart or client reassignment is authorized here.

Read-only revalidation supersedes the November 6 node snapshot: Norway is healthy with 8 fixed assignments. The former USA TLS node is now inventory-missing since November 9, absent from generated Mihomo and Xray bindings, with zero assignments; its former endpoint times out from both host and Xray network namespace. Estonia remains active/failed with 8 fixed assignments: TCP succeeds from both namespaces, but an HTTPS observation through its existing handoff fails with correlated REALITY authentication errors. Source URI public key/short ID/SNI/fingerprint agree with persisted and generated parameters. There is no demonstrated FWRouter parameter corruption to correct. Remote server/configuration-owner evidence or a corrected authoritative subscription is required; do not guess credentials or silently replace fixed intent with another node or DIRECT.

The transparent health correction replaces active TCP connects to REDIR/TPROXY listeners with passive kernel socket observation, preserving protocol, binding and fail-closed admission checks. It does not assert packet forwarding or replace native/packet proof. Missing, mismatched and unobservable sockets must continue to fail native readiness; controller reachability alone is not qualification. Regression and independent review/required PR qualification gate user merge; a separately authorized deployment and live acceptance must verify that installed routine state requests stop generating the old loopback warnings. Until that deployment, source correction does not resolve installed warning noise. Existing Stage 6A and Stage 8 -> 8A -> 7 decisions remain unchanged.

Local source verification: 143 adapter/config regressions plus 34 caller/cache/state-projection regressions PASS (177 unique tests, zero FAIL/SKIP); independent QA PASSED. Manifest 215 suites, acceptance catalog 57 nodes, 16 authorized SKIP policies, Ruff, Actionlint and source-surface checks PASS. Ten read-only candidate socket snapshots accepted the existing live TCP/UDP dual-stack listeners and rejected wrong protocol/bind with Python active TCP probes forbidden. Norway HTTPS through its existing handoff returned 204; Estonia failed its controlled TLS request with REALITY errors matched to the exact client source port/node/destination. Exact-source hosted qualification belongs to the focused PR; this source checkpoint does not assert deployment or restoration of the blocked remote node.

Hosted integration caught an existing freshness fixture that still intercepted the retired TCP probe (`43020903148` push-fast / `43020946501` PR, source `3623cda`). The fixture now verifies separate passive snapshots across healthy -> TCP missing -> healthy observations, exact queried ports, and prohibition of active probes; cache/read-equivalence assertions remain. Final six-suite local regression: 193 PASS, zero FAIL/SKIP; independent follow-up QA PASSED (16 configured-metadata tests). The failed first runs are not qualification evidence; final exact-source hosted receipts are linked from the focused PR.
