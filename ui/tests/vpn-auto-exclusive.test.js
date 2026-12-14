const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const root = path.resolve(__dirname, "..");
const settings = fs.readFileSync(path.join(root, "static/js/settings.js"), "utf8");
const admin = fs.readFileSync(path.join(root, "static/js/admin.js"), "utf8");
const user = fs.readFileSync(path.join(root, "static/js/user.js"), "utf8");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
const i18nSource = fs.readFileSync(path.join(root, "static/js/fwrouter-i18n.js"), "utf8");

const sandbox = {
  window: { localStorage: { getItem: () => null, setItem: () => {} } },
  localStorage: { getItem: () => null, setItem: () => {} },
  document: {
    documentElement: { dataset: { locale: "ru" }, lang: "ru", style: { setProperty: () => {} } },
    addEventListener: () => {},
    querySelectorAll: () => [],
  },
  CustomEvent: class CustomEvent {},
};
vm.runInNewContext(i18nSource, sandbox);
const i18n = sandbox.window.FwrouterI18n;

(async () => {
for (const locale of ["ru", "en"]) {
  i18n.applyLocale(locale, { emit: false });
  const expectedToggle = locale === "ru"
    ? "Использовать только эту подписку в VPN-auto"
    : "Use only this subscription in VPN-auto";
  assert.strictEqual(i18n.t("settings.subscription.exclusive.toggle"), expectedToggle);
  for (const key of [
    "settings.subscription.exclusive.title",
    "settings.subscription.exclusive.tooltip",
    "settings.subscription.exclusive.active",
    "settings.subscription.exclusive.inactive",
    "admin.autolist.exclusive_excluded",
    "admin.autolist.exclusive_excluded_title",
    "admin.autolist.exclusive_active",
    "admin.autolist.unsaved", "admin.autolist.load_failed", "admin.autolist.save_failed",
    "admin.autolist.conflict", "admin.autolist.retry", "admin.autolist.discard",
    "events.code.subscription.vpn_auto_exclusive_changed",
    "events.code.subscription.vpn_auto_exclusive_applied",
    "events.code.subscription.vpn_auto_exclusive_unconfirmed",
    "events.job_type.subscription_vpn_auto_exclusive",
    "api_error.VPN_AUTO_EXCLUSIVE_SOURCE",
    "api_error.VPN_AUTO_EXCLUSIVE_TARGETS_READBACK_MISMATCH",
    "api_error.VPN_AUTO_EXCLUSIVE_SELECTION_UNCONFIRMED",
    "api_error.VPN_AUTO_EXCLUSIVE_INTERNAL_ERROR",
    "api_error.MIHOMO_EXCLUSIVE_RECONCILE_FAILED",
    "api_error.SUBSCRIPTION_SOURCE_IS_VPN_AUTO_EXCLUSIVE",
    "api_error.SUBSCRIPTION_SOURCE_HAS_NO_ACTIVE_INVENTORY",
    "api_error.PROVIDER_ROOT_UNAVAILABLE",
  ]) assert.notStrictEqual(i18n.t(key, { source: "Provider vpn" }), key, `${locale} has ${key}`);
}

const renderSource = settings.match(/function renderVpnAutoExclusiveControls\(\) \{[\s\S]*?\n  \}/)?.[0] || "";
const actionSource = settings.match(/async function runVpnAutoExclusiveToggle\(toggle\) \{[\s\S]*?\n  \}/)?.[0] || "";
assert.ok(renderSource);
assert.ok(actionSource);
assert.match(renderSource, /vpn_auto_exclusive\?\.source_ref/);
assert.match(renderSource, /data-vpn-auto-exclusive/);
assert.doesNotMatch(renderSource, /fetchApiV2|fetchJson|provider\/|\/provider/,
  "Rendering source controls makes no provider or network requests.");
assert.match(html, /id="providerManagedControls"/,
  "The independent provider-management toggle remains available alongside exclusive mode.");

for (const locale of ["ru", "en"]) {
  i18n.applyLocale(locale, { emit: false });
  const nodes = {
    vpnSubscriptionDeleteSource: { value: "source-b" },
    vpnAutoExclusiveControls: { dataset: {}, hidden: true },
    vpnAutoExclusiveBody: { innerHTML: "", replaceChildren() { this.innerHTML = ""; } },
  };
  const calls = [];
  const context = {
    el: (id) => nodes[id],
    t: (key, params) => i18n.t(key, params),
    escapeHtml: (value) => String(value).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])),
    safeSubscriptionSourceLabel: (source, index) => String(source?.display_label || `Subscription ${index}`),
    vpnSubscriptionSources: [
      { source_ref: "source-a", display_label: "Provider vpn" },
      { source_ref: "source-b", display_label: "Ordinary subscription" },
    ],
    settingsWorkspace: { subscription: { vpn_auto_exclusive: { source_ref: "source-a" } } },
  };
  vm.createContext(context);
  vm.runInContext(renderSource, context);
  context.renderVpnAutoExclusiveControls();
  assert.strictEqual(nodes.vpnAutoExclusiveControls.hidden, false);
  assert.strictEqual(nodes.vpnAutoExclusiveControls.dataset.sourceRef, "source-b");
  assert.match(nodes.vpnAutoExclusiveBody.innerHTML, /Ordinary subscription/);
  assert.match(nodes.vpnAutoExclusiveBody.innerHTML, /Provider vpn/,
    "The active source is named even when another source is selected.");
  assert.match(nodes.vpnAutoExclusiveBody.innerHTML, /Использовать только эту подписку в VPN-auto|Use only this subscription in VPN-auto/);
  assert.match(nodes.vpnAutoExclusiveBody.innerHTML, /data-vpn-auto-exclusive(?! checked)/,
    "A different selected source is not shown as active.");
  assert.strictEqual(calls.length, 0);

  const requests = [];
  const status = { textContent: "" };
  const actionContext = {
    ...context,
    el: (id) => id === "vpnAutoExclusiveControls" ? nodes.vpnAutoExclusiveControls
      : id === "vpnAutoExclusiveState" ? status : nodes[id],
    window: { FwrouterUIAction: { runAction: async (spec) => {
      assert.strictEqual(spec.id, "settings.subscription.vpn_auto_exclusive");
      assert.strictEqual(spec.jobTimeoutMs, 600000);
      const response = await spec.action();
      assert.strictEqual(spec.job(response), "job-exclusive-1");
      await spec.refresh();
      return response;
    } } },
    fetchApiV2: async (url, options) => {
      requests.push({ url, body: JSON.parse(options.body) });
      return { job: { job_id: "job-exclusive-1" } };
    },
    invalidateSettingsCaches: (scopes) => assert.strictEqual(Array.from(scopes).join(","), "workspace,servers,health"),
    reloadSubscriptionProjection: async () => {},
    setText: (_id, value) => { status.textContent = value; },
    actionMessage: (error) => String(error?.message || error),
    encodeURIComponent,
    JSON,
  };
  vm.createContext(actionContext);
  vm.runInContext(actionSource, actionContext);
  await actionContext.runVpnAutoExclusiveToggle({ checked: true });
  assert.deepStrictEqual(requests, [{
    url: "/subscription/sources/source-b/vpn-auto-exclusive",
    body: { enabled: true },
  }]);
  assert.strictEqual(status.textContent, i18n.t("status.ok"));

  actionContext.settingsWorkspace.subscription.vpn_auto_exclusive.source_ref = "source-a";
  await actionContext.runVpnAutoExclusiveToggle({ checked: false });
  assert.strictEqual(requests.length, 1,
    "Turning off an unchecked source does not send a mutation against another active source.");
}

