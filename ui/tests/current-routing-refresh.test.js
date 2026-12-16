const assert = require("assert");
const fs = require("fs");
const path = require("path");

const uiRoot = path.resolve(__dirname, "..");
const commonSource = fs.readFileSync(path.join(uiRoot, "static/js/fwrouter-common.js"), "utf8");
const userSource = fs.readFileSync(path.join(uiRoot, "static/js/user.js"), "utf8");

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function buildRefreshHarness() {
  const helpers = commonSource.match(/function routerSummaryViewActive\(\)[\s\S]*?function subscribeVisibleRouterSummary\(listener\) \{[\s\S]*?\n  }/);
  assert.ok(helpers, "shared router summary refresh helpers should be present");
  const doc = { visibilityState: "visible", documentElement: { dataset: { view: "" } }, addEventListener() {} };
  const timers = new Map();
  const calls = [];
  const listeners = new Set();
  let nextTimer = 1;
  const win = {
    setInterval(fn, ms) { const id = nextTimer++; timers.set(id, { fn, ms }); return id; },
    clearInterval(id) { timers.delete(id); },
    addEventListener() {},
  };
  const store = {
    getRouterSummary(options) {
      const request = deferred();
      calls.push({ options, request });
      return request.promise;
    },
  };
  const create = new Function(
    "document", "window", "FwrouterDataStore", "routerSummaryListeners",
    `const ROUTER_SUMMARY_REFRESH_MS = 15000;
     let routerSummaryRefreshTimer = null;
     let routerSummaryRefreshPending = null;
     let routerSummaryActiveView = "";
     let lastRouterSummary = null;
     ${helpers[0]}
     return { syncRouterSummaryRefresh, refreshVisibleRouterSummary, timers: () => routerSummaryRefreshTimer, last: () => lastRouterSummary };`,
  );
  const harness = create(doc, win, store, listeners);
  listeners.add((router) => calls.push({ dispatched: router }));
  return { doc, timers, calls, harness };
}

