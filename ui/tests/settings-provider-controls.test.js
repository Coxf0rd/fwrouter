const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const root = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
const settings = fs.readFileSync(path.join(root, "static/js/settings.js"), "utf8");
const i18nSource = fs.readFileSync(path.join(root, "static/js/fwrouter-i18n.js"), "utf8");

assert.match(html, /id="providerManagedControls"[^>]*hidden/);
assert.match(html, /id="vpnSubscriptionDeleteSource"/);
assert.match(settings, /function renderProviderManagedControls()[\s\S]*provider\.bindings[\s\S]*source_ref/);
const render = settings.match(/function renderProviderManagedControls\(\) \{[\s\S]*?\n  \}/)?.[0] || "";
assert.ok(render);
assert.doesNotMatch(render, /fetchApiV2|fetchJson|\/provider/,
  "Rendering provider state must not issue a provider request.");
assert.match(render, /data-provider-intent/);
assert.match(render, /binding\?\.configured === true/);
assert.match(render, /data-provider-key/);
assert.match(render, /data-provider-replace-key/);
assert.match(render, /data-provider-resource-id/);
assert.doesNotMatch(render, /data-provider-member|data-provider-action="switch"|data-provider-action="preferences"/);
assert.match(settings, /provider\/configuration/);
assert.match(settings, /action === "discover" \? "configs" : "configuration"/);
assert.match(settings, /data-provider-intent/);
assert.match(settings, /data-provider-action="enable"/);
assert.match(settings, /body:\s*JSON\.stringify\(payload\)/);
assert.match(settings, /renderProviderManagedControls\(\);[\s\S]*renderSubscriptionMeta\(\)/);

