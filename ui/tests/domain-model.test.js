const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const root = path.resolve(__dirname, "..");

global.window = global;
global.document = {
  documentElement: {
    dataset: { locale: "en" },
    lang: "en",
    style: { setProperty: () => {} },
  },
  addEventListener: () => {},
  querySelectorAll: () => [],
};
global.FwrouterUI = {
  escapeHtml: (value) => String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;"),
  trafficMetricLabel: (item) => item?.label || item?.key || String(item || ""),
  formatTrafficBytes: (value) => `${Number(value || 0)} B`,
};
global.FwrouterSettingsEvents = {
  formatTs: (value) => String(value || ""),
  freshnessFor: (value) => ({ state: "unknown", text: value ? String(value) : "no observation" }),
};

function loadScript(relativePath) {
  const source = fs.readFileSync(path.join(root, relativePath), "utf8");
  vm.runInThisContext(source, { filename: relativePath });
}

loadScript("static/js/fwrouter-i18n.js");
loadScript("static/js/fwrouter-labels.js");
loadScript("static/js/fwrouter-settings-inventory.js");

const labels = global.FwrouterLabels;
const inventory = global.FwrouterSettingsInventory;

assert.strictEqual(labels.subjectDomainCategory({ inventory_role: "vless_client", implementation_kind: "xray" }), "external_client");
assert.strictEqual(labels.settingsSubjectKindLabel("xray"), "External client");
assert.strictEqual(labels.implementationLabel({ implementation_kind: "xray" }), "Xray/VLESS");

assert.strictEqual(labels.subjectDomainCategory({ inventory_role: "external_network_source", implementation_kind: "demo_mesh" }), "external_network_source");
assert.strictEqual(labels.settingsSubjectKindLabel("external_network_client"), "Network source");
assert.strictEqual(labels.subjectDomainCategory({ subject_type: "external_network_client", implementation_kind: "demo_mesh" }), "external_network_source");
assert.strictEqual(labels.implementationLabel({ implementation_kind: "demo_mesh" }), "demo_mesh");
assert.strictEqual(labels.implementationLabel({ implementation_kind: "demo_mesh", implementation_label: "Demo Mesh" }), "Demo Mesh");
assert.strictEqual(labels.implementationLabel({}), "");
assert.strictEqual(labels.implementationLabel({ implementation_kind: "constructor" }), "constructor");

assert.strictEqual(labels.subjectDomainCategory({ inventory_role: "docker_runtime", implementation_kind: "docker" }), "service");
assert.strictEqual(labels.settingsSubjectKindLabel("docker_runtime"), "Service");
assert.strictEqual(labels.settingsSubjectKindLabel("router_core"), "System");
assert.strictEqual(global.FwrouterI18n.t("display.system.title.mihomo"), "VPN connection");
assert.strictEqual(global.FwrouterI18n.t("display.system.title.external_network_source"), "Network sources");

const serviceRow = (inventory_role, desired_mode, supported_admin_modes) =>
  inventory.renderSettingsClientsHtml([{
    subject_id: "system", inventory_role, desired_mode, supported_admin_modes,
    display_name: "System fallback", alias: null, is_active: true,
  }]);
