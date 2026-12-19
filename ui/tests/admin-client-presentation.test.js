const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const root = path.resolve(__dirname, "..");

global.window = global;
global.document = { documentElement: { dataset: { locale: "ru" } } };
global.FwrouterI18n = { t: (key) => key, locale: () => "ru" };
global.FwrouterUI = {
  escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (char) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[char]));
  },
  trafficMetricLabel(value) {
    return String(value || "");
  },
  formatTrafficBytes(value) {
    return `${Number(value || 0)} B`;
  },
  translateBackendMessage(value) {
    return String(value || "");
  },
};
vm.runInThisContext(
  fs.readFileSync(path.join(root, "static/js/fwrouter-labels.js"), "utf8"),
  { filename: "static/js/fwrouter-labels.js" },
);

vm.runInThisContext(
  fs.readFileSync(path.join(root, "static/js/fwrouter-settings-events.js"), "utf8"),
  { filename: "static/js/fwrouter-settings-events.js" },
);

vm.runInThisContext(
  fs.readFileSync(path.join(root, "static/js/fwrouter-admin-devices.js"), "utf8"),
  { filename: "static/js/fwrouter-admin-devices.js" },
);

function modeControl(inventory_role, override, supported_admin_modes) {
  const device = { id: "sample", name: "Sample", inventory_role, override, supported_admin_modes };
  const markup = FwrouterAdminDevices.renderAdminDeviceRows([device], String);
  const [, attributes, body] = markup.match(/<select ([^>]+)>([\s\S]*?)<\/select>/);
  const choices = [...body.matchAll(/<option value="([^"]*)"([^>]*)>/g)];
  const selected = choices.filter(([, , flags]) => flags.includes("selected"));
  assert.strictEqual(selected.length, 1, "Never rely on the browser's first-option default");
  assert.ok(attributes.includes(`data-initial-value="${selected[0][1]}"`));
  const targets = FwrouterAdminDevices.adminDeviceModeOptions(device);
  const enabled = choices.filter(([, , flags]) => !flags.includes("disabled")).map(([, value]) => value);
  const cancelOnly = enabled.filter((value) => !targets.includes(value));
  assert.deepStrictEqual(enabled, [...cancelOnly, ...targets]);
  return [selected[0][1], attributes.includes(" disabled"), targets, cancelOnly];
}

for (const role of ["lan_client", "external_network_source"]) {
  assert.deepStrictEqual(modeControl(role, "disabled"), ["DISABLED", false, ["GLOBAL", "DIRECT", "SELECTIVE", "VPN"], ["DISABLED"]]);
}
assert.deepStrictEqual(modeControl("host_runtime", "DIRECT"), ["DIRECT", false, ["DIRECT", "VPN"], []]);
assert.deepStrictEqual(modeControl("docker_runtime", "DIRECT", ["vpn", "disabled"]), ["DIRECT", false, ["VPN"], ["DIRECT"]]);
assert.deepStrictEqual(modeControl("router_core", "DIRECT"), ["DIRECT", true, ["DIRECT"], []]);
assert.deepStrictEqual(modeControl("lan_client", "VPN", []), ["VPN", true, [], []]);
for (const mode of [undefined, "", "NEW_POLICY"]) {
  assert.deepStrictEqual(modeControl("lan_client", mode), ["", true, [], []]);
}

const source = fs.readFileSync(path.join(root, "static/js/admin.js"), "utf8");
const projection = source.match(/effective_mode: ([^,\n]+),\s*mode_source: item\.mode_source/)?.[1];
assert.ok(projection, "Admin should project the recorded mode before rendering it");
const recordedMode = new Function("item", "adminDeviceMode", `return (${projection});`);
const translate = global.FwrouterI18n.t;
global.FwrouterI18n.t = (key, params) => key === "admin.devices.policy_line" ? `${params.policy} / ${params.current}` : key;
for (const [apply_state, recorded_applied_mode, expected] of [
  ["clean", "DIRECT", "mode.direct"], ["clean", null, "—"], ["pending", "DIRECT", "—"],
  ["failed", "DIRECT", "—"], ["clean", "OTHER", "—"], [undefined, "DIRECT", "—"],
]) {
  const item = { apply_state, recorded_applied_mode, desired_mode: "VPN", applied_mode: "VPN", effective_mode: "VPN" };
  const effective = recordedMode(item, FwrouterAdminDevices.adminDeviceMode);
  const row = FwrouterAdminDevices.renderAdminDeviceRows([{
    id: "system", inventory_role: "docker_runtime", override: "VPN", effective_mode: effective,
  }], String);
  assert.ok(row.includes(`mode.vpn / ${expected}`));
  assert.match(row, /data-initial-value="VPN"/, "The editor still starts from policy");
}
global.FwrouterI18n.t = translate;

const adminHtml = global.FwrouterAdminDevices.renderAdminVlessClientsHtml([{
  id: "client-1",
  email: "misha",
  subscription_url: "https://vpn.example.test/s/misha?token=secret",
  local_name: "Misha",
  enabled: true,
  implementation_kind: "xray",
  last_seen: "2026-09-29T12:34:56.123456Z",
}]);