assert.match(admin, /vpnAutoExcluded: Boolean\(server\.vpn_auto_excluded\)/);
assert.match(admin, /autoEligible: server\.auto_eligible !== false/);
assert.match(admin, /if \(auto\) currentCandidates\.push\(id\);[\s\S]*prefs\.vpn_auto && meta\.autoEligible && !meta\.vpnAutoExcluded/,
  "Configured Auto membership is projected separately from the effective exclusive candidate pool.");
assert.match(user, /\.filter\(\(server\) => Boolean\(server\?\.preferences\?\.global_list\) !== false\)/,
  "User fixed target inventory continues to follow global-list visibility independently of Auto eligibility.");
assert.match(user, /function isVpnAutoMember\(server\) \{[\s\S]*server\?\.auto_eligible !== false[\s\S]*Boolean\(server\?\.preferences\?\.vpn_auto\)/,
  "User Auto membership remains separate from the all/fixed-target list.");

// Real Admin event handlers and renderer; synthetic inventory, clock and PATCH responses.
const nextTurn = () => new Promise(setImmediate);
const server = (server_id, prefs = {}, attrs = {}) => ({
  server_id, inventory_state: "active", kind: "vpn_server", preferences_version_supported: true,
  preferences: { vpn_auto: false, global_list: true, vpn_auto_priority: 0, vpn_auto_priority_origin: "legacy", ...prefs },
  ...attrs,
});
const autoBase = (vpn_auto, vpn_auto_priority, vpn_auto_priority_origin = "legacy") =>
  ({ vpn_auto, vpn_auto_priority, vpn_auto_priority_origin });
const patch = (id, fields, expected = "global_list" in fields
  ? { global_list: !fields.global_list } : autoBase(false, 0)) =>
  ["/servers/" + encodeURIComponent(id) + "/preferences",
    { ...fields, expected_preferences: expected, requested_by: "ui", reconcile_mihomo: false }];
async function editor(rows, initialError = false) {
  const app = { rows, inputs: [], reads: [], writes: [], invalidated: [], storage: { timeout_ms: 900 }, initialError };
  const listeners = {};
  const emit = (event, target) => listeners[event].forEach((fn) => fn({ target, detail: { view: "admin" } }));
  const nodes = {};
  for (const id of ["autoUrl", "autoTimeout", "autolistPreferences", "autolistPreferenceMessage", "autolistRetry",
    "autolistDiscard", "autolistApplyCurrent"]) {
    assert.ok(html.includes(`id="${id}"`));
    nodes[id] = { addEventListener(event, fn) { this[event] = fn; }, classList: { toggle() {} }, setAttribute() {} };
  }
  nodes.autoServerTable = {
    querySelector: () => null, classList: { add() {} },
    querySelectorAll: () => app.inputs, contains: (node) => app.inputs.includes(node),
    set innerHTML(markup) {
      app.inputs = [...markup.matchAll(/<input[^>]*data-auto-(candidate|visible|priority)="([^"]+)"[^>]*>/g)]
        .map(([tag, kind, id]) => ({
          kind, id, checked: tag.includes("checked"), disabled: tag.includes("disabled"),
          value: tag.match(/value="([^"]*)"/)?.[1], dataset: { ["auto" + kind[0].toUpperCase() + kind.slice(1)]: id },
          closest(selector) {
            if (selector === "[data-auto-server-row]") return { querySelector: () => app.control("candidate", id) };
            return selector.includes(`[data-auto-${kind}]`) ? this : null;
          },
        }));
    },
  };
  const document = {
    documentElement: { dataset: { view: "admin" } }, addEventListener(event, fn) { (listeners[event] ||= []).push(fn); },
    getElementById: (id) => nodes[id], querySelectorAll: () => [],
  };
  const window = {
    addEventListener() {}, FwrouterI18n: i18n, FwrouterAdminDevices: {},
    FwrouterLabels: { compactModeLabel: String, compactSourceLabel: String },
    localStorage: { getItem: () => JSON.stringify(app.storage), setItem: (_, data) => { app.storage = JSON.parse(data); } },
    FwrouterPingSelect: { onServerPingUpdated(fn) { app.refresh = () => fn({ source: "user" }); } },
    FwrouterUI: {
      escapeHtml: String, actionMessage: String, stripLeadingFlagEmoji: String, flagEmojiToCountryCode: () => "",
      countryCodeToFlagEmoji: String, clearDynamicStatus() {}, renderCurrentAutoProvenance() {},
      setText(id, value) { if (nodes[id]) nodes[id].textContent = value; },
      async fetchApiV2(url, options) {
        assert.strictEqual(options.method, "PATCH");
        const body = JSON.parse(options.body);
        app.writes.push([url, body]);
        const row = app.rows.find((item) => patch(item.server_id, {})[0] === url);
        await app.beforeWrite?.(row, body);
        const prefs = row.preferences;
        if (body.vpn_auto && !prefs.vpn_auto && prefs.vpn_auto_priority === 0 && prefs.vpn_auto_priority_origin !== "manual") {
          Object.assign(prefs, { vpn_auto_priority: 1, vpn_auto_priority_origin: "auto" });
        }
        if (body.vpn_auto === false && prefs.vpn_auto_priority === 1 && prefs.vpn_auto_priority_origin === "auto") {
          prefs.vpn_auto_priority = 0;
        }
        for (const field of ["vpn_auto", "global_list", "vpn_auto_priority"]) {
          if (field in body) row.preferences[field] = body[field];
        }
        if ("vpn_auto_priority" in body) row.preferences.vpn_auto_priority_origin = "manual";
        const saved = { ok: true, server_id: row.server_id, server: structuredClone(row) };
        app.alterReply?.(saved);
        return { server_preferences: saved };
      },
    },
    FwrouterDataStore: {
      getRouterSummary: async () => ({ router: { global_mode: "DIRECT" } }), getSettingsWorkspace: async () => ({}),
      getSettingsInventory: async () => ({ items: [] }), getSettingsDisplay: async () => ({}),
      invalidate: (scope) => app.invalidated.push(scope),
      async getServers({ force, include_provider_legacy }) {
        assert.strictEqual(include_provider_legacy, true);
        app.reads.push(Boolean(force));
        if (app.initialError) throw new Error("read failed");
        const servers = structuredClone(app.rows);
        const wait = app.nextRead;
        app.nextRead = null;
        if (wait) await wait;
        return { servers };
      },
    },
  };
  const context = vm.createContext({ window, document,
    setTimeout(fn, delay) { assert.strictEqual(delay, 450); app.timer = fn; return fn; },
    clearTimeout(fn) { if (app.timer === fn) app.timer = null; },
  });
  vm.runInContext(fs.readFileSync(path.join(root, "static/js/fwrouter-admin-autolist.js"), "utf8"), context);
  const render = window.FwrouterAdminAutolist.renderAutolistTableHtml;
  window.FwrouterAdminAutolist.renderAutolistTableHtml = (ids, view) => { app.view = view; return render(ids, view); };
  vm.runInContext(admin, context);
  emit("fwrouter:view");
  await nextTurn();
  app.nodes = nodes;
  app.emit = emit;
  app.control = (kind, id) => app.inputs.find((x) => x.id === id && x.kind === kind);
  app.edit = (kind, id, value, event = "change") => {
    const input = app.control(kind, id);
    assert.ok(input && !input.disabled, `${id}/${kind} should be editable`);
    if (kind === "priority") input.value = String(value); else input.checked = value;
    emit(event, input);
  };
  app.select = (id) => emit("click", { dataset: { autoServerRow: id }, closest(s) { return s === "[data-auto-server-row]" ? this : null; } });
  app.flush = () => app.timer();
  return app;
}