const core = serviceRow("router_core", "direct", ["direct", "disabled", "vpn"]);
assert.doesNotMatch(core, /data-settings-power-toggle|data-mode="(?:vpn|disabled)"/);
assert.match(core, /data-settings-mode-trigger="system" disabled/);
assert.match(core, /data-settings-alias-for="system"\s+value=""\s+placeholder="System fallback"/);
const docker = serviceRow("docker_runtime", "disabled", ["disabled", "vpn", "direct", "global"]);
assert.match(docker, /data-restore-mode="direct"/);
assert.match(docker, /data-mode="direct"/);
assert.doesNotMatch(docker, /data-mode="global"/);
assert.match(serviceRow("host_runtime", "direct"), /data-mode="vpn"/);
assert.doesNotMatch(serviceRow("docker_runtime", "disabled", ["vpn", "disabled"]), /data-mode="direct"|data-restore-mode="direct"/);
for (const unsupported of [[], null, "vpn"]) {
  assert.doesNotMatch(serviceRow("host_runtime", "direct", unsupported), /data-settings-power-toggle|data-mode="/);
}

const recordedRow = (fields) => inventory.renderSettingsClientsHtml([{
  subject_id: "system", inventory_role: "docker_runtime", desired_mode: "VPN", committed_desired_mode: "VPN",
  applied_mode: "VPN", effective_mode: "VPN", is_active: true, ...fields,
}]);
for (const [apply_state, recorded_applied_mode, expected] of [
  ["clean", "DIRECT", "Direct"], ["clean", null, "—"], ["pending", "DIRECT", "—"],
  ["failed", "DIRECT", "—"], ["clean", "UNKNOWN", "—"], [undefined, "DIRECT", "—"],
]) {
  const row = recordedRow({ apply_state, recorded_applied_mode });
  assert.match(row, new RegExp(`Recorded applied mode</span>\\s*<strong >${expected}<`));
  assert.match(row, /Policy<\/span>\s*<strong >VPN</);
  assert.match(row, /data-settings-mode-original="vpn"/);
}
const aggregateMode = recordedRow({ inventory_role: "vless_client", implementation_kind: "xray", is_aggregate: true,
  apply_state: "clean", recorded_applied_mode: "DIRECT", mode_support_state: "mixed" });
assert.match(aggregateMode, /Recorded applied mode<\/span>\s*<strong >—</);
assert.match(aggregateMode, /Policy<\/span>\s*<strong >Mixed profile modes</);
assert.match(aggregateMode, /data-settings-mode-original="mixed"/);

const singleXrayMode = recordedRow({
  subject_id: "xray:alice", client_id: "alice", inventory_role: "vless_client", implementation_kind: "xray",
  desired_mode: "ENABLED", committed_desired_mode: "ENABLED", applied_mode: "ENABLED",
  apply_state: "clean", recorded_applied_mode: "ENABLED",
});
assert.match(singleXrayMode, /Recorded applied mode<\/span>\s*<strong >Enabled</);
assert.match(singleXrayMode, /Policy<\/span>\s*<strong >VPN</);
assert.match(singleXrayMode, /data-settings-mode-original="vpn"/);

const html = inventory.renderSettingsClientsHtml([
  {
    subject_id: "xray:alice",
    inventory_role: "vless_client",
    implementation_kind: "xray",
    display_name: "Alice",
    client_id: "alice",
    is_active: true,
    desired_mode: "direct",
    applied_mode: "direct",
    traffic_month: {},
  },
  {
    subject_id: "demo:node",
    inventory_role: "external_network_source",
    implementation_kind: "demo_mesh",
    implementation_label: "Demo Mesh",
    display_name: "Node",
    is_active: true,
    desired_mode: "global",
    applied_mode: "global",
    traffic_month: {},
  },
  {
    subject_id: "docker:svc",
    inventory_role: "docker_runtime",
    implementation_kind: "docker",
    display_name: "Service",
    is_active: true,
    desired_mode: "direct",
    applied_mode: "direct",
    traffic_month: {},
  },
], { hiddenSubjectIds: new Set(), trafficPreferences: {} });

assert.match(html, /External client/);
assert.match(html, /Network source/);
assert.match(html, /Service/);
assert.match(html, /Implementation/);
assert.match(html, /Xray\/VLESS/);
assert.match(html, /Demo Mesh/);
assert.doesNotMatch(html, /\[object Object\]/);
assert.doesNotMatch(html, /Vless client/i);
assert.doesNotMatch(html, /Xray client/i);
assert.doesNotMatch(html, /Docker runtime/i);

// Monthly directions are independent of aggregate quality and client activity.
const dockerMetrics = (traffic_month, traffic_state) => {
  const row = inventory.renderSettingsClientsHtml([{
    subject_id: "docker:svc", inventory_role: "docker_runtime", implementation_kind: "docker",
    desired_mode: "direct", is_active: true, traffic_month, traffic_state,
    traffic_available: false, traffic_total_quality: "partial_or_unobserved", observation: { stale: true },
  }], { trafficDrafts: new Map([["docker:svc", { selected: ["vpn_tx_bytes"] }]]) });
  const choices = [...row.matchAll(/data-metric="([^"]+)"\s+aria-pressed="([^"]+)"[^>]*>[\s\S]*?<strong class="mono">([^<]+)<\/strong>/g)];
  assert.deepStrictEqual(choices.filter(([, , active]) => active === "true").map(([, key]) => key), ["vpn_tx_bytes"]);
  return Object.fromEntries(choices.map(([, key, , value]) => [key, value]));
};
const directions = { direct_rx_bytes: 42, direct_tx_bytes: 0, vpn_rx_bytes: null };
const missing = { direct_rx_bytes: "—", direct_tx_bytes: "—", vpn_rx_bytes: "—", vpn_tx_bytes: "—" };
assert.deepStrictEqual(dockerMetrics(directions, "available"), { ...missing, direct_rx_bytes: "42 B", direct_tx_bytes: "0 B" });
assert.deepStrictEqual(dockerMetrics({}, "available"), missing);
assert.deepStrictEqual(dockerMetrics({ direct_rx_bytes: -1, vpn_tx_bytes: "0" }, "available"), missing);
assert.deepStrictEqual(dockerMetrics(directions, "stale"), missing);
assert.deepStrictEqual(dockerMetrics(directions, "unavailable"), missing);

const disabledSubscription = {
  subject_id: "xray-subscription:sub-profile",
  subject_ids: ["xray:profile-server"],
  inventory_role: "vless_client",
  implementation_kind: "xray",
  display_name: "Disabled profile",
  aggregate_kind: "xray_subscription",
  subscription_enabled: false,
  enabled: false,
  runtime_present: true,
  is_active: false,
  desired_mode: "enabled",
  applied_mode: "enabled",
  traffic_month: {},
};
global.FwrouterI18n.applyLocale("en", { emit: false });
const disabledEnglish = inventory.renderSettingsClientsHtml(
  [disabledSubscription],
  { hiddenSubjectIds: new Set(), trafficPreferences: {} },
);
assert.match(disabledEnglish, /Subscription/);
assert.match(disabledEnglish, /Disabled/);

global.FwrouterI18n.applyLocale("ru", { emit: false });
const disabledRussian = inventory.renderSettingsClientsHtml(
  [disabledSubscription],
  { hiddenSubjectIds: new Set(), trafficPreferences: {} },
);
assert.match(disabledRussian, /Подписка/);
assert.match(disabledRussian, /Отключена/);
global.FwrouterI18n.applyLocale("en", { emit: false });

const externalAction = inventory.settingsClientActionAdapter({
  subject_id: "xray:alice",
  inventory_role: "vless_client",
  implementation_kind: "xray",
  client_id: "alice",
});
assert.deepStrictEqual(externalAction, {
  action: "xray_client",
  domain_category: "external_client",
  id: "alice",
});

console.log("fwrouter UI domain model mappings ok");