const listeners = [];
const sandbox = {
  window: { localStorage: { getItem: () => null, setItem: () => {} }, FwrouterUI: { translateBackendMessage: (value) => String(value || "") } },
  localStorage: { getItem: () => null, setItem: () => {} },
  document: {
    documentElement: { dataset: { locale: "ru" }, lang: "ru", style: { setProperty: () => {} } },
    addEventListener: (name, handler) => listeners.push([name, handler]),
    querySelectorAll: () => [],
  },
  CustomEvent: class CustomEvent {},
};
vm.runInNewContext(i18nSource, sandbox);
const i18n = sandbox.window.FwrouterI18n;
vm.runInNewContext(fs.readFileSync(path.join(root, "static/js/fwrouter-settings-events.js"), "utf8"), sandbox);
const journalEvents = sandbox.window.FwrouterSettingsEvents;
const expected = [
  ...["hysteria2", "vless", "vless_variant_2410", "trojan", "trojan_variant_2901", "shadowsocks2022", "wireguard", "amneziawg2"].map(value => `settings.provider.protocol_name.${value}`),
  "api_error.PROVIDER_PROTOCOL_EXTENDED_SETTINGS_UNSUPPORTED",
  "api_error.PROVIDER_PROTOCOL_PROFILE_UNSUPPORTED",
  "settings.provider.title",
  "settings.provider.intent",
  "settings.provider.allow_automatic_member_switch",
  "settings.provider.allow_automatic_member_switch_hint",
  "events.reason_code.provider_auto_switch_disabled",
  "events.code.subscription.provider_auto_switch_policy_changed",
  "settings.provider.provider",
  "settings.provider.api_key",
  "settings.provider.key_saved",
  "settings.provider.replace_key",
  "settings.provider.key_required",
  "settings.provider.resource_id",
  "settings.provider.discovered_config",
  "settings.provider.choose_config",
  "settings.provider.discover",
  "settings.provider.save_config",
  "settings.provider.invalid_resource_id",
  "settings.provider.configured",
  "settings.provider.configured_yes",
  "settings.provider.configured_no",
  "settings.provider.status",
  "settings.provider.apply",
  "settings.provider.configure_first",
  "settings.provider.intent_enabled_pending",
  "settings.provider.intent_disabled",
  "admin.provider.group",
  "admin.provider.location",
  "admin.provider.member",
  "admin.provider.current",
  "admin.provider.applied",
  "admin.provider.auto",
  "admin.provider.priority",
  "admin.provider.pending",
  "admin.provider.effective",
  "admin.provider.switch",
  "admin.provider.save_preferences",
  "admin.provider.success",
  "admin.provider.error",
  "settings.provider.evidence",
  "settings.provider.evidence.up",
  "settings.provider.evidence.down",
  "settings.provider.evidence.unavailable",
  "settings.provider.evidence.unknown",
  "settings.provider.outcome.saved",
  "settings.provider.outcome.source_deleted",
  "settings.provider.outcome.busy",
  "settings.provider.outcome.not_configured",
  "settings.provider.enable",
  "settings.provider.disable",
  "settings.provider.refresh",
  "settings.provider.protocol",
  "settings.provider.apply_protocol",
  "settings.provider.health.unknown",
  "settings.provider.no_latency",
  "settings.provider.switch",
  "settings.provider.auto",
  "settings.provider.priority",
  "settings.provider.invalid_priority",
  "settings.provider.emergency_direct",
  "settings.provider.observed",
  "settings.provider.runtime_applied",
  "settings.provider.last_outcome",
  "settings.provider.identity_unknown",
  "settings.provider.outcome.verified",
  "settings.provider.outcome.no_op",
  "settings.provider.outcome.partial",
  "settings.provider.outcome.unconfirmed",
  "settings.provider.outcome.deferred",
  "settings.provider.outcome.failed",
  "settings.provider.outcome.disabled",
  "settings.provider.outcome.pending",
  "settings.provider.outcome.no_candidate",
  "settings.provider.outcome.unknown",
];
for (const locale of ["ru", "en"]) {
  i18n.applyLocale(locale, { emit: false });
  for (const key of expected) {
    const value = i18n.t(key, { count: 3, value: 42 });
    assert.notStrictEqual(value, key, `${locale} is missing ${key}`);
  }
  const policyEvent = journalEvents.toTypedEvent({
    event_id: "provider-policy-1",
    event_class: "audit",
    event_code: "subscription.provider_auto_switch_policy_changed",
    event_type: "provider_auto_switch_policy_changed",
    reason_code: "provider_auto_switch_disabled",
    details: { reason_code: "provider_auto_switch_disabled" },
  }, "audit");
  assert.strictEqual(policyEvent.title, i18n.t("events.code.subscription.provider_auto_switch_policy_changed"));
  assert.strictEqual(policyEvent.reason, i18n.t("events.reason_code.provider_auto_switch_disabled"));
  assert.match(i18n.t("settings.provider.latency", { value: 42 }), /42/);
}

console.log("fwrouter provider controls and RU/EN localization contract ok");

