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
  dispatchEvent: () => true,
  querySelectorAll: () => [],
};
global.FwrouterUI = {
  escapeHtml(value) {
    return String(value || "").replace(/[&<>"']/g, (char) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[char]));
  },
  countryCodeToFlagEmoji(code) {
    return String(code || "").toUpperCase();
  },
  flagEmojiToCountryCode() {
    return "";
  },
  stripLeadingFlagEmoji(value) {
    return String(value || "");
  },
};
global.FwrouterPingSelect = {
  renderFlaggedName(value) {
    return `<span>${global.FwrouterUI.escapeHtml(value)}</span>`;
  },
};
global.Image = function Image() {};
vm.runInThisContext(
  fs.readFileSync(path.join(root, "static/js/fwrouter-user-servers.js"), "utf8"),
  { filename: "static/js/fwrouter-user-servers.js" },
);

vm.runInThisContext(
  fs.readFileSync(path.join(root, "static/js/fwrouter-i18n.js"), "utf8"),
  { filename: "static/js/fwrouter-i18n.js" },
);
vm.runInThisContext(
  fs.readFileSync(path.join(root, "static/js/fwrouter-admin-autolist.js"), "utf8"),
  { filename: "static/js/fwrouter-admin-autolist.js" },
);

const html = global.FwrouterAdminAutolist.renderAdminServerName("Proxy не заходить", {
  kind: "custom_https_proxy",
});

assert.match(html, /picklist__label--proxy/);
assert.match(html, /admin-server-label/);
assert.match(html, /title="Proxy не заходить"/);
assert.match(html, />Proxy не заходить</);

const plainName = global.FwrouterAdminAutolist.renderAdminServerName("A very long unflagged server name that must be clipped");
assert.match(plainName, /admin-server-label/);
assert.match(plainName, /admin-server-icon-slot/);
assert.match(plainName, /picklist__label-text/);
assert.match(global.FwrouterAdminAutolist.renderAdminServerName("EE Estonia"), /picklist__flag-wrap admin-server-icon-slot/);
assert.match(global.FwrouterAdminAutolist.renderAdminServerName("Proxy custom"), /admin-server-icon-slot/);

assert.doesNotThrow(() => {
  const table = global.FwrouterAdminAutolist.renderAutolistTableHtml(["srv-manual"], {
    currentCandidates: ["srv-manual"],
    currentHiddenUser: [],
    currentPriorities: { "srv-manual": -1 },
    autolistServerMeta: new Map([[
      "srv-manual",
      {
        label: "Proxy не заходить",
        kind: "custom_https_proxy",
        globalList: true,
        topology: { healthStatus: "usable", usableMembers: 1, totalMembers: 1 },
      },
    ]]),
    adminCurrentProxy: "Proxy не заходить",
  });
assert.match(table, /Proxy не заходить/);
assert.match(table, /data-auto-current-badge/);
assert.match(table, /admin-server-current-slot[\s\S]*data-auto-current-badge/);
  assert.match(table, /value="-1"/);
  assert.match(table, /admin-server-health--healthy/);
  assert.match(table, />1\/1</);
  assert.doesNotMatch(table, />Availability:|available 1\/1/);
});

const layoutRows = global.FwrouterAdminAutolist.renderAutolistTableHtml(
  ["healthy", "unknown", "failed", "proxy", "current", "priority-0", "priority-1"],
  {
    adminCurrentServerId: "current",
    currentCandidates: ["healthy", "unknown", "failed", "proxy", "current", "priority-0", "priority-1"],
    currentPriorities: { healthy: 1, unknown: 0, failed: -1, proxy: -1, current: 0, "priority-0": 0, "priority-1": 1 },
    autolistDelays: new Map([["healthy", 87], ["proxy", 211]]),
    autolistStatuses: new Map([["healthy", "usable"], ["unknown", "unknown"], ["failed", "unavailable"], ["proxy", "healthy"]]),
    autolistServerMeta: new Map([
      ["healthy", { label: "EE Estonia", countryCode: "ee", topology: { healthStatus: "usable", usableMembers: 1, totalMembers: 9 } }],
      ["unknown", { label: "A server name long enough to need a single-line ellipsis in the narrow list", topology: { healthStatus: "unknown", usableMembers: 0, totalMembers: 0 } }],
      ["failed", { label: "NO Norway", topology: { healthStatus: "unavailable", usableMembers: 0, totalMembers: 1 } }],
      ["proxy", { label: "Proxy custom", kind: "custom_https_proxy", topology: { healthStatus: "usable", usableMembers: 2, totalMembers: 2 } }],
      ["current", { label: "Current server", topology: { healthStatus: "usable", usableMembers: 1, totalMembers: 1 } }],
      ["priority-0", { label: "France", topology: { healthStatus: "unknown", usableMembers: 0, totalMembers: 1 } }],
      ["priority-1", { label: "Japan", topology: { healthStatus: "usable", usableMembers: 1, totalMembers: 1 } }],
    ]),
  },
);
assert.strictEqual((layoutRows.match(/admin-server-icon-slot/g) || []).length, 7);
assert.strictEqual((layoutRows.match(/admin-server-topology__health-slot/g) || []).length, 7);
assert.strictEqual((layoutRows.match(/admin-server-topology__toggle-slot/g) || []).length, 7);
assert.match(layoutRows, /data-auto-server-row="unknown"[\s\S]*?A server name long enough/);
assert.match(layoutRows, /data-auto-server-row="failed"[\s\S]*?Error/);
assert.match(layoutRows, /data-auto-server-row="healthy"[\s\S]*?87 ms/);
assert.match(layoutRows, /data-auto-server-row="proxy"[\s\S]*?Proxy custom/);
assert.match(layoutRows, /class="[^\"]*is-current[^\"]*" data-auto-server-row="current"|data-auto-server-row="current"[^>]*class="[^\"]*is-current/);
assert.match(layoutRows, /data-auto-server-row="failed"[\s\S]*?value="-1"[\s\S]*?data-auto-priority="failed"/);
assert.match(layoutRows, /data-auto-server-row="priority-0"[\s\S]*?value="0"[\s\S]*?data-auto-priority="priority-0"/);
assert.match(layoutRows, /data-auto-server-row="priority-1"[\s\S]*?value="1"[\s\S]*?data-auto-priority="priority-1"/);
global.FwrouterI18n.setLocale("ru");
const layoutRowsRu = global.FwrouterAdminAutolist.renderAutolistTableHtml(["current"], {
  adminCurrentServerId: "current",
  currentCandidates: ["current"],
  autolistServerMeta: new Map([["current", { label: "EE Estonia", countryCode: "ee" }]]),
});
assert.match(layoutRowsRu, /admin-server-icon-slot/);
assert.match(layoutRowsRu, /admin-server-current-slot[\s\S]*сейчас/);
global.FwrouterI18n.setLocale("en");

const canonicalCurrentRows = global.FwrouterAdminAutolist.renderAutolistTableHtml(
  ["server-id-a", "server-id-b"],
  {
    adminCurrentProxy: "Duplicate display name",
    adminCurrentServerId: "server-id-b",
    autolistServerMeta: new Map([
      ["server-id-a", { label: "Duplicate display name" }],
      ["server-id-b", { label: "Duplicate display name" }],
    ]),
  },
);
assert.match(canonicalCurrentRows, /data-auto-server-row="server-id-b"[^>]*class="[^"]*is-current|class="[^"]*is-current[^"]*" data-auto-server-row="server-id-b"/);
assert.doesNotMatch(canonicalCurrentRows, /data-auto-server-row="server-id-a"[^>]*class="[^"]*is-current|class="[^"]*is-current[^"]*" data-auto-server-row="server-id-a"/);
assert.strictEqual(global.FwrouterAdminAutolist.isConfirmedGlobalAuto("", "auto"), false);
assert.strictEqual(global.FwrouterAdminAutolist.isConfirmedGlobalAuto(undefined, "auto"), false);
assert.strictEqual(global.FwrouterAdminAutolist.isConfirmedGlobalAuto("FIXED", "auto"), false);
assert.strictEqual(global.FwrouterAdminAutolist.isConfirmedGlobalAuto("AUTO", "manual"), false);
assert.strictEqual(global.FwrouterAdminAutolist.isConfirmedGlobalAuto("AUTO", "auto"), true);

const providerManagedLegacyEn = global.FwrouterAdminAutolist.renderAutolistTableHtml([
  "legacy-source-server-one",
  "legacy-source-server-two",
], {
  currentCandidates: [],
  currentPriorities: { "legacy-source-server-one": 2, "legacy-source-server-two": 1 },
  autolistServerMeta: new Map([
    ["legacy-source-server-one", {
      label: "🇳🇴 Norway Oslo",
      providerManagedLegacy: true,
      topology: { totalMembers: 12 },
    }],
    ["legacy-source-server-two", {
      label: "🇸🇪 Sweden Stockholm",
      providerManagedLegacy: true,
    }],
  ]),
});
for (const [id, label] of [
  ["legacy-source-server-one", "Norway Oslo"],
  ["legacy-source-server-two", "Sweden Stockholm"],
]) {
  const start = providerManagedLegacyEn.indexOf(`data-auto-server-row="${id}"`);
  const next = providerManagedLegacyEn.indexOf('class="server-matrix__row', start + 1);
  assert(start >= 0, `${id} should render as its own provider-managed legacy row`);
  const row = providerManagedLegacyEn.slice(start, next >= 0 ? next : providerManagedLegacyEn.length);
  assert.match(row, new RegExp(label));
  assert.match(row, /Provider managed/);
  assert.match(row, new RegExp(`data-auto-candidate="${id}"[^>]*disabled`));
  assert.match(row, new RegExp(`data-auto-visible="${id}" checked disabled`));
  assert.match(row, new RegExp(`data-auto-priority="${id}"[^>]*disabled`));
  assert.doesNotMatch(row, /Клик - выбрать|Click to select|Участвует в автоподборе|Included in auto-selection|Виден пользователю|Visible to user|VPN-auto priority/,
    "Disabled legacy rows must not advertise selection or enable actions on hover.");
  assert.doesNotMatch(row, /data-topology-server=/, "Legacy rows must not expose an actionable member-expansion control.");
}
assert.strictEqual((providerManagedLegacyEn.match(/admin-provider-managed-badge/g) || []).length, 2,
  "Every legacy entry must retain its managed status label.");

global.FwrouterI18n.setLocale("ru");
const providerManagedLegacyRu = global.FwrouterAdminAutolist.renderAutolistTableHtml(["legacy-source-server"], {
  autolistServerMeta: new Map([["legacy-source-server", { providerManagedLegacy: true }]]),
});
assert.match(providerManagedLegacyRu, /Управляется провайдером/);
global.FwrouterI18n.setLocale("en");

const ordinaryNonSelectable = global.FwrouterAdminAutolist.renderAutolistTableHtml(["ordinary-server"], {
  autolistServerMeta: new Map([["ordinary-server", { selectable: false }]]),
});
assert.doesNotMatch(ordinaryNonSelectable, /data-auto-candidate="ordinary-server"\s+disabled/,
  "Ordinary servers must remain editable in Admin even when currently nonselectable.");
assert.doesNotMatch(ordinaryNonSelectable, /data-auto-visible="ordinary-server"\s+checked disabled/);
assert.match(ordinaryNonSelectable, /title="Click to select, double-click to activate server"/,
  "Ordinary rows keep their normal selection affordance.");

for (const locale of ["ru", "en"]) {
  global.FwrouterI18n.setLocale(locale);
  const excluded = global.FwrouterAdminAutolist.renderAutolistTableHtml(["outside-exclusive"], {
    currentCandidates: ["outside-exclusive"],
    currentHiddenUser: [],
    currentPriorities: { "outside-exclusive": 2 },
    autolistServerMeta: new Map([[
      "outside-exclusive",
      { label: "EE Estonia", vpnAutoExcluded: true, vpnAutoExclusiveSourceRef: "source-a" },
    ]]),
  });
  const start = excluded.indexOf('data-auto-server-row="outside-exclusive"');
  const row = excluded.slice(start, excluded.indexOf('class="server-matrix__row', start + 1) > 0
    ? excluded.indexOf('class="server-matrix__row', start + 1)
    : excluded.length);
  assert.match(row, /Не участвует в VPN-auto|Not included in VPN-auto/);
  assert.match(row, /admin-vpn-auto-excluded-badge/);
  assert.match(row, /data-auto-visible="outside-exclusive" checked\s*\//,
    "Global-list visibility stays enabled for an ordinary row outside the exclusive pool.");
  assert.match(row, /data-auto-candidate="outside-exclusive" checked[^>]*aria-description=/,
    "The Auto toggle shows stored membership and remains editable outside the effective exclusive pool.");
  assert.doesNotMatch(row, /data-auto-candidate="outside-exclusive"[^>]*disabled/);
  assert.match(row, /data-auto-priority="outside-exclusive"[^>]*disabled/);
  assert.match(row, /fixed target|фиксированной целью/,
    "The row tooltip explains that fixed target selection remains available.");
}
global.FwrouterI18n.setLocale("en");

const healthTable = global.FwrouterAdminAutolist.renderAutolistTableHtml(
  ["usable", "unavailable", "unknown"],
  {
    autolistDelays: new Map([["usable", 143]]),
    autolistStatuses: new Map([["usable", "usable"], ["unavailable", "unavailable"], ["unknown", "unknown"]]),
    autolistServerMeta: new Map([
      ["usable", { topology: { healthStatus: "usable", usableMembers: 1, totalMembers: 24 } }],
      ["unavailable", { topology: { healthStatus: "unavailable", usableMembers: 0, totalMembers: 1 } }],
      ["unknown", { topology: { healthStatus: "unknown", usableMembers: 0, totalMembers: 6 } }],
    ]),
  },
);
assert.match(healthTable, /admin-server-health--healthy[^>]*[\s\S]*?>1\/24</);
assert.match(healthTable, /admin-server-health--error[^>]*[\s\S]*?>0\/1</);
assert.match(healthTable, /admin-server-health--unknown[^>]*[\s\S]*?>0\/6</);
assert.match(healthTable, /server-matrix__ping[\s\S]*?143 ms/);
assert.match(healthTable, /server-matrix__ping[\s\S]*?Error/);
assert.match(healthTable, /server-matrix__ping[\s\S]*?Unknown/);
assert.doesNotMatch(healthTable, /Unavailable \/ Timeout|Timeout/);
assert.strictEqual((healthTable.match(/server-table__cell--name/g) || []).length, 1);
assert.strictEqual((healthTable.match(/server-table__cell--ping/g) || []).length, 1);
assert.doesNotMatch(healthTable, /logical_health\.timeout|admin-server-health--timeout/);
assert.match(healthTable, /data-topology-server="unavailable"/);
assert.match(healthTable, /data-topology-members="unavailable"/);

const membersHtml = global.FwrouterAdminAutolist.renderTopologyMembersHtml([
  {
    member_id: "sub:raw-member-b",
    member_order: 1,
    presentation_index: 2,
    is_active: true,
    is_effective_active: false,
    status: "failed",
    latency_ms: null,
    error_code: "MIHOMO_DELAY_TIMEOUT",
  },
  {
    member_id: "sub:raw-member-a",
    member_order: 0,
    presentation_index: 1,
    is_active: true,
    is_effective_active: true,
    status: "healthy",
    latency_ms: 412,
  },
]);
assert.doesNotMatch(membersHtml, /sub:raw-member/);
assert.match(membersHtml, /Node 1/);
assert.match(membersHtml, /Active/);
assert.match(membersHtml, />Active<\/span>/);
assert.match(membersHtml, /Healthy/);
assert.match(membersHtml, /is-effective-active/);
assert.match(membersHtml, /412 ms/);
assert.match(membersHtml, /Timeout/);
assert.doesNotMatch(membersHtml, /MIHOMO_DELAY_TIMEOUT|raw-member/);
assert.ok(membersHtml.indexOf("412 ms") < membersHtml.indexOf("Timeout"));
const failedMemberHtml = global.FwrouterAdminAutolist.renderTopologyMembersHtml([{
  member_id: "internal-only-member",
  member_order: 0,
  is_active: true,
  status: "failed",
  latency_ms: null,
  error_code: "RUNTIME_PROBE_FAILURE",
  error_message: "private runtime diagnostic",
}]);
assert.match(failedMemberHtml, /Error/);
assert.match(failedMemberHtml, /Error/);
assert.doesNotMatch(failedMemberHtml, /RUNTIME_PROBE_FAILURE|private runtime diagnostic|internal-only-member/);
const noObservationMemberHtml = global.FwrouterAdminAutolist.renderTopologyMembersHtml([{
  member_id: "unknown-member",
  member_order: 0,
  is_active: true,
  status: "unknown",
  checked_at: null,
  latency_ms: null,
}]);
assert.match(noObservationMemberHtml, /No data/);
const checkingMembersHtml = global.FwrouterAdminAutolist.renderTopologyMembersHtml([
  { member_id: "sub:pending", member_order: 0, is_active: true, status: "healthy", latency_ms: 15 },
], true);
assert.match(checkingMembersHtml, /ping-spinner/);
assert.match(checkingMembersHtml, /admin-server-member-latency"><span class="ping-spinner/);
assert.doesNotMatch(checkingMembersHtml, /&lt;span class=&quot;ping-spinner/);
assert.doesNotMatch(checkingMembersHtml, />15 ms</);

const largeMembersHtml = global.FwrouterAdminAutolist.renderTopologyMembersHtml(
  Array.from({ length: 100 }, (_, index) => ({
    member_id: `sub:${String(100 - index).padStart(3, "0")}`,
    member_order: index,
    presentation_index: index + 1,
    is_active: true,
    is_effective_active: index === 42,
    status: "unknown",
    latency_ms: null,
  })),
);
assert.strictEqual((largeMembersHtml.match(/admin-server-member-row--unknown/g) || []).length, 100);

const tiedOrderHtml = global.FwrouterAdminAutolist.renderTopologyMembersHtml([
  { member_id: "sub:b", member_order: 0, is_active: true, status: "healthy", latency_ms: 200 },
  { member_id: "sub:a", member_order: 0, is_active: true, status: "healthy", latency_ms: 100 },
]);
assert.ok(tiedOrderHtml.indexOf("100 ms") < tiedOrderHtml.indexOf("200 ms"));

global.FwrouterI18n.setLocale("ru");
const russianTable = global.FwrouterAdminAutolist.renderAutolistTableHtml(["server"], {
  autolistServerMeta: new Map([["server", {
    topology: { healthStatus: "usable", usableMembers: 1, totalMembers: 2 },
  }]]),
});
const russianMembers = global.FwrouterAdminAutolist.renderTopologyMembersHtml([{
  member_id: "sub:hidden",
  member_order: 0,
  is_active: true,
  is_effective_active: true,
  status: "healthy",
  latency_ms: 100,
}]);
assert.match(russianTable, /Доступен, доступно узлов: 1\/2/);
assert.match(russianMembers, /Узел 1/);
assert.match(russianMembers, />Активен<\/span>/);
assert.match(russianMembers, /aria-label="Активен"/);
assert.match(russianMembers, /Доступен/);
assert.doesNotMatch(russianMembers, /sub:hidden/);

const css = fs.readFileSync(path.join(root, "static/css/admin-view.css"), "utf8");
const baseCss = fs.readFileSync(path.join(root, "static/css/base.css"), "utf8");
const responsiveCss = fs.readFileSync(path.join(root, "static/css/responsive.css"), "utf8");
const adminJs = fs.readFileSync(path.join(root, "static/js/admin.js"), "utf8");
assert.doesNotThrow(() => new vm.Script(adminJs, { filename: "static/js/admin.js" }), "Admin controller must remain syntactically valid before served bundle smoke");
const autolist = fs.readFileSync(path.join(root, "static/js/fwrouter-admin-autolist.js"), "utf8");
assert.match(css, /html\[data-view="admin"\] #admin-top \.server-matrix__name \.admin-server-label[\s\S]*flex:\s*1 1 auto[\s\S]*width:\s*auto/);
assert.match(css, /html\[data-view="admin"\] #admin-top \.server-matrix__name \{[\s\S]*flex-wrap:\s*nowrap/);
assert.match(css, /\.admin-server-current-slot\s*\{[\s\S]*flex:\s*0 0 52px[\s\S]*width:\s*52px/);
assert.match(css, /#admin-top \.server-matrix__name \.admin-server-current-slot \.picklist__badge\s*\{[\s\S]*display:\s*inline-flex/);
assert.match(css, /\.server-matrix__row:has\(> \.admin-server-members:not\(\[hidden\]\)\)[\s\S]*align-self:\s*start/);
assert.match(css, /html\[data-view="admin"\] #admin-top \.server-matrix__name \.picklist__label-text[\s\S]*flex:\s*1 1 auto/);
assert.match(css, /html\[data-view="admin"\] #admin-top \.server-matrix__name \.picklist__label--proxy \.picklist__label-text[\s\S]*min-width:\s*0/);
assert.match(css, /html\[data-view="admin"\] #admin-top \.server-matrix__name \.picklist__label--proxy \.picklist__flag--proxy[\s\S]*flex:\s*0 0 18px/);
assert.match(css, /@media \(max-width: 760px\)[\s\S]*grid-template-columns:\s*minmax\(0,\s*1fr\) 52px 44px 44px 42px/);
assert.match(css, /@media \(max-width: 520px\)[\s\S]*grid-template-columns:\s*minmax\(0,\s*1fr\) 44px 36px 36px 34px/);
assert.match(responsiveCss, /html\[data-view="admin"\] #admin-top :is\(\.server-matrix__head,[\s\S]*grid-template-columns:\s*minmax\(0,\s*1fr\) 52px 44px 44px 42px/);
assert.match(responsiveCss, /html\[data-view="admin"\] #admin-top :is\(\.server-matrix__head,[\s\S]*grid-template-columns:\s*minmax\(0,\s*1fr\) 44px 36px 36px 34px/);
assert.match(responsiveCss, /html\[data-view="admin"\] #admin-top \.server-matrix__row \.server-switch\s*\{[\s\S]*width:\s*100%[\s\S]*min-width:\s*0/,
  "Narrow Admin switch controls must stay within their grid columns.");
assert.match(adminJs, /if \(auto\) currentCandidates\.push\(id\);/);
assert.match(adminJs, /priorityOrigin:\s*String\(server\?\.preferences\?\.vpn_auto_priority_origin \|\| "legacy"\)/);
assert.match(adminJs, /auto && !prefs\.vpn_auto && priority === 0 && meta\.priorityOrigin !== "manual"\) priority = 1;/);
assert.match(adminJs, /!auto && prefs\.vpn_auto && priority === 1 && meta\.priorityOrigin === "auto"\) priority = 0;/);
assert.match(adminJs, /if \(prefs\.vpn_auto && meta\.autoEligible && !meta\.vpnAutoExcluded\) currentEffectiveCandidates\.push\(id\);/);
assert.match(adminJs, /currentPriorities\[id\] = edits\?\.vpn_auto_priority\?\.value \?\? priority/);
assert.match(adminJs, /const changes = changedPreferences\(id, edits, catalog\);[\s\S]*if \(!fields\.length\) continue;[\s\S]*JSON\.stringify\(\{ \.\.\.changes, expected_preferences: expected, requested_by: "ui", reconcile_mihomo: false \}\)/,
  "Only changed fields may be submitted; vpn-auto-exclusive exercises exact request bodies.");
assert.match(adminJs, /String\(server\.server_id \|\| ""\)/);
assert.match(adminJs, /data-topology-members/);
assert.match(autolist, /data-topology-server/);
assert.match(adminJs, /server\?\.topology\?\.effective_latency_ms/);
assert.doesNotMatch(adminJs, /autolistDelays[\s\S]*server\.ping\.last_ping_ms/);
assert.match(autolist, /const hasMemberExpansion = !providerManagedLegacy && topology\.totalMembers > 0;/);
assert.match(adminJs, /const expandedTopologyServerIds = new Set\(\);/);
assert.match(adminJs, /expandedTopologyServerIds\.forEach\([\s\S]*setTopologyMembersExpanded\(serverId, toggle, true\)/);
assert.match(adminJs, /expandedTopologyServerIds\.add\(serverId\);/);
assert.match(adminJs, /expandedTopologyServerIds\.delete\(serverId\);/);
assert.doesNotMatch(adminJs, /document\.addEventListener\("dblclick"/);
assert.match(adminJs, /candidate\.classList\.toggle\("is-selected", candidate === row\)/);
assert.doesNotMatch(adminJs, /setDynamicStatus\("autolistState", "status\.measuring"\)/);
assert.match(
  adminJs,
  /\(liveMeasure \? loadAutolistPickPingData\(\) : loadAutolistHistoryPingData\(\)\)/,
  "Admin should render stored manual ping values after reload without a live probe.",
);

const pingSelectJs = fs.readFileSync(path.join(root, "static/js/ping-select.js"), "utf8");
assert.match(pingSelectJs, /function renderPingCell\(options\)/);
assert.match(pingSelectJs, /ping-status--pending/);
assert.match(autolist, /function renderEffectiveLatency\(delay, status, pending\)[\s\S]*health\.status\.unknown[\s\S]*health\.status\.stale/);
assert.match(autolist, /function renderEffectiveLatency\(delay, status, pending\)[\s\S]*if \(value === "usable" \|\| value === "healthy"\)/);
assert.match(autolist, /health\.status\.timeout/);
assert.match(baseCss, /\.ping-status[\s\S]*min-width:\s*64px/);
assert.match(baseCss, /\.manual-check-summary[\s\S]*min-height:\s*20px/);
assert.doesNotMatch(css, /#autolistState:empty/);
assert.match(css, /#adminVpnState:empty[\s\S]*#selectiveState:empty/);
assert.match(css, /\.admin-server-health--usable[\s\S]*var\(--status-ok-text/);
assert.match(css, /\.admin-server-health--unavailable[\s\S]*var\(--status-error-text/);
assert.match(css, /\.admin-server-health--healthy[\s\S]*var\(--status-ok-text/);
assert.match(css, /\.admin-server-health--error[\s\S]*var\(--status-error-text/);
assert.match(css, /\.admin-server-health--stale[\s\S]*var\(--status-warning-text/);
assert.match(css, /\.admin-server-health--unknown[\s\S]*var\(--text-muted/);
assert.match(css, /\.admin-server-members[\s\S]*max-height:\s*280px[\s\S]*overflow-x:\s*hidden[\s\S]*overflow-y:\s*auto/);
assert.match(css, /\.admin-server-members-table[\s\S]*width:\s*100%[\s\S]*min-width:\s*0/);
assert.match(css, /grid-template-columns:\s*minmax\(72px,\s*1fr\) minmax\(54px,\s*0\.65fr\) minmax\(74px,\s*0\.8fr\) minmax\(88px,\s*1\.15fr\)/);
assert.match(css, /\.admin-server-members\.is-loading[\s\S]*min-height:\s*64px[\s\S]*padding:\s*12px/);
assert.match(css, /\.admin-server-members__loading[\s\S]*gap:\s*8px/);
assert.match(css, /\.server-matrix__row \{[\s\S]*height:\s*42px[\s\S]*align-items:\s*center/);
assert.match(css, /\.server-matrix__ping \{[\s\S]*min-width:\s*0[\s\S]*overflow:\s*hidden/);
assert.match(css, /\.server-matrix__ping \.ping-status \{[\s\S]*text-overflow:\s*ellipsis/);
assert.match(css, /\.server-matrix__name \.admin-server-label \{[\s\S]*min-width:\s*0/);
assert.match(css, /\.server-matrix__name \.picklist__label-text \{[\s\S]*text-overflow:\s*ellipsis[\s\S]*white-space:\s*nowrap/);
assert.match(css, /\.admin-server-topology \{[\s\S]*grid-template-columns:\s*40px 18px/);
assert.match(css, /\.server-matrix__priority input \{[\s\S]*text-align:\s*center/);
assert.match(adminJs, /target\.classList\.add\("is-loading"\)[\s\S]*admin-server-members__loading/);
assert.match(adminJs, /finally \{[\s\S]*target\.classList\.remove\("is-loading"\)/);
assert.match(responsiveCss, /@media \(max-width: 420px\)[\s\S]*grid-template-columns:\s*minmax\(34px,\s*1fr\) 48px 55px minmax\(70px,\s*1\.5fr\)/);
assert.match(responsiveCss, /\.admin-server-member-row > span \{[\s\S]*min-width:\s*0/);

// This synthetic DOM does not parse markup: reject subtree writes rather than
// silently keeping detached controls and focus in the fixture.
function withoutMarkupReplacement(node) {
  for (const property of ["innerHTML", "outerHTML", "textContent"]) {
    Object.defineProperty(node, property, {
      set() { assert.fail(`Current-server patch replaced table markup via ${property}`); },
    });
  }
  return node;
}

const rowSelector = "[data-auto-server-row]";
const prioritySelector = "[data-auto-priority]";
const classState = new Set(["A:is-current"]);
const editableTableFixture = withoutMarkupReplacement({
  rows: ["A", "B"].map((id) => withoutMarkupReplacement({
    dataset: { autoServerRow: id },
    classList: { toggle(name, enabled) { enabled ? classState.add(`${id}:${name}`) : classState.delete(`${id}:${name}`); } },
    badge: { hidden: id !== "A" },
    priority: withoutMarkupReplacement({
      value: "0",
      focus() { document.activeElement = this; },
      blur() { if (document.activeElement === this) document.activeElement = null; },
    }),
    querySelector(selector) {
      if (selector === "[data-auto-current-badge]") return this.badge;
      return selector === prioritySelector ? this.priority : null;
    },
  })),
  querySelectorAll(selector) { return selector === rowSelector ? this.rows : []; },
});
const previousRow = editableTableFixture.querySelectorAll(rowSelector)[0];
const draftPriority = previousRow.querySelector(prioritySelector);
draftPriority.value = "-1";
const previousFocus = document.activeElement;
draftPriority.focus();
try {
  global.FwrouterAdminAutolist.patchCurrentServerRows(editableTableFixture, "B");
  const rows = editableTableFixture.querySelectorAll(rowSelector);
  assert.strictEqual(rows[0].badge.hidden, true);
  assert.strictEqual(rows[1].badge.hidden, false);
  assert.ok(classState.has("B:is-current"));
  assert.ok(!classState.has("A:is-current"));
  assert.strictEqual(rows[0], previousRow, "badge movement preserves the existing row");
  const priority = rows[0].querySelector(prioritySelector);
  assert.strictEqual(priority, draftPriority, "badge movement preserves the edited input");
  assert.strictEqual(document.activeElement, priority, "the edited row input remains focused");
  assert.strictEqual(priority.value, "-1", "the edited row input preserves its unsaved priority");
} finally {
  if (previousFocus === undefined) delete document.activeElement;
  else document.activeElement = previousFocus;
}

console.log("fwrouter admin server list presentation contract ok");