for (const [rows, failed] of [
  [[server("a")], true], [[server("a", { global_list: undefined })], false], [[server("a"), server("a")], false],
]) {
  const app = await editor(rows, failed);
  const { autoUrl, autoTimeout, autolistRetry } = app.nodes;
  assert.ok(!autolistRetry.hidden && !app.inputs.length);
  assert.strictEqual(Number(autoTimeout.value), 900);
  autoUrl.value = "https://example.invalid/check";
  autoUrl.input();
  autoTimeout.value = "1600";
  autoTimeout.change();
  assert.strictEqual(app.storage.url, autoUrl.value);
  assert.strictEqual(app.storage.timeout_ms, 1600);
  assert.deepStrictEqual(app.reads, [false]);
  assert.ok(!app.timer);
  app.initialError = false;
  app.rows = [server("a")];
  await autolistRetry.click();
  assert.ok(app.control("candidate", "a"));
  assert.deepStrictEqual(app.writes, []);
}

for (const enabled of [false, true]) {
  const app = await editor([
    server("ordinary-a", { vpn_auto: !enabled, vpn_auto_priority: 1 }, {
      kind: undefined, selectable: false, vpn_auto_excluded: true, auto_eligible: false,
    }),
    server("root", {}, { provider_admin_group: true, vpn_auto_excluded: true }),
    server("provider", { vpn_auto_priority_origin: "provider_managed" }, { kind: "provider_vpn", preferences_version_supported: undefined }),
    server("old", {}, { inventory_state: "inactive", provider_managed_legacy: true }),
    server("internal", {}, { provider_internal_member: true }), server("virtual:group"),
  ]);
  assert.ok(!app.control("candidate", "internal") && !app.control("visible", "virtual:group"));
  for (const id of ["old", "provider", "root"]) assert.ok(app.control("candidate", id).disabled);
  for (const id of ["old", "provider"]) assert.ok(app.control("visible", id).disabled);
  assert.ok(!app.control("visible", "ordinary-a").disabled);
  app.edit("candidate", "ordinary-a", enabled);
  assert.ok(app.control("priority", "ordinary-a").disabled);
  await app.flush();
  assert.strictEqual(app.view.currentCandidates.includes("ordinary-a"), enabled);
  assert.ok(!app.view.currentEffectiveCandidates.includes("ordinary-a"));
  assert.deepStrictEqual(app.writes, [patch("ordinary-a", { vpn_auto: enabled }, autoBase(!enabled, 1))],
    "Changing configured Auto writes only Core membership without a provider request, probe, or runtime apply.");
}