// Execute the real renderer against distinct saved-source projections.
for (const locale of ["ru", "en"]) {
  i18n.applyLocale(locale, { emit: false });
  const nodes = {
    providerManagedControls: { dataset: {}, hidden: true },
    providerManagedBody: { innerHTML: "", replaceChildren() { this.innerHTML = ""; } },
    providerManagedState: { textContent: "" },
    vpnSubscriptionDeleteSource: { value: "source-a" },
  };
  const context = {
    el: (id) => nodes[id],
    setText: (id, value) => { nodes[id].textContent = value; },
    t: (key, values) => i18n.t(key, values),
    escapeHtml: (value) => String(value).replace(/&/g, "&amp;").replace(/</g, "&lt;"),
    formatTs: String,
    safeSubscriptionSourceLabel: (source) => source.label,
    providerOutcomeLabel: String,
    providerHealthLabel: String,
    vpnSubscriptionSources: [
      { source_ref: "source-a", label: "Subscription A" },
      { source_ref: "source-b", label: "Subscription B" },
      { source_ref: "source-c", label: "Subscription C" },
      { source_ref: "ordinary", label: "Ordinary" },
    ],
    settingsWorkspace: { subscription: { provider_managed: { bindings: [
      { source_ref: "source-a", binding_revision: 3, enabled: true, configured: true, allow_automatic_member_switch: true, provider_id: "test_provider", resource_id: 42, available_configs: [{ resource_id: 42, label: "Main" }, { resource_id: 43, label: "Backup" }], protocol: "hysteria2", supported_protocols: ["hysteria2"], provider_evidence: { status: "up" } },
      { source_ref: "source-b", enabled: false, configured: false },
      { source_ref: "source-c", enabled: true, configured: false, available_configs: [] },
    ] } } },
  };
  vm.createContext(context);
  vm.runInContext(render, context);
  context.renderProviderManagedControls();
  assert.strictEqual(nodes.providerManagedControls.dataset.sourceRef, "source-a");
  assert.match(nodes.providerManagedBody.innerHTML, /Subscription A/);
  assert.match(nodes.providerManagedBody.innerHTML, /data-provider-intent/);
  assert.match(nodes.providerManagedBody.innerHTML, /data-provider-auto-switch checked/);
  assert.match(nodes.providerManagedBody.innerHTML, /data-provider-action="enable"/);
  assert.match(nodes.providerManagedBody.innerHTML, /value="" data-provider-key/);
  assert.match(nodes.providerManagedBody.innerHTML, /data-provider-action="discover"/);
  assert.match(nodes.providerManagedBody.innerHTML, /value="42" data-provider-resource-id/);
  assert.match(nodes.providerManagedBody.innerHTML, /value="42" selected>Main/);
  assert.match(nodes.providerManagedBody.innerHTML, /value="43">Backup/);
  assert.doesNotMatch(nodes.providerManagedBody.innerHTML, /data-provider-action="switch"|data-provider-action="preferences"/);
  nodes.providerManagedState.textContent = "previous action";
  nodes.vpnSubscriptionDeleteSource.value = "source-b";
  nodes.providerManagedControls._providerConfigurations = [{ resource_id: 999, label: "Leaked" }];
  nodes.providerManagedControls.dataset.resourceId = "999";
  context.renderProviderManagedControls();
  assert.strictEqual(nodes.providerManagedState.textContent, "");
  assert.strictEqual(nodes.providerManagedControls.dataset.sourceRef, "source-b");
  assert.strictEqual(nodes.providerManagedControls._providerConfigurations.length, 0);
  assert.strictEqual(nodes.providerManagedControls.dataset.resourceId, undefined);
  assert.match(nodes.providerManagedBody.innerHTML, /Subscription B/);
  assert.match(nodes.providerManagedBody.innerHTML, /data-provider-intent/);
  assert.doesNotMatch(nodes.providerManagedBody.innerHTML, /data-provider-action="discover"|data-provider-action="enable"|data-provider-action="refresh"/);
  nodes.vpnSubscriptionDeleteSource.value = "source-c";
  context.renderProviderManagedControls();
  assert.match(nodes.providerManagedBody.innerHTML, /data-provider-auto-switch(?! checked)/,
    "An unset policy is displayed disabled by default.");
  assert.match(nodes.providerManagedBody.innerHTML, /data-provider-action="discover" disabled/);
  assert.doesNotMatch(nodes.providerManagedBody.innerHTML, /data-provider-action="enable"|data-provider-action="refresh"/);
  assert.match(nodes.providerManagedBody.innerHTML, /value="" data-provider-key/);
  const incompleteBinding = context.settingsWorkspace.subscription.provider_managed.bindings.find((item) => item.source_ref === "source-c");
  incompleteBinding.configured = true;
  context.renderProviderManagedControls();
  assert.match(nodes.providerManagedBody.innerHTML, /data-provider-action="enable" disabled/);
  assert.match(nodes.providerManagedBody.innerHTML, /data-provider-action="refresh" disabled/);
  nodes.vpnSubscriptionDeleteSource.value = "source-a";
  context.renderProviderManagedControls();
  assert.match(nodes.providerManagedBody.innerHTML, /value="42" selected>Main/);
  nodes.vpnSubscriptionDeleteSource.value = "ordinary";
  context.renderProviderManagedControls();
  assert.strictEqual(nodes.providerManagedControls.hidden, false);
  assert.strictEqual(nodes.providerManagedControls.dataset.sourceRef, "ordinary");
  assert.match(nodes.providerManagedBody.innerHTML, /Ordinary/);
  assert.match(nodes.providerManagedBody.innerHTML, /data-provider-intent/);
  assert.doesNotMatch(nodes.providerManagedBody.innerHTML, /data-provider-action="discover"|data-provider-action="enable"/);
}