(async () => {
  const { doc, timers, calls, harness } = buildRefreshHarness();
  const provenanceSource = commonSource.match(/function renderCurrentAutoProvenance\(node, router, effectiveMode\) \{[\s\S]*?\n  }/)?.[0];
  assert.ok(provenanceSource, "shared auto provenance renderer should exist");
  const renderProvenance = new Function("window", "t", `${provenanceSource}; return renderCurrentAutoProvenance;`)({ FwrouterSettingsEvents: { formatTs: () => "time" } }, (key) => key);
  const provenanceNode = { hidden: false, textContent: "" };
  renderProvenance(provenanceNode, { global_mode: "DIRECT", current_server_source: "auto" });
  assert.strictEqual(provenanceNode.hidden, true, "global DIRECT does not display stale auto-selection provenance");
  renderProvenance(provenanceNode, { global_mode: "DIRECT", current_server_source: "auto" }, "VPN");
  assert.strictEqual(provenanceNode.hidden, false, "a User VPN override can still show its active auto target provenance");
  harness.syncRouterSummaryRefresh("user", true);
  assert.strictEqual(calls.length, 1, "view entry does an immediate summary GET");
  assert.strictEqual([...timers.values()][0].ms, 15000, "visible refresh interval is bounded to 15 seconds");
  const interval = [...timers.values()][0].fn;
  interval();
  interval();
  assert.strictEqual(calls.length, 1, "slow summary requests are deduplicated");
  calls[0].request.resolve({ router: { current_server_name: "A" } });
  await harness.refreshVisibleRouterSummary();
  assert.strictEqual(calls[1].dispatched.current_server_name, "A");
  assert.strictEqual(harness.last().current_server_name, "A");

  doc.visibilityState = "hidden";
  harness.syncRouterSummaryRefresh("user", false);
  assert.strictEqual(timers.size, 0, "hidden pages stop the polling timer");
  await harness.refreshVisibleRouterSummary();
  assert.strictEqual(calls.length, 2, "hidden pages issue no summary GET");
  doc.visibilityState = "visible";
  harness.syncRouterSummaryRefresh("admin", true);
  assert.strictEqual(calls.length, 3, "visibility return immediately refreshes once");
  calls[2].request.resolve({ router: { current_server_name: "B" } });
  await harness.refreshVisibleRouterSummary();

  const applySource = userSource.match(/function applyUserRoutingSummary\(router\) \{[\s\S]*?\n  }/)?.[0];
  assert.ok(applySource, "User routing summary patcher should exist");
  const draft = { value: "unsaved setting" };
  const provenance = { hidden: false, textContent: "old cause" };
  const labelCalls = [];
  const provenanceCalls = [];
  const userDoc = { documentElement: { dataset: { view: "user" } } };
  const win = {
    FwrouterLabels: { safeHumanServerLabel: (value) => value || "Server name unavailable" },
    FwrouterUI: { renderCurrentAutoProvenance: (node, router) => provenanceCalls.push({ node, router }) },
  };
  const makePatcher = new Function(
    "document", "powerApplyInFlight", "canUseGlobalServerLabel", "currentUserMode", "currentUserModeSource", "setServerCurrentLabel", "el", "window", "t",
    `return (${applySource});`,
  );
  const patcher = (settings) => makePatcher(
    userDoc,
    Boolean(settings.pending),
    () => (settings.override || "VPN-AUTO") === "VPN-AUTO",
    settings.mode || "VPN",
    settings.source || "USER_OVERRIDE",
    (value) => labelCalls.push(value),
    () => provenance,
    win,
    (key) => key,
  );
  patcher({ override: "server-subject-fixed" })({ current_server_name: "global-A", current_server_source: "auto" });
  assert.strictEqual(labelCalls.length, 0, "subject-fixed selections do not inherit global auto labels");
  assert.strictEqual(provenance.hidden, true, "fixed routing clears stale auto provenance");
  patcher({ mode: "DIRECT", source: "GLOBAL" })({ global_mode: "DIRECT", current_server_name: "global-A", current_server_source: "manual" });
  assert.strictEqual(labelCalls.at(-1), "DIRECT", "inherited global DIRECT updates the current label");
  patcher({ mode: "VPN", source: "ADMIN_OVERRIDE" })({ global_mode: "DIRECT", current_server_name: "vpn-A", current_server_source: "auto" });
  assert.strictEqual(labelCalls.at(-1), "vpn-A", "forced VPN mode is not overwritten by global DIRECT");
  assert.strictEqual(draft.value, "unsaved setting", "summary updates leave settings drafts untouched");
  patcher({ pending: true })({ current_server_name: "new" });
  assert.strictEqual(labelCalls.at(-1), "vpn-A", "poll does not overwrite the target during an in-flight apply");

  const selectionSource = userSource.match(/function observedServerOverrideId\([\s\S]*?(?=\n  function applyServerPingData\()/)?.[0];
  assert.ok(selectionSource, "User identity and companion reads should be present");
  const pingSource = userSource.match(/function applyServerPingData\(data, options\) \{[\s\S]*?\n  \}/)?.[0];
  const powerSource = userSource.match(/function currentPowerSelectionTarget\(\) \{[\s\S]*?\n  \}/)?.[0];
  assert.ok(pingSource && powerSource, "User ping-list handler and power decision should be present");
  const statusSource = userSource.match(/function updateUserStatus\(\) \{[\s\S]*?(?=\n  function setServerCurrentLabel\()/)?.[0];
  assert.ok(statusSource, "The actual user status renderer should be present");
  const reads = [], overrides = [], displayed = [];
  const chips = new Map();

  const router = { global_mode: "VPN", current_server_name: "Old VPN" };
  const labels = { a: "Old VPN", b: "Fixed VPN" };
  const fixture = new Function(
    "dataStore", "fetchApiV2", "document", "window", "getKnownServerName", "paintLabel", "paintChip",
    `let currentSubjectId = "", currentClientIp = "", currentSubject = null, currentSubjectServerId = null;
      let whoamiReadId = 0, acceptedWhoamiReadId = 0, failedAuthoritativeWhoamiReadId = 0, pendingForcedWhoami = null;
      let currentAdminMode = "GLOBAL", currentUserMode = "VPN", currentUserModeSource = "GLOBAL";
      let userServerOverride = "VPN-AUTO", preferredServer = "", lastAutoPreferred = "", powerApplyInFlight = false;
      let statusNode = null;
      const t = (key) => key, actionMessage = (error) => error.message;
      const el = (id) => id === "userStatus" ? statusNode : null;
      const adminModeOf = () => "GLOBAL", resolveUserMode = (mode) => mode;
      const syncModeSegment = () => updateUserStatus(), syncSelectionStateFromOverride = () => {};
      const updatePowerModeTone = () => {}, repaintLists = () => {}, setText = () => {};
      const parseCurrentServerName = (name) => ({ full: name });
      const modeStatusLabel = () => currentUserMode;
      const modeSourceLabel = (source) => source, modeSourceTone = () => "neutral";
      const setStatusChip = paintChip;
      const rememberAutoTarget = (name) => { lastAutoPreferred = name; };
      const isAutoOverride = (name) => name === "VPN-AUTO";
      let currentServerName = "DIRECT", proxyAllNames = [], activeAllValue = "", activeAutoValue = "";
      const setServerCurrentLabel = (label) => {
        currentServerName = label === null ? "" : String(label || "DIRECT");
        paintLabel(label);
        updateUserStatus();
      };
      const currentSelectionToTarget = () => "Manual candidate";
      const getRememberedAutoTarget = () => "";
      const filterHidden = (names) => names, fillAutoPicker = () => {}, fillAllPicker = () => {};
      const syncCurrentHighlights = () => {}, clearDynamicStatus = () => {}, userPingConfig = {};
      const loadClientExternalIpPair = () => { throw new Error("unexpected IP refresh"); };
      ${selectionSource}
      ${statusSource}
      ${pingSource}
      ${powerSource}
      ${applySource}
      return {
        loadCurrentWhoami, loadUserServerOverride, applyUserRoutingSummary, applyServerPingData, currentPowerSelectionTarget,
        currentOverride: () => userServerOverride,
        watchStatus: (mode, source) => {
          currentUserMode = mode;
          currentUserModeSource = source;
          statusNode = { textContent: "" };
          return statusNode;
        },
      };`,
  )(
    { getWhoami: () => { assert.ok(reads.length); return reads.shift()(); }, getRouterSummary: async () => ({ router }) },
    () => { assert.ok(overrides.length); return overrides.shift()(); },
    userDoc, win, (id) => labels[id], (label) => displayed.push(label),
    (id, label, tone) => chips.set(id, [label, tone]),
  );
  const auto = { subject_id: "lan:fixture", applied_mode: "VPN", effective_state: { server_override: null } };
  const binding = { subject_id: auto.subject_id, selected_server_id: "b", apply_state: "clean" };
  const fixed = { ...auto, effective_state: {
    server_override: binding, selected_server_id: "b", selected_server_source: "subject_override",
  } };
  const whoami = (subject) => ({ whoami: { subject } });
  reads.push(() => whoami(auto));
  overrides.push(() => ({ server_override: null }));
  assert.strictEqual((await fixture.loadUserServerOverride()).effective.target, "Old VPN");
  assert.strictEqual(fixture.currentPowerSelectionTarget(), "Manual candidate", "known AUTO preserves the picker decision");

  const started = deferred(), late = deferred();
  reads.push(() => whoami(auto));
  overrides.push(() => { started.resolve(); return late.promise; });
  const old = fixture.loadUserServerOverride();
  await started.promise;
  reads.push(() => whoami(fixed));
  await fixture.loadCurrentWhoami({ force: true });
  assert.strictEqual(displayed.at(-1), "Fixed VPN");
  assert.strictEqual(fixture.currentOverride(), "Fixed VPN", "same-ID whoami updates the configured control before the companion");
  assert.strictEqual(fixture.currentPowerSelectionTarget(), "VPN-AUTO", "fixed control resets rather than applying the manual candidate");
  fixture.applyUserRoutingSummary(router);
  assert.strictEqual(displayed.at(-1), "Fixed VPN", "same-subject global summary must not repaint typed fixed selection");
  late.resolve({ server_override: null });
  assert.strictEqual(await old, null);
  assert.strictEqual(displayed.at(-1), "Fixed VPN", "companion response from the previous observation must be ignored");

  reads.push(() => whoami(fixed));
  overrides.push(() => ({ server_override: binding }));
  assert.strictEqual((await fixture.loadUserServerOverride()).effective.target, "Fixed VPN");
  reads.push(() => whoami(fixed));
  overrides.push(() => ({ server_override: { ...binding, selected_server_id: "a" } }));
  assert.strictEqual(await fixture.loadUserServerOverride(), null, "conflicting companion cannot replace the accepted binding");
  assert.strictEqual(displayed.at(-1), "Fixed VPN");

  const superseded = deferred();
  reads.push(() => superseded.promise);
  const oldWhoami = fixture.loadCurrentWhoami();
  reads.push(() => Promise.reject(new Error("cancelled")));
  await assert.rejects(fixture.loadCurrentWhoami({ force: true }), /cancelled/);
  superseded.resolve(whoami(auto));
  await assert.rejects(oldWhoami, /state.apply_unconfirmed/);
  fixture.applyUserRoutingSummary(router);
  assert.strictEqual(displayed.at(-1), null, "failed newer read cannot resurrect cached AUTO or a current label");
  fixture.applyServerPingData({ srv: { now: "Stale ping VPN" } }, { skipIpRefresh: true });
  assert.strictEqual(displayed.at(-1), null, "late ping response cannot revive a failed identity");
  assert.strictEqual(fixture.currentPowerSelectionTarget(), "", "failed newer read does not offer a target");

  reads.push(() => whoami({ ...auto, effective_state: {} }));
  await fixture.loadCurrentWhoami({ force: true });
  fixture.applyUserRoutingSummary(router);
  assert.strictEqual(displayed.at(-1), null, "absent override is not explicit AUTO");
  fixture.applyServerPingData({ srv: { now: "Stale ping VPN" } }, { skipIpRefresh: true });
  assert.strictEqual(displayed.at(-1), null, "late ping response cannot revive an unknown selection");
  assert.strictEqual(fixture.currentPowerSelectionTarget(), "", "unknown selection does not offer a target");

  reads.push(() => whoami(auto));
  await fixture.loadCurrentWhoami({ force: true });
  fixture.applyServerPingData({ srv: { now: "Legitimate AUTO VPN" } }, { skipIpRefresh: true });
  assert.strictEqual(displayed.at(-1), "Legitimate AUTO VPN", "confirmed AUTO still accepts a ping-list label");

  reads.push(() => whoami(auto));
  overrides.push(() => ({ server_override: null }));
  assert.strictEqual((await fixture.loadUserServerOverride({ force: true })).effective.target, "Old VPN");
  const emergency = { ...fixed, effective_state: {
    ...fixed.effective_state, mode_source: "EMERGENCY_DIRECT", effective_mode: "direct",
  } };
  reads.push(() => whoami(emergency));
  await fixture.loadCurrentWhoami({ force: true });
  fixture.applyUserRoutingSummary(router);
  assert.strictEqual(displayed.at(-1), "DIRECT", "emergency direct does not show the fixed VPN target");
  fixture.applyServerPingData({ srv: { now: "Stale ping VPN" } }, { skipIpRefresh: true });
  assert.strictEqual(displayed.at(-1), "DIRECT", "late ping response cannot replace emergency DIRECT");

  reads.push(() => whoami({
    ...emergency, effective_state: { ...emergency.effective_state, server_override: null },
  }));
  await fixture.loadCurrentWhoami({ force: true });
  fixture.applyServerPingData({ srv: { now: "Stale ping VPN" } }, { skipIpRefresh: true });
  assert.strictEqual(displayed.at(-1), "DIRECT", "emergency DIRECT still wins over an explicit AUTO binding");

  reads.push(() => whoami(null));
  assert.strictEqual((await fixture.loadCurrentWhoami({ force: true })).subjectId, "");
  fixture.applyUserRoutingSummary(router);
  assert.strictEqual(displayed.at(-1), null, "confirmed identity reset leaves no inherited target");
  const activeChip = () => chips.get("userStatusState");
  const active = ["user.status.active", "green"];
  const neutral = ["user.status.inactive", "neutral"];
  const withRuntime = (subject, status, subjectId = subject.subject_id) => ({
    ...subject,
    effective_state: {
      ...subject.effective_state,
      scoped_runtime: { subject_id: subjectId, status, applied: status === "applied" },
    },
  });
  const accept = async (subject) => {
    reads.push(() => whoami(subject));
    return fixture.loadCurrentWhoami({ force: true });
  };
  const pendingStates = [
    "pending_missing_vpn_runtime",
    "pending_unresolved_subject_match",
    "pending_core_bypass",
  ];
  for (const mode of ["VPN", "SELECTIVE"]) {
    const node = fixture.watchStatus(mode, "USER_OVERRIDE");
    const subject = { ...fixed, applied_mode: mode };
    await accept(withRuntime(subject, "applied"));
    assert.deepStrictEqual(activeChip(), active);

    for (const pending of pendingStates) {
      await accept(withRuntime(subject, pending));
      assert.deepStrictEqual(activeChip(), neutral);
      assert.strictEqual(node.textContent, mode);
      assert.strictEqual(displayed.at(-1), "Fixed VPN", "pending status does not clear the selected server");
      await accept(withRuntime(subject, "applied"));
      assert.deepStrictEqual(activeChip(), active, "accepted applied snapshot immediately restores Active");
    }
  }

  fixture.watchStatus("VPN", "USER_OVERRIDE");
  await accept(withRuntime(fixed, "pending_core_bypass", "lan:neighbor"));
  assert.deepStrictEqual(activeChip(), active, "pending runtime for a different subject does not lower Active");

  const oldRuntime = deferred();
  reads.push(() => oldRuntime.promise);
  const staleRuntimeRead = fixture.loadCurrentWhoami();
  const nextId = "lan:next";
  const next = { ...fixed, subject_id: nextId, effective_state: {
    ...fixed.effective_state, server_override: { ...binding, subject_id: nextId },
  } };
  await accept(withRuntime(next, "applied"));
  oldRuntime.resolve(whoami(withRuntime(fixed, "pending_missing_vpn_runtime")));
  await assert.rejects(staleRuntimeRead, /state.apply_unconfirmed/);
  assert.deepStrictEqual(activeChip(), active, "rejected older pending cannot repaint the new subject");

  fixture.watchStatus("VPN", "GLOBAL");
  const inherited = { ...auto, applied_mode: "GLOBAL", mode_source: "GLOBAL", effective_state: {
    ...auto.effective_state, effective_mode: "VPN", mode_source: "GLOBAL",
  } };
  await accept(withRuntime(inherited, "not_applicable"));
  fixture.applyUserRoutingSummary(router);
  assert.deepStrictEqual(activeChip(), active, "the existing inherited global presentation is unchanged");

  const directNode = fixture.watchStatus("DIRECT", "EMERGENCY_DIRECT");
  await accept(withRuntime(emergency, "pending_core_bypass"));
  assert.deepStrictEqual(activeChip(), neutral);
  assert.strictEqual(directNode.textContent, "user.status.disconnected", "emergency DIRECT keeps its existing presentation");

  assert.deepStrictEqual([reads.length, overrides.length], [0, 0]);

  console.log("fwrouter visible routing refresh behavior ok");
})().catch((error) => { process.nextTick(() => { throw error; }); });