{
  const app = await editor([server("a", {}, { provider_admin_group: true })]);
  const stale = Promise.withResolvers(), fresh = Promise.withResolvers();
  app.nextRead = stale.promise;
  app.refresh();
  app.edit("candidate", "a", true);
  assert.strictEqual(app.control("priority", "a").value, "1");
  assert.ok(app.control("priority", "a").disabled);
  app.beforeWrite = (row) => {
    Object.assign(row.preferences, { vpn_auto_priority: 1, vpn_auto_priority_origin: "auto" });
    app.nextRead = fresh.promise;
  };
  const saving = app.flush();
  await nextTurn();
  assert.deepStrictEqual(app.reads, [false, false, true, true]);
  assert.ok(app.control("priority", "a").disabled, "A PATCH receipt is not a fresh catalog");
  fresh.resolve();
  await saving;
  stale.resolve();
  await nextTurn();
  assert.ok(app.control("candidate", "a").checked && !app.control("priority", "a").disabled);
  assert.deepStrictEqual(app.writes, [patch("a", { vpn_auto: true })]);
  app.edit("candidate", "a", false);
  assert.strictEqual(app.control("priority", "a").value, "0");
  app.edit("candidate", "a", true);
  assert.ok(!app.timer, "Returning to the original intent cancels the unsent edit");
  app.beforeWrite = null;
  app.edit("priority", "a", 0);
  await app.flush();
  assert.deepStrictEqual(app.writes, [patch("a", { vpn_auto: true }), patch("a", { vpn_auto_priority: 0 }, autoBase(true, 1, "auto"))]);
  app.edit("candidate", "a", false);
  await app.flush();
  app.edit("candidate", "a", true);
  assert.strictEqual(app.control("priority", "a").value, "0", "Manual zero survives an Auto toggle");
}