const providerActionSource = settings.match(/async function runProviderManagedAction\(button\) \{[\s\S]*?\n  \}/)?.[0] || "";
const providerIntentSource = settings.match(/async function runProviderIntentToggle\(toggle\) \{[\s\S]*?\n  \}/)?.[0] || "";
assert.ok(providerActionSource);
assert.ok(providerIntentSource);
(async () => {
  const calls = [];
  const nodes = {
    providerManagedControls: { dataset: { sourceRef: "source-a" }, querySelectorAll: () => [], querySelector: () => null },
    providerManagedState: { textContent: "" },
    vpnSubscriptionDeleteSource: { value: "source-a" },
  };
  const intentBinding = { source_ref: "source-a", enabled: false, configured: false };
  const context = {
    el: (id) => nodes[id],
    t: (key, values) => i18n.t(key, values),
    setText: (id, value) => { nodes[id].textContent = value; },
    actionMessage: (error) => String(error?.message || error),
    settingsWorkspace: { subscription: { provider_managed: { bindings: [intentBinding] } } },
    window: { FwrouterUIAction: { runAction: async (spec) => { const result = await spec.action(); await spec.refresh?.(); return result; } } },
    fetchApiV2: async (url, options) => { calls.push({ url, body: JSON.parse(options.body) }); return { data: { binding: { source_ref: "source-a", enabled: true } } }; },
    reloadSubscriptionProjection: async () => {},
    invalidateSettingsCaches: () => {},
    loadSettingsWorkspace: async () => {},
    JSON,
    encodeURIComponent,
  };
  vm.createContext(context);
  vm.runInContext(providerActionSource + "\n" + providerIntentSource, context);
  await context.runProviderManagedAction({ dataset: { providerAction: "enable" } });
  assert.strictEqual(calls.length, 0, "provider apply is blocked while intent is off");
  await context.runProviderIntentToggle({ checked: true });
  assert.strictEqual(calls.length, 1);
  assert.match(calls[0].url, /provider\/configuration$/);
  assert.deepStrictEqual(calls[0].body, { enabled: true });
  assert.strictEqual(nodes.providerManagedState.textContent, i18n.t("settings.provider.intent_enabled_pending"));
  context.settingsWorkspace.subscription.provider_managed.bindings[0] = { source_ref: "source-a", enabled: true, configured: true, resource_id: 42 };
  await context.runProviderManagedAction({ dataset: { providerAction: "enable" } });
  assert.strictEqual(calls.length, 2);
  assert.match(calls[1].url, /\/provider$/);
  assert.deepStrictEqual(calls[1].body, { action: "enable" });
})().catch((error) => { console.error(error); process.exitCode = 1; });