assert.match(adminHtml, />\s*\/s\/misha · admin\.devices\.enabled/);
assert.ok(adminHtml.includes('title="https://vpn.example.test/s/misha?token=secret"'));
assert.ok(!adminHtml.includes(">https://vpn.example.test/s/misha?token=secret"));
assert.match(adminHtml, /<div class="device-row__last-seen"><time data-admin-vless-last-seen datetime="2026-09-29T12:34:56\.123Z">\d{2}\.\d{2}\.\d{2} \d{2}:\d{2}:\d{2}<\/time><\/div>/);
assert.ok(
  adminHtml.indexOf('class="device-title"') < adminHtml.indexOf('class="device-row__last-seen"')
    && adminHtml.indexOf('class="device-row__last-seen"') < adminHtml.indexOf('class="muted mono device-row__meta"'),
  "External-client timestamp must be the second line, directly after the title and before technical metadata.",
);
assert.doesNotMatch(adminHtml, /Enabled[^<]*2026-09-29T/);
assert.doesNotMatch(adminHtml, /12:34:56\.123456Z/);

global.FwrouterI18n.locale = () => "en";
const englishTimestamp = global.FwrouterAdminDevices.renderAdminVlessClientsHtml([{
  id: "client-en",
  email: "en",
  enabled: true,
  last_seen: "2026-09-29 12:34:56.987654",
}]);
assert.match(englishTimestamp, /<time data-admin-vless-last-seen datetime="2026-09-29T12:34:56\.987Z">\d{2}\.\d{2}\.\d{2} \d{2}:\d{2}:\d{2}<\/time>/);
assert.doesNotMatch(englishTimestamp, /2026-09-29 12:34:56\.987654/);

const missingTimestamp = global.FwrouterAdminDevices.renderAdminVlessClientsHtml([{
  id: "client-no-time",
  email: "no-time",
  enabled: true,
}]);
assert.match(missingTimestamp, /<time data-admin-vless-last-seen>time\.no_observation<\/time>/);

const adminPathHtml = global.FwrouterAdminDevices.renderAdminVlessClientsHtml([{
  id: "client-2",
  email: "alice",
  subscription_path: "/s/alice",
  local_name: "Alice",
  enabled: true,
  implementation_kind: "xray",
}]);

assert.match(adminPathHtml, />\s*\/s\/alice · admin\.devices\.enabled/);
assert.doesNotMatch(adminPathHtml, />\s*alice · admin\.devices\.enabled/);

const css = fs.readFileSync(path.join(root, "static/css/admin-view.css"), "utf8");
assert.match(
  css,
  /@media \(max-width: 760px\)[\s\S]*html\[data-view="admin"\] #admin-top \.server-matrix \{[\s\S]*overflow:\s*hidden/,
  "Admin mobile server matrix should not rely on horizontal table scrolling.",
);
assert.match(css, /\.device-row__last-seen\s*\{[\s\S]*white-space:\s*nowrap[\s\S]*text-overflow:\s*ellipsis/);
assert.match(
  css,
  /@media \(max-width: 760px\)[\s\S]*\.server-matrix__head,[\s\S]*\.server-matrix__body \{[\s\S]*min-width:\s*0;[\s\S]*width:\s*100%/,
  "Admin mobile server matrix body should fit its container.",
);
assert.match(
  css,
  /@media \(max-width: 520px\)[\s\S]*\.server-matrix__name \.picklist__badge \{[\s\S]*display:\s*none/,
  "Admin narrow mobile rows may hide secondary badges.",
);
assert.match(
  css,
  /#admin-top \.server-matrix__name \.admin-server-current-slot \.picklist__badge\s*\{[\s\S]*display:\s*inline-flex/,
  "The current-server badge remains visible in its reserved slot on narrow screens.",
);

const settingsInventorySource = fs.readFileSync(path.join(root, "static/js/fwrouter-settings-inventory.js"), "utf8");
assert.match(
  settingsInventorySource,
  /const subscriptionUrl = String\(client\.subscription_url \|\| ""\)\.trim\(\);[\s\S]*\? \(subscriptionUrl \|\| connectionUri \|\| client\.subscription_path \|\| subjectId\)/,
  "Settings external client rows should still prefer the subscription URL/path presentation.",
);

for (const render of [
  (metrics) => global.FwrouterAdminDevices.renderAdminVlessClientsHtml([{
    id: "metrics-client", enabled: true, traffic_panel_metrics: metrics,
  }]),
  (metrics) => global.FwrouterAdminDevices.renderAdminDeviceRows([{
    subject_id: "metrics-device", traffic_panel_metrics: metrics,
  }], (hostname) => String(hostname || "")),
]) {
  const unknown = render([{ bytes: null, available: false }]);
  assert.match(unknown, /<strong class="mono">—<\/strong>/);
  assert.doesNotMatch(unknown, /<strong class="mono">0 B<\/strong>/);
  assert.match(render([{ bytes: 0, available: true }]), /<strong class="mono">0 B<\/strong>/);
  assert.match(render([{ bytes: 42 }]), /<strong class="mono">42 B<\/strong>/);
  assert.match(render([{ bytes: 42, available: false }]), /<strong class="mono">—<\/strong>/);
  assert.match(render([]), /<strong class="mono">—<\/strong>/);
}

console.log("fwrouter admin client presentation contract ok");