{
  const a = server("custom:a", { global_list: false }, { kind: "custom_https_proxy", selectable: false });
  const b = server("b");
  const app = await editor([a, b]);
  app.select("custom:a");
  app.edit("visible", "custom:a", true);
  assert.ok(app.nodes.autolistApplyCurrent.disabled, "Unconfirmed visibility cannot authorize fixed Apply");
  a.preferences.vpn_auto = true;
  b.preferences.global_list = false;
  app.refresh();
  await nextTurn();
  assert.ok(app.control("visible", "custom:a").checked && !app.control("visible", "b").checked);
  await app.flush();
  assert.deepStrictEqual(app.writes, [patch("custom:a", { global_list: true })]);
  assert.ok(app.control("candidate", "custom:a").checked && !app.nodes.autolistApplyCurrent.disabled);
}

{
  const a = server("a");
  const app = await editor([a, server("b")]);
  app.edit("visible", "a", false);
  app.edit("visible", "b", false);
  a.preferences.global_list = false; // Another editor already satisfied A before the forced GET.
  app.beforeWrite = () => { a.preferences.global_list = true; };
  await app.flush();
  assert.deepStrictEqual(app.writes, [patch("b", { global_list: false })]);
  assert.match(app.nodes.autolistPreferenceMessage.textContent, /In UI.*changed or is unavailable/);
  assert.ok(!app.timer && a.preferences.global_list);
  await app.nodes.autolistRetry.click();
  assert.strictEqual(app.writes.length, 1, "Do not overwrite a later reversal of an already matched field");
}

{
  const app = await editor([server("a", { vpn_auto: true, vpn_auto_priority_origin: "manual" })]);
  const refresh = Promise.withResolvers(), saving = Promise.withResolvers();
  app.nextRead = refresh.promise;
  app.refresh();
  const input = app.control("priority", "a");
  app.edit("priority", "a", "-", "input");
  assert.ok(!app.timer && input.value === "-");
  app.edit("priority", "a", 1, "input");
  assert.strictEqual(app.control("priority", "a"), input, "Typing must not replace the focused input");
  const tryAutoOff = () => {
    const auto = app.control("candidate", "a");
    assert.ok(auto.disabled, "Auto is locked until the priority is confirmed or cancelled");
    auto.disabled = false; // Even a forced event cannot combine priority and Auto-off.
    auto.checked = false;
    app.emit("change", auto);
  };
  tryAutoOff();
  refresh.resolve();
  await nextTurn();
  assert.strictEqual(app.control("priority", "a").value, "1", "Refresh before blur must keep the typed value");
  const timer = app.timer;
  app.edit("priority", "a", 1);
  assert.strictEqual(app.timer, timer, "The following change must not reschedule a captured input");
  app.beforeWrite = () => saving.promise;
  const done = app.flush();
  await nextTurn();
  tryAutoOff();
  saving.resolve();
  await done;
  assert.ok(!app.timer && !app.control("candidate", "a").disabled && app.control("candidate", "a").checked);
  assert.deepStrictEqual(app.writes, [patch("a", { vpn_auto_priority: 1 }, autoBase(true, 0, "manual"))]);
  app.edit("candidate", "a", false);
  assert.strictEqual(app.control("priority", "a").value, "1", "Confirmed manual one survives Auto-off");
}

const pausedEditor = () => editor([server("a", { vpn_auto: true, vpn_auto_priority: -1 }, { auto_eligible: false }), server("b")]);
for (const invalid of ["", "-", "20"]) {
  const app = await pausedEditor();
  app.edit("priority", "a", 2, "input");
  app.edit("priority", "a", invalid, "input");
  assert.ok(!app.timer && !app.control("candidate", "a").disabled, "An invalid edit withdraws the digit immediately");
  assert.strictEqual(app.control("priority", "a").value, invalid);
  app.edit("priority", "a", invalid);
  assert.strictEqual(app.control("priority", "a").value, "-1");
  app.edit("visible", "b", false);
  app.edit("priority", "a", 2, "input");
  const timer = app.timer;
  app.edit("priority", "a", invalid, "input");
  assert.strictEqual(app.timer, timer, "Withdrawal must not reschedule an independent edit");
  await app.flush();
  assert.deepStrictEqual(app.writes, [patch("b", { global_list: false })]);
  app.edit("priority", "a", 3, "input");
  app.edit("priority", "a", 3);
  await app.flush();
  assert.deepStrictEqual(app.writes, [patch("b", { global_list: false }), patch("a", { vpn_auto_priority: 3 }, autoBase(true, -1))]);
  assert.ok(!app.timer);
}