const providerConfigSource = settings.match(/async function runProviderConfigurationAction\(button, action\) \{[\s\S]*?\n  \}/)?.[0] || "";
assert.ok(providerConfigSource);
(async () => {
  const requests = [];
  const elements = {
    "[data-provider-id]": { value: "test_provider" },
    "[data-provider-key]": { value: "new-secret" },
    "[data-provider-replace-key]": { checked: false },
    "[data-provider-resource-id]": { value: "73" },
    "[data-provider-config-choice]": null,
  };
  const root = { dataset: { sourceRef: "source-a" }, querySelector: (key) => elements[key], querySelectorAll: () => [] };
  const nodes = { providerManagedControls: root, providerManagedState: { textContent: "" }, vpnSubscriptionDeleteSource: {} };
  const binding = { source_ref: "source-a", enabled: true, configured: false };
  let reloadCount = 0;
  const context = {
    el: (id) => nodes[id], t: (key, values) => i18n.t(key, values),
    setText: (id, value) => { nodes[id].textContent = value; },
    actionMessage: (error) => String(error?.message || error),
    settingsWorkspace: { subscription: { provider_managed: { bindings: [binding] } } },
    window: { FwrouterUIAction: { runAction: async (spec) => { const result = await spec.action(); await spec.refresh?.(); return result; } } },
    fetchApiV2: async (url, options) => { requests.push({ url, body: JSON.parse(options.body) }); return { data: { binding: { configured: true } } }; },
    reloadSubscriptionProjection: async () => { reloadCount += 1; }, renderProviderManagedControls: () => {},
    invalidateSettingsCaches: (names) => { assert.ok(names.includes("servers"), "provider config invalidates canonical Admin cache"); },
    JSON, encodeURIComponent,
  };
  vm.createContext(context);
  vm.runInContext(providerConfigSource, context);
  await context.runProviderConfigurationAction({}, "save_config");
  assert.strictEqual(requests.length, 1);
  assert.match(requests[0].url, /provider\/configuration$/);
  assert.deepStrictEqual(requests[0].body, { provider_id: "test_provider", api_key: "new-secret", resource_id: 73 });
  assert.strictEqual(reloadCount, 1);
  binding.configured = true;
  await context.runProviderConfigurationAction({}, "discover");
  assert.strictEqual(requests.length, 2);
  assert.match(requests[1].url, /provider\/configs$/);
  assert.deepStrictEqual(requests[1].body, {});
  assert.strictEqual(reloadCount, 2, "discovery reloads the persisted projection and revision");
})().catch((error) => { console.error(error); process.exitCode = 1; });

