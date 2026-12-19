const assert = require("assert");
const fs = require("fs");
const path = require("path");
const test = require("node:test");
const vm = require("vm");

const root = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
const admin = fs.readFileSync(path.join(root, "static/js/admin.js"), "utf8");
const user = fs.readFileSync(path.join(root, "static/js/user.js"), "utf8");

function bodyBetween(source, start, end) {
  const startIndex = source.indexOf(start);
  assert.notStrictEqual(startIndex, -1, `${start} should exist.`);
  const endIndex = end ? source.indexOf(end, startIndex + start.length) : -1;
  return source.slice(startIndex, endIndex === -1 ? undefined : endIndex);
}

function assertMigratedAction(action) {
  assert.match(action.body, /window\.FwrouterUIAction\.runAction\(\{/, `${action.name} should use runAction.`);
  assert.match(action.body, new RegExp(`id:\\s*"${action.id.replace(/[.]/g, "\\.")}"`), `${action.name} should expose a stable action id.`);
  assert.match(action.body, action.api, `${action.name} should keep its API call.`);
  assert.match(action.body, action.scope, `${action.name} should use the expected explicit scope.`);
  assert.match(action.body, action.disable, `${action.name} should disable explicit controls.`);
  assert.match(action.body, action.pending, `${action.name} should keep the pending i18n key.`);
  assert.match(action.body, action.failed || /failedMessage:\s*"status\.error_prefix"/, `${action.name} should keep localized error handling.`);
  assert.match(action.body, /\}\)\.catch\(/, `${action.name} should handle UI lifecycle errors locally.`);
  assert.doesNotMatch(action.body, /setPendingState|setPendingStateMany|setPendingScope|flashScopeResult/, `${action.name} should not keep manual lifecycle helpers.`);
  assert.doesNotMatch(action.body, /closest\(/, `${action.name} should not discover lifecycle targets with closest().`);
}

assert.match(
  admin,
  /const GLOBAL_FIXED_TARGET_KINDS = new Set\(\["vpn_server", "custom_https_proxy"\]\)/,
  "Admin autolist should allow custom HTTPS proxy rows as fixed targets.",
);
assert.match(
  admin,
  /function isGlobalFixedTargetKind\(kind\)[\s\S]*GLOBAL_FIXED_TARGET_KINDS\.has\(String\(kind \|\| ""\)\)/,
  "Admin autolist should centralize fixed target kind eligibility.",
);
assert.match(
  bodyBetween(admin, "function syncAutolistApplyButton", "function renderAutolistServers"),
  /isGlobalFixedTargetKind\(meta\.kind\)[\s\S]*meta\.globalList !== false/,
  "Admin apply button should enable custom_https_proxy and vpn_server rows when global_list is true.",
);
assert.match(
  bodyBetween(admin, "async function activateAutolistServer", "async function loadAutolistPickPingData"),
  /!isGlobalFixedTargetKind\(meta\.kind\) \|\| meta\.globalList === false/,
  "Admin activate action should reject only non-fixed-target kinds or hidden rows.",
);
assert.doesNotMatch(
  bodyBetween(admin, "function syncAutolistApplyButton", "async function loadAutolistPickPingData"),
  /meta\.kind (?:===|!==) "vpn_server"/,
  "Admin autolist should not hard-code vpn_server as the only fixed target kind.",
);
assert.match(
  html,
  /id="serversState"/,
  "User page should expose a visible status target for server apply/power errors.",
);
assert.match(
  html,
  /id="routingState"/,
  "User page should expose a visible status target for mode action errors.",
);

[
  {
    name: "Admin global mode save",
    body: bodyBetween(admin, "async function saveAdminGlobalMode", "function sortedAutolistServers"),
    id: "admin.global_mode.save",
    api: /fetchApiV2\("\/routing\/global"[\s\S]*method:\s*"POST"[\s\S]*mode:\s*next\.toLowerCase\(\)[\s\S]*requested_by:\s*"ui"[\s\S]*run_now:\s*false/,
    scope: /scope:\s*scopeNode/,
    disable: /disable:\s*controls/,
    pending: /pendingMessage:\s*"status\.saving"/,
    refresh: /confirm:\s*async \(\) => waitForAppliedState[\s\S]*loadAdminVpnOverview[\s\S]*adminCurrentMode === next/,
  },
  {
    name: "Admin autolist reset",
    body: bodyBetween(admin, "async function resetAutolistManualServer", "function ensureAdminGlobalPills"),
    id: "admin.autolist.reset_manual_server",
    api: /fetchApiV2\("\/routing\/global\/fixed-server\?confirm_switch=true&requested_by=ui"[\s\S]*method:\s*"DELETE"/,
    scope: /scope:\s*applyButton/,
    disable: /disable:\s*\[applyButton\]/,
    pending: /pendingMessage:\s*"admin\.status\.return_auto"/,
    refresh: /confirm:\s*async\s*\(\)\s*=>\s*waitForAppliedState[\s\S]*isConfirmedGlobalAuto\(adminServerMode, adminCurrentSource\)[\s\S]*loadAdminVpnOverview\(\{ silent: true, force: true \}\)[\s\S]*loadAutolist\(\{ liveMeasure: false, skipOverview: true \}\)/,
  },
  {
    name: "Admin autolist activate",
    body: bodyBetween(admin, "async function activateAutolistServer", "async function loadAutolistPickPingData"),
    id: "admin.autolist.activate_server",
    api: /fetchApiV2\("\/routing\/global\/fixed-server"[\s\S]*method:\s*"POST"[\s\S]*server_id:\s*String\(match\.server_id\)[\s\S]*confirm_switch:\s*true/,
    scope: /scope:\s*applyButton/,
    disable: /disable:\s*\[applyButton\]/,
    pending: /pendingMessage:\s*"admin\.status\.switching"/,
    refresh: /dataStore\?\.invalidate\?\.\(\["routerSummary", "servers"\]\)[\s\S]*loadAdminVpnOverview\(\{ silent: true \}\)[\s\S]*loadAutolist\(\{ liveMeasure: false, skipOverview: true \}\)/,
  },
  {
    name: "Admin selective default",
    body: bodyBetween(admin, "async function saveSelectiveDefault", "function renderAdminVlessClients"),
    id: "admin.selective_default.save",
    api: /fetchApiV2\("\/routing\/global"[\s\S]*selective_default:\s*String\(selDef\)\.toLowerCase\(\)[\s\S]*requested_by:\s*"ui"[\s\S]*run_now:\s*true/,
    scope: /scope:\s*selectNode/,
    disable: /disable:\s*\[selectNode\]/,
    pending: /pendingMessage:\s*"status\.saving"/,
    refresh: /job:\s*\(action\) => action\?\.job\?\.job_id[\s\S]*confirm:\s*async \(\) => waitForAppliedState[\s\S]*loadAdminVpnOverview\(\{ silent: true \}\)/,
  },
  {
    name: "Admin device save",
    body: bodyBetween(admin, "async function saveAdminDevice", "function getAdminVlessClientRow"),
    id: "admin.device.save",
    api: /fetchApiV2\(`\/subjects\/\$\{encodeURIComponent\(normalized\)\}\/alias`[\s\S]*method:\s*"PATCH"[\s\S]*fetchApiV2\(`\/subjects\/\$\{encodeURIComponent\(normalized\)\}\/mode`[\s\S]*actor_scope:\s*"admin"[\s\S]*run_now:\s*false/,
    scope: /scope:\s*row \|\| saveButton \|\| modeSelect/,
    disable: /disable:\s*\[aliasInput,\s*modeSelect,\s*saveButton\]/,
    pending: /pendingMessage:\s*"status\.saving"/,
    refresh: /job:\s*\(action\) => action\?\.job\?\.job_id[\s\S]*waitForAppliedState[\s\S]*return \{ resultTarget: freshRow \|\| freshSaveButton \|\| freshModeSelect \|\| row \|\| saveButton \|\| modeSelect \};/,
  },
  {
    name: "Admin VLESS rename",
    body: bodyBetween(admin, "async function saveAdminVlessClientName", "async function deleteAdminVlessClient"),
    id: "admin.vless_client.rename",
    api: /fetchApiV2\(`\/xray\/clients\/\$\{encodeURIComponent\(clientId\)\}`[\s\S]*method:\s*"PATCH"[\s\S]*alias:\s*name \|\| null[\s\S]*requested_by:\s*"ui"/,
    scope: /scope:\s*row \|\| triggerNode \|\| input/,
    disable: /disable:\s*\[input,\s*triggerNode\]/,
    pending: /pendingMessage:\s*"status\.saving"/,
    refresh: /await loadAdminVlessClients\(false\)[\s\S]*return \{ resultTarget: getAdminVlessClientRow\(clientId\) \|\| triggerNode \|\| input \};/,
  },
  {
    name: "Admin VLESS delete",
    body: bodyBetween(admin, "async function deleteAdminVlessClient", "function wire"),
    id: "admin.vless_client.delete",
    api: /fetchApiV2\(`\/xray\/clients\/\$\{encodeURIComponent\(clientId\)\}`[\s\S]*method:\s*"DELETE"[\s\S]*requested_by:\s*"ui"/,
    scope: /scope:\s*row \|\| triggerNode/,
    disable: /disable:\s*\[triggerNode\]/,
    pending: /pendingMessage:\s*"status\.deleting"/,
    refresh: /window\.confirm\(t\("admin\.confirm\.delete_vless"\)\)[\s\S]*await loadAdminVlessClients\(true\)/,
  },
].forEach((action) => {
  assertMigratedAction(action);
  assert.match(action.body, action.refresh, `${action.name} should keep its refresh/apply confirmation path.`);
});

[
  {
    name: "User power target apply",
    body: bodyBetween(user, "async function onPowerClick", "async function loadRouting"),
    id: "user.power.apply_target",
    api: /action:\s*async \(\) => applyTarget\(target\)[\s\S]*job:\s*\(result\) => result\?\.response\?\.job\?\.job_id/,
    scope: /scope:\s*power/,
    result: /resultTarget:\s*power \|\| el\("serversState"\)/,
    message: /messageTarget:\s*el\("serversState"\)/,
    disable: /disable:\s*\[power\]/,
    pending: /pendingMessage:\s*"status\.applying"/,
    refresh: /confirmCurrentSubject\(result\.subjectId, \(\) => loadUserServerOverride\(\{ force: true \}\)[\s\S]*forceRefreshIpsAfterSwitch\(\)[\s\S]*loadServersBasic\(\{ skipIpRefresh: true \}\)/,
  },
  {
    name: "User mode save",
    body: bodyBetween(user, "async function saveUserMode", "async function switchUserMode"),
    id: "user.mode.save",
    api: /fetchApiV2\(`\/subjects\/\$\{encodeURIComponent\(subjectId\)\}\/mode`[\s\S]*method:\s*"POST"[\s\S]*actor_scope:\s*"user"[\s\S]*run_now:\s*false/,
    scope: /scope:\s*scopeNode/,
    result: /resultTarget:\s*scopeNode/,
    message: /messageTarget:\s*el\("routingState"\)/,
    disable: /disable:\s*controls/,
    pending: /pendingMessage:\s*"status\.saving"/,
    refresh: /job:\s*\(action\) => action\?\.job\?\.job_id[\s\S]*confirm:\s*\(action, job\) => confirmUserRouting\(subjectId, action, job, "USER_OVERRIDE", safe\)/,
  },
  {
    name: "User mode reset to global",
    body: bodyBetween(user, "async function resetUserModeToGlobal", "async function refreshRuntimeOnReturn"),
    id: "user.mode.reset_global",
    api: /fetchApiV2\(\s*`\/subjects\/\$\{encodeURIComponent\(subjectId\)\}\/mode\?requested_by=ui&run_now=false`[\s\S]*method:\s*"DELETE"/,
    scope: /scope:\s*scopeNode/,
    result: /resultTarget:\s*scopeNode/,
    message: /messageTarget:\s*el\("routingState"\)/,
    disable: /disable:\s*controls/,
    pending: /pendingMessage:\s*"user\.mode\.returning_global"/,
    refresh: /job:\s*\(action\) => action\?\.job\?\.job_id[\s\S]*confirmUserRouting\(subjectId, action, job, "GLOBAL"\)[\s\S]*loadClientExternalIpPair/,
  },
].forEach((action) => {
  assertMigratedAction(action);
  assert.match(action.body, action.result, `${action.name} should use an explicit result target.`);
  assert.match(action.body, action.message, `${action.name} should use a visible message target.`);
  assert.match(action.body, action.refresh, `${action.name} should keep its refresh/apply confirmation path.`);
  assert.doesNotMatch(action.body, /scope:\s*el\("user-top"\)|scope:\s*document\.querySelector\("#user-top|user-hero|page container/, `${action.name} should not use a broad User scope.`);
});

assert.match(
  bodyBetween(user, "async function saveUserMode", "async function switchUserMode"),
  /requireCurrentSubject\(subjectId\);[\s\S]*catch \(e\) \{[\s\S]*setText\("routingState", t\("status\.error_prefix", \{ message: actionMessage\(e\) \}\)\);[\s\S]*return;/,
  "User mode save should show a visible missing-subject error before returning.",
);
assert.match(
  bodyBetween(user, "async function onPowerClick", "async function loadRouting"),
  /if \(!target \|\| target === "__empty__"[\s\S]*setText\("serversState", t\("status\.error_prefix", \{ message: t\("user\.error\.no_available_server"\) \}\)\);[\s\S]*powerApplyInFlight = false;[\s\S]*return;/,
  "User power apply should show a visible missing-server error before returning.",
);
assert.match(
  bodyBetween(user, "async function applyTarget", "async function forceRefreshIpsAfterSwitch"),
  /await loadCurrentWhoami\(\);[\s\S]*requireCurrentSubject\(subjectId\);/,
  "User server apply should surface missing subject through ActionManager failure handling.",
);

test("User identity rejects stale replies and does not reuse a prior subject on errors or null", async () => {
  const replies = [];
  const writes = [];
  const forceOptions = [];
  let cachedWhileForcing;
  const getWhoami = ({ force }) => {
    forceOptions.push(force);
    if (!force && cachedWhileForcing) return Promise.resolve(cachedWhileForcing);
    return replies.shift()();
  };
  const part = bodyBetween(user, "async function loadCurrentWhoami", "function subjectRoutingOf");
  assert.match(bodyBetween(user, "async function loadServersBasic", "async function loadServersWithPing"),
    /loadUserServerOverride\(\{ revalidateIdentity: options\.revalidateIdentity === true \}\)/);
  assert.deepStrictEqual([...user.matchAll(/bindAccordionAction\("(\w+ReloadBtn)", \(\) => \{\s*loadServersBasic\(\{ revalidateIdentity: true \}\)/g)]
    .map(([, id]) => id), ["vpnAutoReloadBtn", "allServersReloadBtn"]);
  const apply = bodyBetween(user, "async function applyTarget", "async function forceRefreshIpsAfterSwitch");
  const identity = vm.runInNewContext(`
    let whoamiReadId = 0, acceptedWhoamiReadId = 0, failedAuthoritativeWhoamiReadId = 0, pendingForcedWhoami = null;
    let currentSubjectId = "", currentClientIp = "", currentAdminMode = "GLOBAL", currentUserMode = "", currentUserModeSource = "";
    let currentSubjectServerId = null, userServerOverride = "VPN-AUTO";
    const syncSelectionStateFromOverride = () => {};
    const dataStore = { getWhoami };
    const t = (key) => key;
    const adminModeOf = () => "GLOBAL";
    const subjectRoutingOf = () => ({ mode: "", source: "" });
    const syncModeSegment = () => {};
    const setServerCurrentLabel = () => {};
    const isUserPowerLockedByAdmin = () => false;
    const fetchApiV2 = async (url, opts) => { writes.push([url, opts.method]); return {}; };
    const waitForAppliedState = async (load, predicate) => { await load(); return predicate(); };
    ${part}
    ${apply}
    ({ loadCurrentWhoami, loadWhoamiForOverride, applyTarget, confirmCurrentSubject, current: () => currentSubjectId });
  `, { getWhoami, writes });
  const subject = (id) => ({ whoami: { subject: id === null ? null : { subject_id: id } } });

  replies.push(() => Promise.resolve(subject("lan:A")));
  await identity.loadCurrentWhoami();
  assert.equal(identity.current(), "lan:A");
  replies.push(() => Promise.reject(new Error("temporary failure")), () => Promise.resolve({ whoami: {} }));
  await assert.rejects(identity.applyTarget("VPN-AUTO"), /temporary failure/);
  await assert.rejects(identity.applyTarget("VPN-AUTO"), /state\.apply_unconfirmed/);
  assert.equal(identity.current(), "lan:A"); // Last known only, not an action target.
  replies.push(() => Promise.resolve(subject(null)));
  await assert.rejects(identity.applyTarget("VPN-AUTO"), /user\.error\.device_not_detected/);
  assert.equal(identity.current(), "");

  let release;
  replies.push(() => new Promise((resolve) => { release = resolve; }), () => Promise.resolve(subject(null)));
  const stale = identity.loadCurrentWhoami();
  await identity.loadCurrentWhoami();
  release(subject("lan:A"));
  await assert.rejects(stale, /state\.apply_unconfirmed/);
  assert.equal(identity.current(), "");
  assert.deepStrictEqual(writes, []);

  replies.push(() => Promise.resolve(subject("lan:A")));
  await identity.loadCurrentWhoami();
  const callsBeforeForce = forceOptions.length;
  let releaseForced;
  cachedWhileForcing = subject("lan:A"); // Fresh cache remains available until the forced reply.
  replies.push(() => new Promise((resolve) => { releaseForced = resolve; }));
  const forced = identity.loadCurrentWhoami({ force: true });
  const duringForce = identity.applyTarget("VPN-AUTO");
  assert.deepStrictEqual(forceOptions.slice(callsBeforeForce), [true]);
  const rejected = assert.rejects(duringForce, /user\.error\.device_not_detected/);
  cachedWhileForcing = null;
  releaseForced(subject(null));
  await forced;
  await rejected;
  assert.equal(identity.current(), "");
  assert.deepStrictEqual(writes, []);

  replies.push(() => Promise.resolve(subject("lan:A")), () => Promise.reject(new Error("refresh rejected")));
  await identity.loadWhoamiForOverride({ revalidateIdentity: true });
  assert.equal(forceOptions.at(-1), false);
  cachedWhileForcing = subject("lan:A");
  await assert.rejects(identity.loadCurrentWhoami({ force: true }), /refresh rejected/);
  assert.equal(identity.current(), "lan:A"); // Preserve last-known identity but not action permission.
  const callsBeforeCache = forceOptions.length;
  await assert.rejects(identity.applyTarget("VPN-AUTO"), /state\.apply_unconfirmed/);
  assert.deepStrictEqual(forceOptions.slice(callsBeforeCache), [false]);
  assert.deepStrictEqual(writes, []);

  replies.push(() => Promise.resolve(subject(null)));
  await identity.loadWhoamiForOverride({ revalidateIdentity: true });
  assert.equal(forceOptions.at(-1), true);
  assert.equal(identity.current(), "");
  assert.deepStrictEqual(writes, []);
  replies.push(() => Promise.reject(new Error("refresh rejected")), () => Promise.resolve(subject("lan:B")));
  await assert.rejects(identity.loadCurrentWhoami({ force: true }), /refresh rejected/);
  await identity.loadWhoamiForOverride({ revalidateIdentity: true });
  assert.equal(forceOptions.at(-1), true);
  cachedWhileForcing = subject("lan:B");
  const result = await identity.applyTarget("VPN-AUTO");
  assert.equal(result.subjectId, "lan:B");
  assert.equal(writes.length, 1);
  assert.equal(writes[0][0], "/subjects/lan%3AB/server-override");
  assert.equal(writes[0][1], "DELETE");
  await assert.rejects(
    identity.confirmCurrentSubject("lan:B", async () => ({ subject_id: "lan:A" }), () => true),
    /state\.apply_unconfirmed/,
  );
});

async function userRoutingFixture(subject, override = null) {
  const handlers = new Map();
  const app = { subject, override, writes: [], reads: [], errors: [], probes: 0 };
  const node = mode => ({
    dataset: { mode }, classList: { items: new Set(),
      contains(key) { return this.items.has(key); }, remove(...keys) { keys.forEach(key => this.items.delete(key)); },
      add(key) { this.items.add(key); }, toggle(key, on) { if (on) this.add(key); else this.remove(key); },
    },
    setAttribute() {}, addEventListener(type, fn) { this[type] = fn; },
  });
  const nodes = Object.fromEntries(["globalMode", "modeSeg", "routingState", "serversState", "userStatus", "userStatusState",
    "userStatusMode", "userStatusSource", "serverCurrentName", "userCurrentProvenance"].map(id => [id, node()]));
  for (const [suffix, mode] of [["Direct", "DIRECT"], ["Selective", "SELECTIVE"], ["Tunnel", "VPN"], ["Global", "GLOBAL"]]) {
    nodes[`mode${suffix}Btn`] = node(mode);
  }
  const document = { documentElement: { dataset: { view: "user" } }, getElementById: id => nodes[id],
    querySelector: () => null, addEventListener(type, fn) { handlers.set(type, fn); } };
  const router = { global_mode: "DIRECT", routing_apply_state: "clean", current_server_name: "Old VPN" };
  const window = {
    addEventListener(type, fn) { if (type === "focus") app.focus = fn; },
    FwrouterI18n: { t: key => key },
    FwrouterLabels: { safeHumanServerLabel: value => value || "routing.server_name_unavailable" },
    FwrouterUserServers: { parseCurrentServerName: value => ({ full: value }), renderCurrentServerTitle: parsed => parsed.full,
      preloadCurrentServerFlag() {} },
    FwrouterIpCheck: { async loadClientExternalIpPair() { app.probes++; } },
    FwrouterDataStore: {
      async getWhoami({ force }) {
        app.reads.push(force);
        if (force && Object.hasOwn(app, "next")) app.subject = app.next;
        return { whoami: { subject: app.subject } };
      },
      async getRouterSummary() { return { router }; },
      async getServers() { return { servers: [
        { server_id: "vpn-a", server_name: "Old VPN" }, { server_id: "vpn-b", server_name: "New fixed VPN" },
      ] }; },
      invalidate() {},
    },
    FwrouterUI: {
      clearDynamicStatus() {}, setDynamicStatus() {}, actionMessage: error => error.message,
      async fetchApiV2(url, opts) {
        if (url.endsWith("/server-override")) {
          const result = { server_override: app.override };
          await app.beforeOverrideRead?.();
          return result;
        }
        app.writes.push([url, opts.method]);
        return app.missingJob ? {} : { job: { job_id: "r1" } };
      },
      async waitForAppliedState(load, applied) {
        await load();
        if (!applied()) throw new Error("state.apply_unconfirmed");
      },
      subscribeVisibleRouterSummary(fn) { app.summary = fn; },
      renderCurrentAutoProvenance() {},
    },
    FwrouterUIAction: { async runAction(options) {
      try {
        const action = await options.action();
        if (app.jobError) throw new Error(app.jobError);
        const id = options.job(action);
        await options.confirm(action, id && { job_id: id, status: "success" });
        await options.refresh();
        return { state: "SUCCESS" };
      } catch (error) {
        app.errors.push(error.message);
        throw error;
      }
    } },
  };
  vm.runInNewContext(user, { document, window });
  handlers.get("fwrouter:view")({ detail: { view: "user" } });
  await new Promise(resolve => setImmediate(resolve));
  return Object.assign(app, { nodes, router, click: suffix => nodes[`mode${suffix}Btn`].click(),
    active: suffix => nodes[`mode${suffix}Btn`].classList.contains("is-active") });
}

const inheritedMode = (mode = "direct") => ({
  subject_id: "lan:A", desired_mode: "global", applied_mode: "global", apply_state: "clean",
  effective_state: { effective_mode: mode, mode_source: "global", user_override: null, server_override: null,
    global_routing: { desired_mode: mode, applied_mode: mode, apply_state: "clean" },
    scoped_runtime: { subject_id: "lan:A", dataplane_path: mode, status: mode === "direct" ? "not_applicable" : "applied",
      applied: mode !== "direct" } },
});
const scopedMode = (mode) => ({
  ...inheritedMode(mode), effective_state: { ...inheritedMode(mode).effective_state, mode_source: "user_override",
    user_override: { subject_id: "lan:A", override_mode: mode } },
});
const subjectWithFixedServer = (subject, override) => ({
  ...subject, effective_state: { ...subject.effective_state, server_override: override,
    selected_server_source: "subject_override", selected_server_id: override.selected_server_id },
});
const emergencyDirect = (override) => ({
  ...scopedMode("vpn"), effective_state: { ...scopedMode("vpn").effective_state, server_override: override,
    effective_mode: "direct", mode_source: "emergency_direct", dataplane_path: "direct" },
});

test("Legacy User keeps observed mode on denied Apply and confirms a clean override with raw GLOBAL", async () => {
  const app = await userRoutingFixture(inheritedMode());
  assert.ok(app.active("Global") && !app.active("Tunnel"));
  const probes = app.probes;
  app.jobError = "denied";
  await app.click("Tunnel");
  assert.ok(app.active("Global") && !app.active("Tunnel"));
  assert.strictEqual(app.nodes.userStatusMode.textContent, "mode.direct");
  assert.strictEqual(app.probes, probes);
  assert.deepStrictEqual(app.errors, ["denied"]);
  app.jobError = "";
  app.next = scopedMode("vpn");
  await app.click("Tunnel");
  assert.strictEqual(app.reads.at(-1), true);
  assert.ok(app.active("Tunnel") && !app.active("Global"));
  assert.strictEqual(app.nodes.userStatusMode.textContent, "VPN");
  app.next = inheritedMode();
  await app.click("Global");
  assert.ok(app.active("Global") && !app.active("Tunnel"));
  assert.deepStrictEqual(app.writes, [
    ["/subjects/lan%3AA/mode", "POST"], ["/subjects/lan%3AA/mode", "POST"],
    ["/subjects/lan%3AA/mode?requested_by=ui&run_now=false", "DELETE"],
  ]);
  assert.deepStrictEqual(app.errors, ["denied"]);
});

test("Legacy User does not confirm a requested mode from pending, failed, absent or another subject", async () => {
  const target = scopedMode("selective");
  for (const next of [
    { ...target, apply_state: "pending" }, { ...target, apply_state: "failed" },
    { ...target, applied_mode: null },
    { ...target, effective_state: { ...target.effective_state, effective_mode: null } },
    { ...target, effective_state: { ...target.effective_state, effective_mode: "unknown" } },
    { ...inheritedMode(), subject_id: "lan:B" }, null,
  ]) {
    const app = await userRoutingFixture(inheritedMode());
    app.next = next;
    await app.click("Selective");
    assert.deepStrictEqual(app.errors, ["state.apply_unconfirmed"]);
    assert.ok(!app.active("Selective"));
    app.summary({ ...app.router, global_mode: "SELECTIVE" });
    assert.notStrictEqual(app.nodes.userStatusState.textContent, "user.status.active");
    assert.notStrictEqual(app.nodes.serverCurrentName.innerHTML, "Old VPN");
  }
  const noReceipt = await userRoutingFixture(inheritedMode());
  noReceipt.missingJob = true;
  await noReceipt.click("Tunnel");
  assert.deepStrictEqual(noReceipt.errors, ["state.apply_unconfirmed"]);
  assert.ok(!noReceipt.reads.includes(true));
});

test("Legacy User does not announce Global without readback or paint a stored VPN during emergency Direct", async () => {
  const global = inheritedMode("vpn");
  const stale = await userRoutingFixture(scopedMode("selective"));
  stale.next = { ...global, effective_state: { ...global.effective_state,
    global_routing: { desired_mode: "vpn", applied_mode: null, apply_state: "pending" } } };
  await stale.click("Global");
  assert.deepStrictEqual(stale.errors, ["state.apply_unconfirmed"]);
  assert.ok(!stale.active("Global"));
  assert.strictEqual(stale.nodes.userStatus.textContent, "ux.state.unknown.summary");

  const fixed = { subject_id: "lan:A", selected_server_id: "vpn-a", apply_state: "clean" };
  const app = await userRoutingFixture(subjectWithFixedServer(scopedMode("vpn"), fixed), fixed);
  assert.strictEqual(app.nodes.serverCurrentName.innerHTML, "Old VPN");
  // A matching persisted override does not confirm an Apply or reset during emergency Direct.
  app.next = emergencyDirect(fixed);
  await app.click("Tunnel");
  await app.click("Global");
  app.summary({ ...app.router, global_mode: "VPN" });
  assert.deepStrictEqual(app.errors, ["state.apply_unconfirmed", "state.apply_unconfirmed"]);
  assert.strictEqual(app.nodes.serverCurrentName.innerHTML, "DIRECT");
  assert.strictEqual(app.nodes.userStatus.textContent, "source.emergency_direct");
  assert.notStrictEqual(app.nodes.userStatusState.textContent, "user.status.active");
  assert.strictEqual(app.nodes.userCurrentProvenance.hidden, true);
  assert.ok(!app.active("Global") && !app.active("Tunnel") && !app.active("Direct"));

  app.next = subjectWithFixedServer(scopedMode("vpn"), fixed);
  await app.click("Tunnel");
  assert.ok(app.active("Tunnel"));
  assert.strictEqual(app.nodes.serverCurrentName.innerHTML, "Old VPN");
});

test("Legacy User cannot confirm a VPN/Selective route that whoami reports as not materialized", async () => {
  for (const [mode, suffix] of [["vpn", "Tunnel"], ["selective", "Selective"]]) {
    const target = scopedMode(mode);
    for (const runtime of [undefined, ...["pending_missing_vpn_runtime", "pending_unresolved_subject_match", "pending_core_bypass"]
      .map(status => ({ subject_id: "lan:A", dataplane_path: mode, applied: false, status })),
      { ...target.effective_state.scoped_runtime, subject_id: "lan:B" }]) {
      const app = await userRoutingFixture(inheritedMode());
      app.next = { ...target, effective_state: { ...target.effective_state, scoped_runtime: runtime } };
      await app.click(suffix);
      app.summary({ ...app.router, global_mode: mode.toUpperCase() });
      assert.deepStrictEqual(app.errors, ["state.apply_unconfirmed"]);
      assert.ok(!app.active(suffix));
      assert.strictEqual(app.nodes.userStatus.textContent, "ux.state.unknown.summary");
      assert.notStrictEqual(app.nodes.serverCurrentName.innerHTML, "Old VPN");
    }
  }
});

test("Legacy User can confirm an explicitly untracked Global path from clean global evidence", async () => {
  const app = await userRoutingFixture(scopedMode("selective"));
  const inherited = inheritedMode("vpn");
  app.next = { ...inherited, effective_state: { ...inherited.effective_state,
    scoped_runtime: { subject_id: "lan:A", dataplane_path: "vpn", tracked: false, status: "not_applicable", applied: false },
    runtime_enforcement: { supported_modes: { vpn: true } } } };
  await app.click("Global");
  assert.deepStrictEqual(app.errors, []);
  assert.ok(app.active("Global"));
});

test("Legacy User keeps fresh fixed binding over a stale same-subject override and router summary", async () => {
  const app = await userRoutingFixture(scopedMode("vpn"));
  assert.strictEqual(app.nodes.serverCurrentName.innerHTML, "Old VPN");
  const started = Promise.withResolvers(), late = Promise.withResolvers();
  app.beforeOverrideRead = () => { started.resolve(); return late.promise; };
  const focus = app.focus();
  try {
    await started.promise;
    const fixed = { subject_id: "lan:A", selected_server_id: "vpn-b", apply_state: "clean" };
    app.next = subjectWithFixedServer(scopedMode("vpn"), fixed);
    await app.click("Tunnel");
    assert.deepStrictEqual(app.errors, []);
    assert.strictEqual(app.nodes.serverCurrentName.innerHTML, "New fixed VPN");
    app.summary(app.router);
    assert.strictEqual(app.nodes.serverCurrentName.innerHTML, "New fixed VPN");
  } finally {
    late.resolve();
    await focus;
  }
  assert.strictEqual(app.nodes.serverCurrentName.innerHTML, "New fixed VPN");
});

assert.match(admin, /router\.current_server_id, router\.server_mode/);
assert.match(admin, /selectedAutolistServerKey === adminCurrentServerId/);

// actionMessage is a user-visible error formatter, not an alternate pending/action lifecycle.
assert.doesNotMatch(admin, /setPendingState|setPendingStateMany|setPendingScope|flashScopeResult|createPendingHelpers|pollJob/, "Admin should not import or call manual mutation lifecycle helpers.");
assert.doesNotMatch(user, /setPendingState|setPendingStateMany|setPendingScope|flashScopeResult|createPendingHelpers|pollJob/, "User should not import or call manual mutation lifecycle helpers.");

test("Admin shows only the confirmed Selective denial, for immediate and queued failures", async () => {
  assert.match(html, /<span id="adminSelectiveDenial" class="pill" role="status" hidden><\/span>/);
  function node(id, mode) {
    const attrs = new Map();
    return {
      id, dataset: { mode }, hidden: id === "adminSelectiveDenial", textContent: "", disabled: false,
      classList: { add() {}, remove() {}, toggle() {}, contains: name => name === "pill" },
      setAttribute: (key, value) => attrs.set(key, value), getAttribute: key => attrs.get(key),
      hasAttribute: key => attrs.has(key), removeAttribute: key => attrs.delete(key),
    };
  }
  const denial = node("adminSelectiveDenial"), scope = node("adminModeSeg");
  const nodes = [denial, scope, node("adminVpnState"), node("adminModeDirectBtn", "DIRECT"),
    node("adminModeSelectiveBtn", "SELECTIVE"), node("adminModeTunnelBtn", "VPN")];
  const document = {
    documentElement: { dataset: { locale: "ru" } }, addEventListener() {},
    getElementById: id => nodes.find(item => item.id === id) || null,
  };
  const window = { setTimeout() {}, clearTimeout() {}, FwrouterAdminDevices: {}, FwrouterAdminAutolist: {} };
  const calls = [], replies = [];
  const context = vm.createContext({
    window, document,
    async fetch(url, options = {}) {
      calls.push([options.method || "GET", url, options.body && JSON.parse(options.body)]);
      return Response.json(replies.shift());
    },
  });
  for (const file of ["fwrouter-i18n", "fwrouter-common", "fwrouter-labels", "fwrouter-ui-action"]) {
    vm.runInContext(fs.readFileSync(path.join(root, "static/js", file + ".js"), "utf8"), context);
  }
  // Expose the real save without starting unrelated Admin inventory reads.
  vm.runInContext(admin.replace(/\}\)\(\);\s*$/, "window.saveMode = saveAdminGlobalMode;\n})();"), context);
  const run = window.FwrouterUIAction.runAction;
  let failure;
  window.FwrouterUIAction.runAction = async options => {
    try { return await run(options); }
    catch (error) { failure = error; throw error; }
  };

  const code = "SELECTIVE_ENFORCEMENT_NOT_READY";
  const message = "Selective routing is blocked because dnsmasq readiness for domain rules is unconfirmed.";
  const job = { job_id: "mode-1", job_type: "apply_mutation" };
  function assertClear() {
    assert.strictEqual(denial.hidden, true);
    assert.strictEqual(denial.textContent, "");
    assert.ok(!("dynamicStatusKey" in denial.dataset) && !("dynamicStatusParams" in denial.dataset));
  }
  async function save(mode, error, queued = false) {
    const expected = [["POST", "/api/v2/routing/global", { mode, requested_by: "ui", run_now: false }]];
    if (queued) {
      replies.push({ ok: true, data: { status: "queued", job: { ...job, status: "queued" } } });
      expected.push(["GET", "/api/v2/jobs/mode-1", undefined]);
    }
    const status = error ? "failed" : "success";
    const data = { job: { ...job, status }, status, error };
    replies.push(queued ? { ok: true, data } : { ok: false, data, error });
    if (!error) {
      replies.push({ ok: true, data: { router: { global_mode: mode } } });
      expected.push(["GET", "/api/v2/ui/router-summary", undefined]);
    }
    failure = null;
    const saving = window.saveMode(mode.toUpperCase());
    assertClear();
    await saving;
    assert.deepStrictEqual(calls.splice(0), expected);
    assert.strictEqual(replies.length, 0);
    assert.strictEqual(scope.dataset.actionState, error ? "FAILED" : "SUCCESS");
    // The Admin catch consumes action failures; do not mistake a fixture error for a denial.
    if (error) {
      assert.strictEqual(failure?.code, queued ? error.code : error.code.trim());
      assert.strictEqual(failure.actionState, "FAILED");
    } else assert.strictEqual(failure, null);
  }

  for (const [locale, dns, neutral] of [
    ["ru", "Не удалось включить Selective: готовность dnsmasq для доменных правил не подтверждена.",
      "Не удалось включить Selective: не все условия выполнены."],
    ["en", "Could not enable Selective: dnsmasq readiness for domain rules is unconfirmed.",
      "Could not enable Selective: not all requirements are met."],
  ]) {
    document.documentElement.dataset.locale = locale;
    for (const queued of [false, true]) {
      await save("selective", { code, message }, queued);
      assert.strictEqual(denial.hidden, false);
      assert.strictEqual(denial.textContent, dns);
      assert.strictEqual(denial.dataset.dynamicStatusParams, "{}");
      const older = "Selective enforcement is not ready because the effective rules artifact or owned-table foundation is missing.";
      for (const text of [older, message + " ", "private backend detail", [message]]) {
        await save("selective", { code, message: text }, queued);
        assert.strictEqual(denial.hidden, false);
        assert.strictEqual(denial.textContent, neutral);
        assert.strictEqual(denial.dataset.dynamicStatusParams, "{}");
      }
    }
    // The common HTTP formatter trims codes; a non-exact raw pair is still not DNS evidence.
    await save("selective", { code: code + " ", message });
    assert.strictEqual(denial.textContent, neutral);
    await save("direct", { code, message });
    assertClear();
    await save("selective", { code: "OTHER_DENIAL", message });
    assertClear();
    await save("selective", { code, message }, true);
    assert.strictEqual(denial.textContent, dns);
    await save("direct", null, true);
    assertClear();
  }
});

// Exercise the real Admin renderer, delegated DOM events and ActionManager with synthetic inventory.
async function deviceEditor(fields = {}, neighbor) {
  const id = fields.subject_id || "lan:1";
  const item = { subject_id: id, inventory_role: "lan_client", is_active: true, alias: null,
    display_name: "Laptop", committed_desired_mode: "DISABLED", effective_mode: "DIRECT", ...fields };
  const app = { writes: [], jobs: [], invalidated: [], reloads: 0 };
  app.items = neighbor ? [item, { ...item, ...neighbor }] : [item];
  const editors = new Map();
  app.editor = (key) => editors.get(key);
  const listeners = {};
  const emit = (event, target) => listeners[event].forEach((fn) => fn({ target, detail: { view: "admin" } }));
  const tick = () => new Promise(setImmediate);
  const node = (selector, dataset = {}) => ({
    dataset, disabled: false, closest(s) { return selector === s ? this : null; },
    classList: { toggle() {}, add() {}, remove() {} }, setAttribute() {}, removeAttribute() {},
  });
  const state = node();
  function renderEditor(id, markup) {
    const editor = {};
    const initialValue = markup.match(/data-admin-alias-for="[^"]+" data-initial-value="([^"]*)"/)[1];
    editor.alias = node("input[data-admin-alias-for]", { adminAliasFor: id, initialValue });
    editor.alias.value = initialValue;
    const [, initialMode, flags, body] = markup.match(/<select [^>]+data-initial-value="([^"]*)"([^>]*)>([\s\S]*?)<\/select>/);
    const options = [...body.matchAll(/<option value="([^"]*)"([^>]*)>/g)].map(([, value, attrs]) =>
      ({ value, disabled: attrs.includes("disabled"), selected: attrs.includes("selected") }));
    let selected = options.find((option) => option.selected) || options[0];
    editor.mode = node("select[data-admin-device]", { adminDevice: id, initialValue: initialMode });
    Object.assign(editor.mode, { options, disabled: flags.includes("disabled") });
    Object.defineProperties(editor.mode, {
      value: { get: () => selected?.value || "", set: (value) => { selected = options.find((o) => o.value === value); } },
      selectedOptions: { get: () => selected ? [selected] : [], set: ([option]) => { selected = option; } },
    });
    editor.button = node("button[data-admin-save-device]", { adminSaveDevice: id });
    editor.button.disabled = true;
    editor.row = node();
    editor.row.querySelector = (s) => ({
      [`[data-admin-alias-for="${id}"]`]: editor.alias, [`[data-admin-device="${id}"]`]: editor.mode,
      [`[data-admin-save-device="${id}"]`]: editor.button,
    })[s];
    editors.set(id, editor);
  }
  for (const key of ["row", "alias", "mode", "button"]) {
    Object.defineProperty(app, key, {
      get: () => editors.get(id)?.[key], set: (value) => { editors.get(id)[key] = value; },
    });
  }
  const wrap = {
    set innerHTML(markup) {
      editors.clear();
      for (const [, key, body] of markup.matchAll(/data-admin-device-row="([^"]+)"([\s\S]*?)(?=data-admin-device-row="|$)/g)) {
        renderEditor(key, body);
      }
    },
  };
  const document = {
    documentElement: { dataset: { view: "admin" } },
    addEventListener(event, fn) { (listeners[event] ||= []).push(fn); },
    getElementById: (key) => ({ adminDevicesWrap: wrap, adminDevicesState: state })[key],
    querySelector: (s) => editors.get(s.match(/^\[data-admin-device-row="([^"]+)"\]$/)?.[1])?.row || null,
  };
  const window = {
    addEventListener(event, fn) { if (event === "focus") app.focus = fn; },
    setTimeout() {}, clearTimeout() {}, FwrouterAdminAutolist: {},
    FwrouterDataStore: {
      getServers: async () => ({ servers: [] }), getRouterSummary: async () => ({}),
      getSettingsWorkspace: async () => ({}), getSettingsDisplay: async () => ({ display_settings: app.display }),
      invalidate: (keys) => app.invalidated.push(...keys),
      async getSettingsInventory({ role, force }) {
        if (role !== "lan_client") return { items: [] };
        const items = app.items.map((row) => ({ ...row }));
        if (force) {
          app.reloads++;
          if (app.fail === "reload") throw new Error("read failed");
          Object.assign(items[0], app.readback);
          if (app.fail === "duplicate") items.push(items[0]);
        }
        return { items: app.readInventory ? await app.readInventory(items) : items };
      },
    },
    FwrouterUI: {
      escapeHtml: String, actionMessage: String, setText() {}, clearDynamicStatus() {}, renderCurrentAutoProvenance() {},
      async fetchApiV2(url, { method, body }) {
        const data = JSON.parse(body);
        app.writes.push([method, url, data]);
        const item = app.items.find((row) => encodeURIComponent(row.subject_id) === url.split("/")[2]);
        const editor = editors.get(item.subject_id);
        assert.ok(editor.button.disabled && editor.alias.disabled, "snapshot submitted while pending");
        if (app.fail === method) throw Object.assign(new Error("write failed"), {
          payload: { ok: false, data: { status: "conflict" }, error: { code: "JOB_CONFLICT" } },
        });
        if (method === "PATCH") {
          if (app.aliasError) throw Object.assign(new Error("rename rejected"), { code: app.aliasError });
          item.alias = data.alias;
          item.display_name = item.alias || "Laptop";
          if (app.fail === "lost") throw new Error("response lost");
          return { subject: { ...item, subject_role: item.inventory_role,
            detail: { mac_address: item.mac_address }, ...app.ack } };
        }
        if (app.fail !== "job") item.committed_desired_mode = data.mode.toUpperCase();
        return { job: { job_id: "job-1" } };
      },
      async pollJob(job) {
        app.jobs.push(job);
        if (app.fail === "job") throw Object.assign(new Error("job failed"), { job: { job_id: job, status: "failed" } });
        if (app.fail === "timeout") throw Object.assign(new Error("unknown outcome"), { code: "ACTION_TIMEOUT" });
      },
      async waitForAppliedState(load, applied) {
        await load();
        if (app.recheck && !applied()) await load();
        if (!applied()) throw new Error("state.apply_unconfirmed");
      },
    },
  };
  const context = vm.createContext({ window, document, CSS: { escape: String } });
  for (const file of ["fwrouter-labels", "fwrouter-admin-devices", "fwrouter-ui-action"]) {
    vm.runInContext(fs.readFileSync(path.join(root, `static/js/${file}.js`), "utf8"), context);
  }
  vm.runInContext(admin, context);
  emit("fwrouter:view");
  await tick();
  app.rename = (value, editor = app) => { editor.alias.value = value; emit("input", editor.alias); };
  app.changeMode = (option, editor = app) => {
    editor.mode.value = option.value;
    editor.mode.selectedOptions = [option];
    emit("change", editor.mode);
  };
  app.select = (value, editor = app) => {
    const option = editor.mode.options.find((item) => item.value === value);
    assert.ok(!editor.mode.disabled && option && !option.disabled, `${value} must be selectable`);
    app.changeMode(option, editor);
  };
  app.actionState = async () => { await tick(); return state.dataset.actionState; };
  app.save = (editor = app) => { emit("click", editor.button); return app.actionState(); };
  return app;
}

const rename = ["PATCH", "/subjects/lan%3A1/alias", { alias: "Desk" }];
const switchMode = ["POST", "/subjects/lan%3A1/mode", { mode: "vpn", actor_scope: "admin", requested_by: "ui", run_now: false }];

test("Admin preserves disabled intent across rename, clear and an untouched control", async () => {
  const app = await deviceEditor();
  assert.strictEqual(app.mode.value, "DISABLED");
  assert.ok(app.button.disabled);
  await app.save();
  assert.deepStrictEqual(app.writes, []);
  app.mode.value = "GLOBAL"; // A browser default is not an edit.
  app.rename(" Desk ");
  assert.strictEqual(await app.save(), "SUCCESS");
  app.rename("");
  assert.strictEqual(await app.save(), "SUCCESS");
  assert.strictEqual(app.alias.value, "Laptop");
  assert.deepStrictEqual(app.writes, [rename, ["PATCH", rename[1], { alias: null }]]);
  assert.deepStrictEqual(app.jobs, []);
  assert.strictEqual(app.reloads, 2);
});

const guardedLan = {
  subject_id: "lan:02-00-00-00-00-01", mac_address: "02:00:00:00:00:01",
  implementation_kind: "lan", supports_expected_alias: true,
};
const guardedPatch = (expected_alias, alias) =>
  ["PATCH", "/subjects/lan%3A02-00-00-00-00-01/alias", { alias, expected_alias }];

test("Admin compares the exact nullable LAN alias, not a trimmed name or display fallback", async () => {
  for (const original of [null, "  Office  "]) {
    const app = await deviceEditor({ ...guardedLan, alias: original, display_name: original || "Laptop" });
    app.rename(" Desk ");
    assert.strictEqual(await app.save(), "SUCCESS");
    app.rename("");
    assert.strictEqual(await app.save(), "SUCCESS");
    assert.deepStrictEqual(app.writes, [guardedPatch(original, "Desk"), guardedPatch("Desk", null)]);
    assert.strictEqual(app.reloads, 2);
  }
  const old = await deviceEditor({ supports_expected_alias: false });
  old.rename("Desk");
  assert.strictEqual(await old.save(), "SUCCESS");
  assert.deepStrictEqual(old.writes, [rename]);
});

test("Admin never falls back to an unguarded write or submits a mode after alias rejection", async () => {
  for (const code of ["SUBJECT_ALIAS_CONFLICT", "SUBJECT_ALIAS_UNSUPPORTED", "SUBJECT_NOT_FOUND", "lost"]) {
    const app = await deviceEditor(guardedLan);
    if (code === "lost") app.fail = code;
    else app.aliasError = code;
    app.rename("Desk");
    app.select("VPN");
    assert.strictEqual(await app.save(), "FAILED");
    assert.deepStrictEqual(app.writes, [guardedPatch(null, "Desk")]);
    assert.strictEqual(app.alias.value, "Desk");
    assert.strictEqual(app.mode.value, "VPN");
    assert.strictEqual(app.reloads, 0);
  }
  for (const alias of [undefined, 42]) {
    const app = await deviceEditor({ ...guardedLan, alias });
    app.rename("Desk");
    app.select("VPN");
    assert.strictEqual(await app.save(), "FAILED");
    assert.deepStrictEqual(app.writes, []);
  }
});

test("Admin advances the protected baseline before an independent mode failure", async () => {
  const app = await deviceEditor(guardedLan);
  app.rename("Desk");
  app.select("VPN");
  app.fail = "POST";
  assert.strictEqual(await app.save(), "FAILED");
  assert.strictEqual(app.mode.value, "DISABLED");
  assert.ok(app.button.disabled);
  app.fail = null;
  app.rename("Office");
  assert.strictEqual(await app.save(), "SUCCESS");
  assert.deepStrictEqual(app.writes, [guardedPatch(null, "Desk"),
    ["POST", "/subjects/lan%3A02-00-00-00-00-01/mode", switchMode[2]], guardedPatch("Desk", "Office")]);
});

test("Admin confirms the same protected LAN identity in the reply and fresh inventory", async () => {
  const app = await deviceEditor(guardedLan);
  app.ack = { detail: { mac_address: "changed" } };
  app.rename("Desk");
  app.select("VPN");
  assert.strictEqual(await app.save(), "TIMEOUT");
  assert.deepStrictEqual(app.writes, [guardedPatch(null, "Desk")]);
  for (const readback of [{ mac_address: "changed" }, { supports_expected_alias: undefined },
    { inventory_role: "host_runtime" }, { alias: " Desk " }]) {
    const other = await deviceEditor(guardedLan);
    other.readback = readback;
    other.rename("Desk");
    assert.strictEqual(await other.save(), "TIMEOUT");
    assert.deepStrictEqual(other.writes, [guardedPatch(null, "Desk")]);
  }
});

test("Admin can cancel a change from DISABLED before saving or after a failed mode request", async () => {
  for (const failure of [null, "POST", "job"]) {
    const app = await deviceEditor();
    app.select("VPN");
    assert.ok(!app.button.disabled);
    if (failure) {
      app.fail = failure;
      assert.strictEqual(await app.save(), "FAILED");
      assert.strictEqual(app.mode.value, "DISABLED");
      assert.ok(app.button.disabled);
      app.fail = null;
    }
    const attempts = failure ? [switchMode] : [];
    app.select("DISABLED");
    assert.ok(app.button.disabled);
    await app.save();
    assert.deepStrictEqual(app.writes, attempts);
    app.rename("Desk");
    assert.strictEqual(await app.save(), "SUCCESS");
    assert.deepStrictEqual(app.writes, [...attempts, rename]);
    assert.deepStrictEqual(app.jobs, failure === "job" ? ["job-1"] : []);
    assert.strictEqual(app.mode.value, "DISABLED");
  }
});

test("Admin submits only an explicit permitted mode, never the displayed fallback name", async () => {
  const app = await deviceEditor({ committed_desired_mode: "DIRECT", supported_admin_modes: ["direct", "vpn"] });
  // Programmatic changes can inject options that LiquidSelect would not offer.
  for (const value of ["GLOBAL", "DISABLED", "", "UNKNOWN", "VPN"]) {
    app.changeMode({ value, disabled: value === "VPN" });
    assert.ok(app.button.disabled);
    await app.save();
    assert.deepStrictEqual(app.writes, []);
  }
  for (const value of ["VPN", "DIRECT"]) {
    app.select(value);
    assert.strictEqual(app.button.disabled, value !== "VPN");
  }
  await app.save();
  assert.deepStrictEqual(app.writes, []);
  app.select("VPN");
  assert.strictEqual(await app.save(), "SUCCESS");
  assert.deepStrictEqual(app.writes, [switchMode]);
  assert.deepStrictEqual(app.jobs, ["job-1"]);
  const unknown = await deviceEditor({ committed_desired_mode: undefined });
  assert.ok(unknown.mode.disabled);
  unknown.mode = null;
  unknown.rename("Desk");
  assert.strictEqual(await unknown.save(), "SUCCESS");
  assert.deepStrictEqual(unknown.writes, [rename]);
});

test("Admin retries a rejected mode only after explicit selection, without replaying a saved alias", async () => {
  for (const failure of ["PATCH", "POST", "job"]) {
    const app = await deviceEditor();
    app.rename("Desk");
    app.select("VPN");
    app.fail = failure;
    assert.strictEqual(await app.save(), "FAILED");
    assert.deepStrictEqual(app.writes, failure === "PATCH" ? [rename] : [rename, switchMode]);
    if (failure !== "PATCH") assert.ok(app.invalidated.includes("settingsInventory"));
    app.fail = null;
    if (failure === "PATCH") {
      assert.strictEqual(app.mode.value, "VPN");
    } else {
      assert.strictEqual(app.mode.value, "DISABLED");
      assert.ok(app.button.disabled);
      await app.save();
      assert.deepStrictEqual(app.writes, [rename, switchMode]);
      app.select("VPN");
    }
    assert.strictEqual(await app.save(), "SUCCESS");
    assert.deepStrictEqual(app.writes.slice(-2), failure === "PATCH" ? [rename, switchMode] : [switchMode, switchMode]);
  }
});

test("Admin keeps the selected mode if a job outcome is unknown", async () => {
  const app = await deviceEditor();
  app.select("VPN");
  app.fail = "timeout";
  assert.strictEqual(await app.save(), "TIMEOUT");
  assert.strictEqual(app.mode.value, "VPN");
  assert.deepStrictEqual(app.writes, [switchMode]);
});

test("Admin cannot confirm from stale state, ambiguous identity or a display fallback", async () => {
  for (const fail of ["reload", "duplicate", "missing alias", "wrong subject"]) {
    const app = await deviceEditor({ alias: "Desk", display_name: "Desk" });
    app.fail = fail;
    if (fail === "missing alias") app.readback = { alias: undefined };
    if (fail === "wrong subject") app.readback = { subject_id: "other" };
    app.rename("");
    assert.strictEqual(await app.save(), "TIMEOUT");
  }
  const app = await deviceEditor();
  app.select("VPN");
  app.readback = { committed_desired_mode: undefined, effective_mode: "VPN" };
  assert.strictEqual(await app.save(), "TIMEOUT");

  for (const [committedMode, expected] of [
    [undefined, "TIMEOUT"], [null, "TIMEOUT"], ["GLOBAL", "SUCCESS"],
  ]) {
    const attempt = await deviceEditor({ supported_admin_modes: ["global", "disabled"] });
    attempt.select("GLOBAL");
    attempt.readInventory = ([item]) => {
      const current = {
        ...item, desired_mode: "GLOBAL", recorded_applied_mode: "DIRECT", apply_state: "pending",
      };
      if (committedMode === undefined) delete current.committed_desired_mode;
      else current.committed_desired_mode = committedMode;
      return [current];
    };
    assert.strictEqual(await attempt.save(), expected, `committed mode: ${String(committedMode)}`);
    assert.deepStrictEqual(attempt.writes, [[
      switchMode[0], switchMode[1], { ...switchMode[2], mode: "global" },
    ]]);
    assert.deepStrictEqual(attempt.jobs, ["job-1"]);
  }
});

test("Admin preserves the latest neighbor edits during two reads confirming a different LAN save", async () => {
  const neighbor = { subject_id: "lan:02-00-00-00-00-02", mac_address: "02:00:00:00:00:02" };
  const app = await deviceEditor(guardedLan, neighbor);
  const original = app.editor(neighbor.subject_id);
  app.rename("Draft", original);
  app.select("DIRECT", original);
  app.select("VPN");
  app.recheck = true;
  let finishRead;
  app.readInventory = ([a, b]) => {
    if (app.reloads === 1) return [{ ...a, committed_desired_mode: "DISABLED" }, { ...b, display_name: "First" }];
    return new Promise((resolve) => {
      finishRead = () => resolve([a, { ...b, display_name: "Second", effective_mode: "GLOBAL" }]);
    });
  };
  assert.strictEqual(await app.save(), "RUNNING");
  assert.strictEqual(app.reloads, 2);
  assert.strictEqual(app.mode.value, "DISABLED");
  assert.ok(app.button.disabled);
  const first = app.editor(neighbor.subject_id);
  assert.notStrictEqual(first, original);
  assert.strictEqual(first.alias.value, "Draft");
  assert.strictEqual(first.alias.dataset.initialValue, "First");
  assert.strictEqual(first.mode.selectedOptions[0].value, "DIRECT");
  assert.ok(!first.button.disabled);
  app.rename(" Office ", first);
  app.select("VPN", first);
  finishRead();
  assert.strictEqual(await app.actionState(), "SUCCESS");
  const second = app.editor(neighbor.subject_id);
  assert.notStrictEqual(second, first);
  assert.strictEqual(second.alias.value, " Office ");
  assert.strictEqual(second.alias.dataset.initialValue, "Second");
  assert.strictEqual(second.mode.dataset.initialValue, "DISABLED");
  assert.strictEqual(second.mode.selectedOptions[0].value, "VPN");
  assert.ok(!second.button.disabled);
  const saveA = ["POST", "/subjects/lan%3A02-00-00-00-00-01/mode", switchMode[2]];
  assert.deepStrictEqual(app.writes, [saveA]);
  app.readInventory = null;
  assert.strictEqual(await app.save(second), "SUCCESS");
  assert.deepStrictEqual(app.writes, [saveA,
    ["PATCH", "/subjects/lan%3A02-00-00-00-00-02/alias", { alias: "Office", expected_alias: null }],
    ["POST", "/subjects/lan%3A02-00-00-00-00-02/mode", switchMode[2]]]);
  assert.ok(app.editor(neighbor.subject_id).button.disabled);
});

test("Admin focus refresh revalidates the alias and committed mode independently", async () => {
  for (const change of [{ alias: "" }, { display_name: " Desk " }]) {
    const app = await deviceEditor(guardedLan);
    const before = app.row;
    app.rename("Desk");
    app.select("VPN");
    Object.assign(app.items[0], change);
    await app.focus();
    assert.notStrictEqual(app.row, before);
    assert.strictEqual(app.alias.dataset.editedValue, undefined);
    assert.strictEqual(app.alias.value, change.display_name || "Laptop");
    assert.strictEqual(app.mode.value, "VPN");
    assert.deepStrictEqual(app.writes, []);
    assert.strictEqual(await app.save(), "SUCCESS");
    assert.deepStrictEqual(app.writes, [["POST", "/subjects/lan%3A02-00-00-00-00-01/mode", switchMode[2]]]);
  }
  for (const change of [{ committed_desired_mode: "DIRECT" },
    { committed_desired_mode: undefined, desired_mode: "DISABLED" }, { supported_admin_modes: ["direct"] }]) {
    const app = await deviceEditor({ ...guardedLan, alias: "  Office  ", display_name: "Office" });
    app.rename("");
    app.select("VPN");
    Object.assign(app.items[0], change);
    await app.focus();
    assert.strictEqual(app.mode.value, change.committed_desired_mode || "DISABLED");
    assert.strictEqual(app.mode.dataset.editedValue, undefined);
    assert.strictEqual(app.alias.value, "");
    assert.ok(!app.button.disabled);
    assert.strictEqual(await app.save(), "SUCCESS");
    assert.deepStrictEqual(app.writes, [guardedPatch("  Office  ", null)]);
  }
});

test("Admin drops LAN drafts for hidden, ambiguous or no longer guarded rows", async () => {
  for (const change of [{ supports_expected_alias: false }, { is_active: false }, { mac_address: "changed" },
    { implementation_kind: "changed" }, { alias: undefined }, "duplicate", "hidden"]) {
    const app = await deviceEditor(guardedLan);
    const before = app.row;
    app.rename("Desk");
    app.select("VPN");
    app.display = { show_inactive: true };
    if (change === "duplicate") app.items.push({ ...app.items[0], inventory_role: "host_runtime" });
    else if (change === "hidden") app.display.hidden_subject_ids = [guardedLan.subject_id];
    else Object.assign(app.items[0], change);
    await app.focus();
    assert.notStrictEqual(app.row, before);
    assert.deepStrictEqual(app.writes, []);
    if (change === "hidden") assert.ok(!app.row);
    else {
      assert.strictEqual(app.alias.value, "Laptop");
      assert.strictEqual(app.mode.value, "DISABLED");
      assert.ok(app.button.disabled);
    }
  }
});

console.log("fwrouter admin/user UI action integration contract ok");