for (const phase of ["pre-read", "discard", "patch"]) {
  const app = await pausedEditor();
  const late = Promise.withResolvers();
  if (phase === "patch") app.beforeWrite = () => late.promise;
  else app.nextRead = late.promise;
  app.edit("priority", "a", 2, "input");
  if (phase === "pre-read") app.edit("visible", "b", false);
  const done = phase === "discard" ? app.nodes.autolistDiscard.click() : app.flush();
  await nextTurn();
  app.edit("priority", "a", "", "input");
  assert.strictEqual(app.control("candidate", "a").disabled, phase === "patch");
  late.resolve();
  await done;
  assert.ok(!app.timer && app.nodes.autolistPreferences.hidden && !app.control("candidate", "a").disabled);
  assert.strictEqual(app.control("priority", "a").value, phase === "patch" ? "2" : "-1");
  assert.deepStrictEqual(app.writes, phase === "patch" ? [patch("a", { vpn_auto_priority: 2 }, autoBase(true, -1))]
    : phase === "pre-read" ? [patch("b", { global_list: false })] : []);
}

for (const drift of [{ vpn_auto_priority: 4 }, { vpn_auto_priority_origin: "manual" }, { vpn_auto: false }, null]) {
  const row = server("a", { vpn_auto: true, vpn_auto_priority: 1, vpn_auto_priority_origin: "auto" });
  const app = await editor([row]);
  app.edit("priority", "a", 3);
  if (drift) Object.assign(row.preferences, drift); else app.rows = [];
  await app.flush();
  assert.match(app.nodes.autolistPreferenceMessage.textContent, /Priority.*changed or is unavailable/);
  assert.ok(!app.timer && !app.nodes.autolistDiscard.hidden);
  await app.nodes.autolistRetry.click();
  await app.nodes.autolistDiscard.click();
  assert.deepStrictEqual(app.writes, []);
  assert.ok(app.nodes.autolistPreferences.hidden);
  if (drift) assert.strictEqual(app.control("priority", "a").value, String(row.preferences.vpn_auto_priority));
}

{
  const app = await editor([server("a", { vpn_auto: true, vpn_auto_priority: -1 }, { auto_eligible: false }), server("b")]);
  const late = Promise.withResolvers();
  app.beforeWrite = (row) => row.server_id === "b" ? late.promise : null;
  app.edit("visible", "a", false);
  app.edit("visible", "b", false);
  const saving = app.flush();
  await nextTurn();
  app.edit("priority", "a", 2);
  late.reject(new Error("second PATCH failed"));
  await saving;
  assert.deepStrictEqual(app.invalidated, ["servers"]);
  assert.ok(!app.timer && !app.nodes.autolistRetry.hidden);
  assert.strictEqual(app.control("priority", "a").value, "2");
  app.beforeWrite = null;
  await app.nodes.autolistRetry.click();
  const hide = { global_list: false };
  assert.deepStrictEqual(app.writes, [patch("a", hide), patch("b", hide), patch("a", { vpn_auto_priority: 2 }, autoBase(true, -1)), patch("b", hide)]);
}

{
  const app = await editor([server("a")]);
  const late = Promise.withResolvers();
  app.beforeWrite = () => late.promise;
  app.edit("visible", "a", false);
  const saving = app.flush();
  await nextTurn();
  app.edit("visible", "a", true);
  late.resolve();
  await saving;
  await app.flush();
  assert.deepStrictEqual(app.writes, [patch("a", { global_list: false }), patch("a", { global_list: true })]);
}

for (const failure of ["readback", "server_id", "nested"]) {
  const app = await editor([server("a")]);
  app.alterReply = (saved) => {
    if (failure === "readback") app.initialError = true;
    else if (failure === "nested") saved.server.server_id = "b";
    else saved.server_id = "b";
  };
  app.edit("visible", "a", false);
  await app.flush();
  assert.ok(!app.nodes.autolistRetry.hidden && !app.timer);
  app.initialError = false;
  await app.nodes.autolistRetry.click();
  assert.deepStrictEqual(app.writes, [patch("a", { global_list: false })]);
  assert.ok(app.nodes.autolistPreferences.hidden);
}

for (const field of ["visible", "priority"]) {
  const base = autoBase(true, 1, "auto");
  const row = server("a", base);
  const app = await editor([row]);
  const visible = field === "visible";
  app.alterReply = (saved) => {
    if (visible) throw new Error("reply lost after write");
    saved.server.server_id = "other";
    row.preferences.global_list = false; // Independent of the priority group.
  };
  app.edit(field, "a", visible ? false : 3);
  await app.flush();
  assert.deepStrictEqual(app.reads, [false, true, true]);
  assert.match(app.nodes.autolistPreferenceMessage.textContent, /Not all changes were confirmed/);
  assert.ok(!app.nodes.autolistRetry.hidden && !app.nodes.autolistDiscard.hidden && !app.timer);
  assert.strictEqual(row.preferences.global_list, false);
  if (!visible) assert.strictEqual(row.preferences.vpn_auto_priority, 3);
  app.alterReply = null;
  if (visible) row.preferences.global_list = true;
  else Object.assign(row.preferences, base);
  await app.nodes.autolistRetry.click();
  assert.deepStrictEqual(app.reads, [false, true, true, true]);
  assert.deepStrictEqual(app.writes, [visible ? patch("a", { global_list: false })
    : patch("a", { vpn_auto_priority: 3 }, base)]);
  assert.match(app.nodes.autolistPreferenceMessage.textContent, visible
    ? /In UI.*changed or is unavailable/ : /Priority.*changed or is unavailable/);
  assert.ok(!app.timer && !app.nodes.autolistDiscard.hidden);
}