const autoSwitchRenderer = settings.match(/function renderProviderManagedControls\(\) \{[\s\S]*?\n  \}/)?.[0] || "";
const autoSwitchAction = settings.match(/async function runProviderAutoSwitchToggle\(toggle\) \{[\s\S]*?\n  \}/)?.[0] || "";
assert.ok(autoSwitchRenderer);
assert.ok(autoSwitchAction);
assert.match(autoSwitchRenderer, /binding\?\.allow_automatic_member_switch === true/);
assert.match(autoSwitchRenderer, /data-provider-auto-switch/);
assert.doesNotMatch(autoSwitchRenderer, /fetchApiV2|provider\/configs|\/provider`/,
  "Rendering the persistent policy does not contact the provider.");
assert.match(autoSwitchAction, /provider\/configuration/);
assert.match(autoSwitchAction, /allow_automatic_member_switch: enabled/);
assert.doesNotMatch(autoSwitchAction, /\/provider\/configs|manual-check|probeRuntime|applyRuntime|runtimeApply/,
  "Saving the local policy does not start provider operations, probes, or runtime apply.");

const common = fs.readFileSync(path.join(root, "static/js/fwrouter-common.js"), "utf8");
const actions = fs.readFileSync(path.join(root, "static/js/fwrouter-ui-action.js"), "utf8");
function extract(source, name) {
  const match = source.match(new RegExp("^  (?:async )?function " + name + "\\([\\s\\S]*?\\n  \\}", "m"));
  assert.ok(match, name);
  return match[0];
}
const policySource = [
  autoSwitchAction, autoSwitchRenderer, providerIntentSource, extract(actions, "runAction"),
  ...["actionMessage", "apiErrorMessage", "payloadMessage", "translateBackendMessage"].map(name => extract(common, name)),
  ...["runVpnAutoExclusiveToggle", "invalidateSettingsCaches", "reloadSubscriptionProjection", "loadSettingsWorkspace",
    "settingsHasPendingUi", "refreshSettingsOnReturn", "toggleSettingsVisibility"].map(name => extract(settings, name)),
].join("\n");

function snapshot(enabled) {
  return { workspace: { subscription: { provider_managed: { bindings: [
    { source_ref: "source-a", binding_revision: 3, enabled: true, allow_automatic_member_switch: enabled },
  ] } } } };
}

async function checkProviderEvidenceExpiry() {
  let monotonic = 0, timerId = 0, statusNode = null, markup = "", httpStatus = 200;
  const timers = new Map(), reads = [];
  const evidenceResponse = (evidence) => {
    const reply = snapshot(true);
    reply.workspace.subscription.provider_managed.bindings[0].provider_evidence = evidence;
    return reply;
  };
  let reply = evidenceResponse({ status: "up", observed_at: 20, fresh: true, valid_for_ms: 5000 });
  const window = {
    performance: { now: () => monotonic },
    setTimeout: (callback, delay) => { timers.set(++timerId, { callback, delay }); return timerId; },
    clearTimeout: id => timers.delete(id),
  };
  const body = {
    get innerHTML() { return markup; },
    set innerHTML(html) {
      markup = html;
      const span = html.match(/data-provider-evidence-status>([^<]*)<\/span>/);
      statusNode = span ? { textContent: span[1] } : null;
    },
    querySelector: () => statusNode,
  };
  const nodes = { providerManagedControls: { dataset: { sourceRef: "source-a" } },
    providerManagedBody: body, vpnSubscriptionDeleteSource: { value: "source-a" } };
  const ctx = {
    window, document: { documentElement: { dataset: {} }, addEventListener() {} },
    Date: { now: () => 6e12 - monotonic }, // Wall clock skew does not participate in evidence expiry.
    el: id => nodes[id], t: key => key, escapeHtml: String, safeSubscriptionSourceLabel: () => "A",
    vpnSubscriptionSources: [{ source_ref: "source-a" }],
    fetch: async (url, opts) => {
      reads.push([url, opts.cache]);
      const data = reply;
      return { ok: httpStatus === 200, status: httpStatus, headers: { get: () => "application/json" },
        clone: () => ({ json: async () => ({ data }) }) };
    },
  };
  vm.runInNewContext(common, ctx);
  vm.runInNewContext(autoSwitchRenderer, ctx);
  const renderWorkspace = (payload) => {
    ctx.settingsWorkspace = payload.workspace;
    ctx.renderProviderManagedControls();
  };
  const store = window.FwrouterDataStore;
  const ui = window.FwrouterUI;
  const unknown = "settings.provider.evidence.unknown";
  const first = await store.getSettingsWorkspace(); // Request starts at observation time + 10s.
  monotonic = 4000;
  assert.strictEqual(await store.getSettingsWorkspace(), first);
  renderWorkspace(first);
  assert.strictEqual(statusNode.textContent, "settings.provider.evidence.up");
  const timer = timers.get(body._providerEvidenceTimer);
  const formMarkup = markup;
  assert.strictEqual(timer.delay, 1000);

  monotonic = 6000;
  timers.delete(body._providerEvidenceTimer);
  timer.callback();
  assert.strictEqual(statusNode.textContent, unknown);
  assert.strictEqual(markup, formMarkup, "Expiry must not rerender the form or policy");
  renderWorkspace(await store.getSettingsWorkspace());
  assert.strictEqual(statusNode.textContent, unknown, "A DataStore hit cannot re-stamp expired evidence");
  assert.deepStrictEqual(reads, [["/api/v2/ui/settings/workspace", "no-store"]]);

  renderWorkspace(await ui.fetchSettingsWorkspace());
  assert.strictEqual(statusNode.textContent, unknown, "A repeated evidence object cannot gain a new budget");
  reply = evidenceResponse({ status: "down", observed_at: 34, fresh: true, valid_for_ms: 5000 });
  const current = await ui.fetchSettingsWorkspace();
  renderWorkspace(current);
  timer.callback();
  assert.strictEqual(statusNode.textContent, "settings.provider.evidence.down", "An old timer must not dim newer evidence");
  renderWorkspace(JSON.parse(JSON.stringify(current)));
  assert.strictEqual(statusNode.textContent, unknown, "Cloned evidence cannot inherit request timing");

  for (const budget of [undefined, 0, -1, "1000", 0.1]) {
    reply = evidenceResponse({ status: "up", fresh: true, valid_for_ms: budget });
    renderWorkspace(await ui.fetchSettingsWorkspace());
    assert.strictEqual(statusNode.textContent, unknown);
    assert.strictEqual(timers.size, 0);
  }
  window.FwrouterUI = {};
  renderWorkspace(current);
  assert.strictEqual(statusNode.textContent, unknown, "Old common script must fail closed");
  httpStatus = 304;
  await assert.rejects(ui.fetchSettingsWorkspace(), error => error.status === 304);
}

checkProviderEvidenceExpiry().catch(error => { console.error(error); process.exitCode = 1; });

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

function policyFixture(initial, rejectPost = false) {
  const posts = [], gets = [], invalidations = [], renders = [], outcomes = [], hidden = [];
  const reads = Array.from({ length: 3 }, () => ({ started: deferred(), answer: deferred() }));
  function read(source) {
    const next = reads[gets.length];
    gets.push(source);
    next.started.resolve();
    return next.answer.promise;
  }
  const nodes = {
    providerManagedControls: { dataset: { sourceRef: "source-a" }, querySelectorAll: () => [] },
    providerManagedBody: {}, providerManagedState: {}, vpnSubscriptionDeleteSource: { value: "source-a" },
    vpnAutoExclusiveControls: { dataset: { sourceRef: "source-a" } }, vpnAutoExclusiveState: {}, settingsClientsState: {},
  };
  const servers = [{}], health = {}, noop = () => {};
  const ctx = {
    window: { FwrouterI18n: i18n }, document: { documentElement: { dataset: { view: "settings" } },
      querySelector: noop, querySelectorAll: () => [], dispatchEvent: noop },
    CSS: { escape: String }, CustomEvent: class {}, getSettingsClientRow: noop, slugifySystemId: noop,
    queueDisplayWrite: write => write(), settingsHiddenSubjectIds: new Set(),
    el: id => nodes[id], t: (key, params) => i18n.t(key, params), setText: (id, value) => { nodes[id].textContent = value; },
    startAction: () => ({}), setPending: noop,
    finishAction: (_, __, opts) => { outcomes.push([opts.id, "ok"]); return {}; },
    failAction: (_, error, opts) => { outcomes.push([opts.id, error.message]); return { state: "failed" }; },
    dataStore: { getSettingsWorkspace: () => read("focus"), invalidate: keys => invalidations.push(Array.from(keys)) },
    settingsWorkspace: snapshot(initial).workspace, settingsWorkspaceRevision: 0,
    settingsServers: servers, settingsReadCache: { diagnostics: health }, settingsTab: "controls",
    settingsAutoRefreshBusy: false, settingsAutoRefreshLastAt: 0, AUTO_REFRESH_MIN_INTERVAL_MS: 2000, isJournalTab: () => false,
    vpnSubscriptionSources: [{ source_ref: "source-a" }], vpnSubscriptionSavedOnServer: false,
    normalizeSubscriptionPayload: noop, subscriptionMetadataUrls: () => [], safeSubscriptionSourceLabel: () => "A",
    escapeHtml: String, renderVpnSubscriptionDeleteSources: noop, renderVpnAutoExclusiveControls: noop,
    renderSubscriptionMeta: () => renders.push(ctx.settingsWorkspace), syncVpnSubscriptionHint: noop, applyDisplaySettings: noop,
    loadSettingsInventory: async () => {}, loadSettingsProxyServers: async () => {},
    fetchApiV2: async (url, opts) => {
      if (opts.method === "PUT") {
        hidden.push(JSON.parse(opts.body).hidden_subject_ids[0].subject_id);
        return { display_settings: { hidden_subject_ids: [...hidden] } };
      }
      if (!opts.method) return read(url);
      posts.push({ url, method: opts.method, body: JSON.parse(opts.body) });
      if (rejectPost) throw new Error("declined");
      return {};
    },
  };
  vm.runInNewContext(policySource, ctx);
  ctx.window.FwrouterUIAction = { runAction: ctx.runAction };
  ctx.renderProviderManagedControls();
  const hide = id => ctx.toggleSettingsVisibility({ dataset: { settingsAdminVisibility: id }, getAttribute: () => "true" });
  return { ctx, nodes, reads, gets, posts, invalidations, renders, outcomes, servers, health, hide };
}

const deadline = setTimeout(() => { console.error("Provider readback did not settle"); process.exitCode = 1; }, 2000);
(async () => {
  const path = "/ui/settings/workspace";
  for (const enabled of [true, false]) {
    const { ctx, nodes, reads, gets, posts, invalidations, renders, outcomes, servers, health } = policyFixture(!enabled);
    const focus = ctx.refreshSettingsOnReturn();
    await reads[0].started.promise;
    const save = ctx.runProviderAutoSwitchToggle({ checked: enabled });
    await reads[1].started.promise;
    const fresh = snapshot(enabled);
    reads[1].answer.resolve(fresh);
    await save;
    assert.deepStrictEqual(posts, [{ url: "/subscription/sources/source-a/provider/configuration",
      method: "POST", body: { allow_automatic_member_switch: enabled } }]);
    assert.deepStrictEqual(outcomes, [["settings.provider.auto_switch", "ok"]]);
    assert.strictEqual(ctx.settingsWorkspaceRevision, 1);
    assert.strictEqual(nodes.providerManagedState.textContent, i18n.t("status.ok"));
    reads[0].answer.resolve(snapshot(!enabled));
    await reads[2].started.promise;
    assert.strictEqual(ctx.settingsWorkspace, fresh.workspace);
    assert.deepStrictEqual(renders, [fresh.workspace]);
    reads[2].answer.resolve(snapshot(enabled));
    await focus;
    assert.deepStrictEqual(gets, ["focus", path, "focus"]);
    assert.deepStrictEqual(renders, [fresh.workspace, fresh.workspace]);
    assert.match(nodes.providerManagedBody.innerHTML, /data-provider-auto-switch/);
    assert.strictEqual(/data-provider-auto-switch checked/.test(nodes.providerManagedBody.innerHTML), enabled);
    assert.deepStrictEqual(invalidations, [["settingsWorkspace"]]);
    assert.strictEqual(ctx.settingsServers, servers);
    assert.strictEqual(ctx.settingsReadCache.diagnostics, health);
    assert.strictEqual(nodes.settingsClientsState.textContent, undefined);
  }

  for (const [action, status] of [["runProviderAutoSwitchToggle", "providerManagedState"],
    ["runProviderIntentToggle", "providerManagedState"], ["runVpnAutoExclusiveToggle", "vpnAutoExclusiveState"]]) {
    const { ctx, nodes, reads, gets, renders, outcomes, hide } = policyFixture(false);
    const save = ctx[action]({ checked: true });
    await reads[0].started.promise;
    await hide("A");
    reads[0].answer.resolve(snapshot(false));
    await reads[1].started.promise;
    assert.deepStrictEqual(ctx.settingsWorkspace.display_settings.hidden_subject_ids, ["A"]);
    await hide("B");
    reads[1].answer.resolve(snapshot(true));
    await save;
    assert.deepStrictEqual(gets, [path, path]);
    assert.deepStrictEqual(renders, []);
    assert.deepStrictEqual(ctx.settingsWorkspace.display_settings.hidden_subject_ids, ["A", "B"]);
    const message = i18n.t("settings.subscription.outcome.unconfirmed");
    assert.notStrictEqual(message, "settings.subscription.outcome.unconfirmed");
    assert.strictEqual(outcomes[outcomes.length - 1][1], message);
    assert.strictEqual(nodes[status].textContent, i18n.t("status.error_prefix", { message }));

    const rejected = policyFixture(false, true);
    const rollback = rejected.ctx[action]({ checked: true });
    await rejected.reads[0].started.promise;
    const original = snapshot(false);
    rejected.reads[0].answer.resolve(original);
    await rollback;
    assert.strictEqual(rejected.ctx.settingsWorkspaceRevision, 0);
    assert.deepStrictEqual(rejected.gets, [path]);
    assert.deepStrictEqual(rejected.renders, [original.workspace]);
    assert.strictEqual(rejected.nodes[status].textContent, i18n.t("status.error_prefix", { message: "declined" }));
  }
})().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => clearTimeout(deadline));