for (const outcome of ["lost", "ambiguous", "rejected", "conflict"]) {
  const row = server("a", autoBase(true, 1, "auto"));
  const app = await editor([row, server("b")]);
  const refused = outcome === "rejected" || outcome === "conflict";
  const late = Promise.withResolvers();
  app.beforeWrite = async () => {
    await late.promise;
    if (!refused) return;
    app.initialError = true;
    const code = outcome === "conflict" ? "SERVER_PREFERENCES_CONFLICT" : "FIXED_WORKFLOW_PENDING";
    const result = outcome === "conflict" ? { conflict_group: "global_list" }
      : { server_id: "a", ok: false, changed: false };
    throw Object.assign(new Error(code), { code, payload: { ok: false, data: { server_preferences: result } } });
  };
  app.alterReply = () => {
    app.initialError = true;
    if (outcome === "lost") throw new Error("reply lost");
    throw Object.assign(new Error("unconfirmed"), { status: 500, payload: { ok: false } });
  };
  app.edit("visible", "a", false);
  const saving = app.flush();
  await nextTurn();
  app.edit("priority", "a", 3); // Replaces the row edits but not the submitted visibility edit.
  app.edit("visible", "b", false);
  late.resolve();
  await saving;
  const hide = patch("a", { global_list: false });
  assert.deepStrictEqual(app.writes, [hide]);
  assert.strictEqual(row.preferences.global_list, refused);
  assert.deepStrictEqual(app.reads, [false, true, true]);
  app.initialError = false;
  app.beforeWrite = app.alterReply = null;
  if (refused) row.preferences.global_list = false; // Independent change, not our write.
  app.refresh();
  await nextTurn();
  assert.ok(!app.nodes.autolistRetry.hidden && !app.timer);
  assert.strictEqual(app.control("priority", "a").value, "3");
  assert.ok(!app.control("visible", "b").checked);
  row.preferences.global_list = true;
  await app.nodes.autolistRetry.click();
  if (refused) {
    assert.deepStrictEqual(app.writes, [hide,
      patch("a", { global_list: false, vpn_auto_priority: 3 }, { global_list: true, ...autoBase(true, 1, "auto") }),
      patch("b", { global_list: false })]);
    assert.ok(app.nodes.autolistPreferences.hidden);
  } else {
    assert.deepStrictEqual(app.reads, [false, true, true, false, true]);
    assert.deepStrictEqual(app.writes, [hide]);
    assert.match(app.nodes.autolistPreferenceMessage.textContent, /In UI.*changed or is unavailable/);
    assert.ok(row.preferences.global_list && !app.timer && !app.nodes.autolistDiscard.hidden);
  }
}

{
  const base = autoBase(true, 1, "auto");
  const row = server("a", base);
  const b = server("b");
  const app = await editor([row, b]);
  app.alterReply = () => { app.initialError = true; throw new Error("lost"); };
  app.edit("priority", "a", 3);
  app.edit("visible", "b", false);
  await app.flush();
  const priority = patch("a", { vpn_auto_priority: 3 }, base);
  assert.deepStrictEqual(app.writes, [priority]);
  app.initialError = false;
  app.alterReply = null;
  b.preferences.global_list = false;
  const late = Promise.withResolvers();
  app.nextRead = late.promise;
  app.refresh();
  app.edit("priority", "a", 4);
  app.edit("priority", "a", 3);
  late.resolve();
  await nextTurn();
  Object.assign(row.preferences, base);
  b.preferences.global_list = true;
  await app.nodes.autolistRetry.click();
  // Neither the replacement edit nor the unsent neighbor inherited the uncertain write.
  assert.deepStrictEqual(app.writes, [priority, priority, patch("b", { global_list: false })]);
  assert.ok(app.nodes.autolistPreferences.hidden);
}

for (const reason of ["refused", "origin", "unsupported", "replaced"]) {
  const base = autoBase(true, 1, "auto");
  const row = server("a", base);
  const app = await editor([row, server("b")]);
  const late = reason === "replaced" ? Promise.withResolvers() : null;
  if (reason === "refused") app.beforeWrite = () => { throw new Error("refused before write"); };
  else app.alterReply = () => {
    if (reason === "origin") row.preferences.vpn_auto_priority_origin = "auto";
    if (reason === "unsupported") delete row.preferences_version_supported;
    if (late) app.nextRead = late.promise;
    throw new Error("reply lost");
  };
  app.edit("priority", "a", 3);
  app.edit("visible", "b", false);
  const saving = app.flush();
  if (late) {
    await nextTurn();
    assert.deepStrictEqual(app.reads, [false, true, true]);
    app.edit("priority", "a", 4);
    app.edit("priority", "a", 3); // Same digit, new draft while the old readback is pending.
    late.resolve();
  }
  await saving;
  const priority = patch("a", { vpn_auto_priority: 3 }, base);
  assert.deepStrictEqual(app.writes, [priority]);
  assert.ok(!app.nodes.autolistRetry.hidden && !app.timer);
  app.beforeWrite = app.alterReply = null;
  row.preferences_version_supported = true;
  Object.assign(row.preferences, base);
  await app.nodes.autolistRetry.click();
  assert.deepStrictEqual(app.writes, [priority, priority, patch("b", { global_list: false })]);
  assert.ok(app.nodes.autolistPreferences.hidden);
}

{
  const app = await editor([server("a")]);
  app.edit("visible", "a", false);
  const late = Promise.withResolvers();
  app.nextRead = late.promise;
  const cancel = app.nodes.autolistDiscard.click();
  app.edit("candidate", "a", true);
  late.resolve();
  await cancel;
  assert.ok(app.control("visible", "a").checked && app.control("candidate", "a").checked);
  await app.flush();
  assert.deepStrictEqual(app.writes, [patch("a", { vpn_auto: true })]);
}

{
  const old = server("old");
  delete old.preferences_version_supported;
  const app = await editor([old, server("new")]);
  assert.ok(app.control("candidate", "old").disabled && app.control("visible", "old").disabled);
  assert.strictEqual(Number(app.nodes.autoTimeout.value), 900);
  app.edit("visible", "new", false);
  delete app.rows[1].preferences_version_supported;
  await app.flush();
  assert.ok(!app.timer && !app.writes.length);
}

for (const stage of ["pre-read", "patch", "post-read"]) {
  const row = server("a", autoBase(true, 1, "auto"));
  const app = await editor([row]);
  app.edit("visible", "a", false);
  app.edit("candidate", "a", false);
  const changeOrigin = () => { row.preferences.vpn_auto_priority_origin = "manual"; };
  if (stage === "pre-read") changeOrigin();
  if (stage === "patch") app.beforeWrite = () => {
    changeOrigin();
    const code = "SERVER_PREFERENCES_CONFLICT";
    throw Object.assign(new Error("conflict"), { status: 200, code,
      payload: { ok: false, error: { code }, data: { server_preferences: {
        ok: false, changed: false, conflict_group: "vpn_auto",
      } } } });
  };
  if (stage === "post-read") app.alterReply = changeOrigin;
  await app.flush();
  assert.deepStrictEqual(app.writes, stage === "pre-read" ? [] : [
    patch("a", { global_list: false, vpn_auto: false }, { global_list: true, ...autoBase(true, 1, "auto") }),
  ]);
  assert.match(app.nodes.autolistPreferenceMessage.textContent, /changed or is unavailable/);
  assert.ok(!app.timer && !app.nodes.autolistDiscard.hidden);
  assert.ok(!app.control("candidate", "a").checked && !app.control("visible", "a").checked);
  if (stage !== "post-read") assert.strictEqual(row.preferences.global_list, true);
}

{
  const row = server("a");
  const app = await editor([row]);
  app.edit("candidate", "a", true);
  row.preferences.global_list = false;
  await app.flush();
  assert.deepStrictEqual(app.writes, [patch("a", { vpn_auto: true })]);
  assert.ok(!app.timer && !app.control("visible", "a").checked);
  assert.strictEqual(app.control("priority", "a").value, "1");
}

{
  const row = server("a", autoBase(true, 1, "auto"));
  const app = await editor([row]);
  app.edit("priority", "a", 1, "input");
  await app.flush();
  assert.deepStrictEqual(app.writes, [patch("a", { vpn_auto_priority: 1 }, autoBase(true, 1, "auto"))]);
  app.edit("candidate", "a", false);
  assert.strictEqual(app.control("priority", "a").value, "1");
}

{
  const row = server("a", autoBase(true, 2, "manual"));
  const app = await editor([row]);
  app.edit("priority", "a", 1);
  Object.assign(row.preferences, autoBase(true, 1, "auto"));
  await app.flush();
  assert.match(app.nodes.autolistPreferenceMessage.textContent, /Priority.*changed or is unavailable/);
  assert.ok(!app.timer && !app.writes.length);
}

console.log("FWRouter exclusive VPN-auto subscription UI contract ok");
})().catch((error) => { console.error(error); process.exitCode = 1; });
