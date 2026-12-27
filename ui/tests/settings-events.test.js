const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const root = path.resolve(__dirname, "..");

global.window = global;
global.localStorage = {
  getItem: () => null,
  setItem: () => {},
};
global.document = {
  documentElement: {
    dataset: { locale: "ru" },
    lang: "ru",
    style: { setProperty: () => {} },
  },
  addEventListener: () => {},
  dispatchEvent: () => true,
  querySelectorAll: () => [],
};
global.FwrouterUI = {
  translateBackendMessage: (message) => String(message || ""),
};

function loadScript(relativePath) {
  const source = fs.readFileSync(path.join(root, relativePath), "utf8");
  vm.runInThisContext(source, { filename: relativePath });
}

loadScript("static/js/fwrouter-i18n.js");
loadScript("static/js/fwrouter-labels.js");
loadScript("static/js/fwrouter-settings-events.js");

const events = global.FwrouterSettingsEvents;
const i18n = global.FwrouterI18n;

const indexHtml = fs.readFileSync(path.join(root, "index.html"), "utf8");
const settingsJs = fs.readFileSync(path.join(root, "static/js/settings.js"), "utf8");
const tabSources = Array.from(indexHtml.matchAll(/data-log-source="([^"]+)"/g)).map((match) => match[1]);
assert.deepStrictEqual(tabSources, ["all", "error", "watchdog", "routing", "server", "system", "diagnostic", "rules", "diagnostics", "controls"]);
function readVersionedAsset(match, label) {
  assert(match, `${label} must be linked with a cachebuster`);
  assert.match(match[2], /^\d{8}[a-z]$/);
  const assetPath = path.join(root, match[1].split("?")[0].replace(/^\//, ""));
  assert(fs.statSync(assetPath).isFile(), `${label} must resolve to a checked-in asset`);
  return { path: assetPath, source: fs.readFileSync(assetPath, "utf8") };
}

const settingsCssAsset = readVersionedAsset(
  indexHtml.match(/<link rel="stylesheet" href="([^"]*settings-view\.css\?v=([^"]+))"/),
  "settings-view stylesheet",
);
assert.match(settingsCssAsset.source, /settings-events-table__head/);
assert.match(settingsCssAsset.source, /settings-events__empty/);
const i18nAsset = readVersionedAsset(
  indexHtml.match(/<script src="([^"]*fwrouter-i18n\.js\?v=([^"]+))"/),
  "i18n script",
);
assert.match(i18nAsset.source, /setLocale/);
assert.match(indexHtml, /fwrouter-labels\.js\?v=20261214b/);
assert.match(indexHtml, /fwrouter-settings-inventory\.js\?v=20261216a/);
assert.match(indexHtml, /fwrouter-settings-events\.js\?v=20260930a/);
readVersionedAsset(
  indexHtml.match(/<script src="([^"]*fwrouter-settings-journal\.js\?v=([^"]+))"/),
  "settings journal",
);
assert.match(indexHtml, /fwrouter-settings-domain-state\.js\?v=20261215a/);
assert.match(indexHtml, /fwrouter-settings-lazy-read\.js\?v=20260929a/);
const linkedSettingsJs = readVersionedAsset(
  indexHtml.match(/<script src="([^"]*settings\.js\?v=([^"]+))"/),
  "settings script",
);
assert.strictEqual(linkedSettingsJs.source, settingsJs);
assert.match(linkedSettingsJs.source, /function invalidateSettingsCaches/);
assert.match(indexHtml, /<details class="admin-advanced settings-rules-editor">/);
assert.doesNotMatch(indexHtml, /settings-rules-editor" open/);
assert.match(indexHtml, /id="vpnSubscriptionUrlList"/);
assert.match(indexHtml, /id="vpnSubscriptionAddUrl"/);
assert.match(indexHtml, /id="vpnSubscriptionBatchResult"/);
assert.doesNotMatch(indexHtml, /<textarea[^>]+vpnSubscription/i);
assert.match(settingsJs, /fetchJson\("\/api\/v2\/events\/recent\?limit=300&view=summary"/);
assert.match(settingsJs, /events\/recent\?type=audit&limit=300&view=summary/);
assert.doesNotMatch(settingsJs, /groupRepeatedEvents\(/);
assert.match(events.formatTs("2026-09-26T00:00:00Z", { absolute: true }), /^\d{2}\.\d{2}\.\d{2} \d{2}:\d{2}$/);
assert.doesNotMatch(events.formatTs("2026-09-26T00:00:00Z", { absolute: true }), /назад|ago/);
assert.match(events.formatTs("2026-09-26T00:00:56Z", { absolute: true, seconds: true }), /:\d{2}:56$/);
i18n.setLocale("en");
assert.match(events.formatTs("2026-09-26T00:00:00Z", { absolute: true }), /^\d{2}\.\d{2}\.\d{2} \d{2}:\d{2}$/);
i18n.setLocale("ru");
assert.match(settingsJs, /status: "unknown",[\s\S]*unconfirmed: true/);
assert.doesNotMatch(settingsJs.match(/async function fetchDiagnosticsReport\(\)[\s\S]*?\n  }/)[0], /logs\/operational|logs\/technical/);
assert.match(settingsJs, /apiPathSupported\("\/api\/v2\/events\/recent"\)/);
assert.match(settingsJs, /apiPathSupported\("\/api\/v2\/diagnose"\)/);
assert.match(settingsJs, /const settingsReadCache =/);
assert.match(settingsJs, /events: 60000/);
assert.match(settingsJs, /function cacheFresh\(entry, ttlMs\)/);
assert.match(settingsJs, /function invalidateSettingsCaches\(scopes\)/);
assert.match(settingsJs, /function scheduleRulesPolicyRefresh\(rules, cacheEntry\)/);
assert.match(settingsJs, /if \(settingsTab !== "rules"\) return/);
assert.match(settingsJs, /if \(!opts\.force && cacheEntry\.payload\)/);
assert.match(settingsJs, /if \(!opts\.force && cacheEntry\.promise\) return cacheEntry\.promise/);
assert.match(settingsJs, /loadSettingsLogs\(\{ source: settingsTab, force: true \}\)/);
assert.match(settingsJs, /loadDiagnostics\(\{ force: true \}\)/);
assert.match(settingsJs, /loadRules\(\{ force: true \}\)/);
assert.match(settingsJs, /fetchApiV2\(`\/logs\/operational\?limit=300/);
assert.match(settingsJs, /fetchApiV2\(`\/logs\/technical\?limit=300/);
const systemKey = vm.runInNewContext(`(${settingsJs.match(/function settingsSystemI18nKey\(system, field\)[\s\S]*?\n  }/)[0]})`);
assert.strictEqual(systemKey({ system_id: "new_runtime" }, "title"), "display.system.title.new_runtime");
assert.strictEqual(systemKey({ system_id: "mihomo", custom: true }, "title"), "");
assert.match(settingsJs, /function collectVpnSubscriptionUrls\(\)/);
assert.doesNotMatch(settingsJs, /fwrouter\.settings\.vpnSubscriptionUrls/);
assert.doesNotMatch(settingsJs, /function getStoredVpnSubscriptionUrls\(\)/);
assert.doesNotMatch(settingsJs, /function setStoredVpnSubscriptionUrls\(urls\)/);
assert.match(settingsJs, /function populateVpnSubscriptionFields\(urls\)/);
assert.match(settingsJs, /const urls = collectVpnSubscriptionUrls\(\);/);
assert.doesNotMatch(settingsJs, /setStoredVpnSubscriptionUrls\(urls\);/);
assert.match(settingsJs, /body: JSON\.stringify\(\{\s*urls,/s);
assert.match(settingsJs, /if \(ev\.key !== "Enter"\) return;[\s\S]*ev\.preventDefault\(\);[\s\S]*addVpnSubscriptionField\(\);/);
assert.doesNotMatch(settingsJs, /vpnSubscriptionUrl"\)\?\.addEventListener\("keydown"[\s\S]*saveVpnSubscriptionUrl\(\);/);
assert.match(settingsJs, /loadSettingsProxyServers\(true\)/);

["ru", "en"].forEach((locale) => {
  i18n.setLocale(locale);
  [
    "html.settings.save_subscription",
    "html.settings.save_subscriptions",
    "html.settings.add_subscription_field",
    "html.settings.remove_subscription_field",
    "settings.subscription.batch.received",
    "settings.subscription.batch.new_servers",
    "settings.subscription.batch.known_servers",
    "settings.subscription.batch.updated_servers",
    "settings.subscription.batch.errors",
    "settings.subscription.batch.details",
  ].forEach((key) => {
    assert.notStrictEqual(i18n.t(key, { count: 2, index: 1 }), key, `${key} should be localized for ${locale}`);
  });
});
i18n.setLocale("ru");

function operational(overrides) {
  return events.toLegacyEvent({
    event_id: overrides.event_id || overrides.event_type || "event",
    created_at: overrides.created_at || "2026-08-29T00:00:00Z",
    level: overrides.level || "info",
    event_type: overrides.event_type || "event",
    category: overrides.category,
    subject_id: overrides.subject_id,
    details: overrides.details || {},
    message: overrides.message || overrides.event_type || "event",
  });
}

function technical(overrides) {
  return events.toLegacyTechnicalEvent({
    timestamp: overrides.timestamp || "2026-08-29T00:00:00Z",
    level: overrides.level || "info",
    component: overrides.component || "system",
    event_type: overrides.event_type || "event",
    category: overrides.category,
    details: overrides.details || {},
    message: overrides.message || overrides.event_type || "event",
  });
}

const sample = [
  events.toTypedEvent({ event_id: "server_warning", event_type: "server_warning", entity_type: "server", level: "warning" }, "operational"),
  events.toTypedEvent({ event_id: "scheduler_failed", event_type: "scheduler_failed", entity_type: "system", level: "error" }, "operational"),
  events.toTypedEvent({ event_id: "watchdog_switch_suppressed", event_type: "watchdog_switch_suppressed", entity_type: "watchdog", level: "info" }, "operational"),
  events.toTypedEvent({ event_id: "dataplane_check_failed", event_type: "dataplane_check_failed", entity_type: "routing", level: "warning" }, "operational"),
  events.toTypedEvent({ event_id: "vpn_auto_server_switched", event_type: "vpn_auto_server_switched", entity_type: "vpn", level: "info" }, "operational"),
  events.toTypedEvent({ event_id: "runtime_convergence_completed", event_type: "runtime_convergence_completed", entity_type: "system", level: "info" }, "operational"),
  events.toTypedEvent({ event_id: "manual_rules_apply_completed", event_type: "manual_rules_apply_completed", entity_type: "rules", level: "info" }, "operational"),
];

assert.strictEqual(sample.filter((item) => events.matchesJournalTab(item, "all")).length, sample.length);
assert.deepStrictEqual(
  sample.filter((item) => events.matchesJournalTab(item, "error")).map((item) => item.event_type),
  ["server_warning", "scheduler_failed", "dataplane_check_failed"],
);

assert.deepStrictEqual(
  sample.filter((item) => events.matchesJournalTab(item, "watchdog")).map((item) => item.event_type),
  ["watchdog_switch_suppressed"],
);

assert.deepStrictEqual(
  sample.filter((item) => events.matchesJournalTab(item, "routing")).map((item) => item.event_type),
  ["dataplane_check_failed", "manual_rules_apply_completed"],
);

assert.deepStrictEqual(
  sample.filter((item) => events.matchesJournalTab(item, "server")).map((item) => item.event_type),
  ["server_warning", "vpn_auto_server_switched"],
);

assert.deepStrictEqual(
  sample.filter((item) => events.matchesJournalTab(item, "system")).map((item) => item.event_type),
  ["scheduler_failed", "runtime_convergence_completed"],
);

assert.strictEqual(events.isJournalTab("rules"), false);
assert.strictEqual(events.isJournalTab("controls"), false);
assert.strictEqual(events.isJournalTab("diagnostics"), false);
assert.strictEqual(events.isJournalTab("diagnostic"), true);
assert.strictEqual(events.isJournalTab("server"), true);

const legacyTechnical = technical({ component: "watchdog", event_type: "watchdog_switch_suppressed", level: "warning" });
assert.strictEqual(events.matchesJournalTab(legacyTechnical, "diagnostic"), true);
assert.strictEqual(events.matchesJournalTab(legacyTechnical, "watchdog"), false);
assert.strictEqual(events.matchesJournalTab(legacyTechnical, "all"), false);

const typed = [
  events.toTypedEvent({
    event_id: "a1",
    timestamp: "2026-08-29T00:00:00Z",
    action: "config_change",
    actor: "user:admin",
    source: "api",
    entity_type: "routing",
    entity_id: "global",
    result: "success",
  }, "audit"),
  events.toTypedEvent({
    event_id: "o1",
    timestamp: "2026-08-29T00:00:01Z",
    severity: "warning",
    event_type: "reconcile_drift",
    entity_type: "routing",
    entity_id: "global",
    message: "Routing drift.",
  }, "operational"),
  events.toTypedEvent({
    event_id: "d1",
    timestamp: "2026-08-29T00:00:02Z",
    severity: "debug",
    event_type: "probe_result",
    entity_type: "vpn",
    entity_id: "vpn",
    message: "Probe payload.",
  }, "diagnostic"),
];
const codeLocalized = events.toTypedEvent({
  event_id: "health-code",
  event_type: "untranslated_legacy_type",
  event_code: "HEALTH_MEMBER_RECOVERED",
  severity: "info",
  message: "raw backend text",
  details: { error_code: "RUNTIME_LOCAL_PROBE_UNAVAILABLE" },
}, "operational");
assert.strictEqual(codeLocalized.event_code, "HEALTH_MEMBER_RECOVERED");
assert.strictEqual(codeLocalized.title, "Связь с участником VPN восстановлена");
assert.strictEqual(codeLocalized.reason, "Локальная проверка VPN-сервера недоступна");
const rulesRoutingEventCodes = [
  "rules.manual_draft_changed",
  "rules.manual_set_activated",
  "routing.global_mode_changed",
  "routing.selective_default_changed",
  "routing.server_mode_changed",
  "routing.global_fixed_server_changed",
];
for (const locale of ["ru", "en"]) {
  i18n.setLocale(locale);
  for (const eventCode of rulesRoutingEventCodes) {
    const localized = events.toTypedEvent({
      event_id: `localized-${locale}-${eventCode}`,
      event_type: eventCode,
      event_code: eventCode,
      severity: "info",
      message: eventCode,
      entity_type: eventCode.startsWith("rules.") ? "rules" : "routing",
    }, "audit");
    assert.notStrictEqual(localized.title, eventCode);
    assert.notStrictEqual(localized.title, i18n.t("events.type.default"));
    assert(!/[А-Яа-яЁё]/.test(locale === "en" ? localized.title : ""));
    assert(!/[A-Za-z]{3,}/.test(locale === "ru" ? localized.title.replace(/VPN|Direct|Core/g, "") : ""));
  }
}
i18n.setLocale("ru");
{
  const previousLocale = i18n.locale();
  const entityId = `external-connection:${"a".repeat(64)}`;
  try {
    for (const [locale, title] of [
      ["ru", "Реестр внешних подключений изменён"],
      ["en", "External connections registry changed"],
    ]) {
      i18n.setLocale(locale);
      const event = events.toTypedEvent({
        event_id: "external-registry-audit",
        event_code: "external_connection.registry_changed",
        action: "external_connection_updated",
        source: "external_connections_registry",
        entity_type: "external_connection",
        entity_id: entityId,
        entity_label_source: "missing",
        connection_id: null,
        result: "success",
        details: { outcome: "intent_committed", changed_fields: ["label", "endpoints"] },
      }, "audit");
      assert.strictEqual(event.title, title);
      assert.strictEqual(event.message, title);
      assert.strictEqual(event.entity_id, entityId);
      assert.strictEqual(event.entity_label, "");
      assert.strictEqual(event.safe_summary, "");
      assert(!JSON.stringify({ ...event, entity_id: null }).includes(entityId));
    }
  } finally {
    i18n.setLocale(previousLocale);
  }
}
const explicitUnknownCode = events.toTypedEvent({
  event_id: "unknown-explicit-code",
  event_type: "unknown_explicit_code",
  event_code: "unknown_explicit_code",
  severity: "info",
  message: "raw internal wording",
}, "operational");
assert.strictEqual(explicitUnknownCode.title, "Изменение состояния");
assert.strictEqual(explicitUnknownCode.message, "Изменение состояния");
assert.strictEqual(explicitUnknownCode.details.legacy_raw_message, "raw internal wording");
const unknownTechnical = events.toLegacyTechnicalEvent({
  event_type: "untranslated_probe_type",
  message: "raw technical probe message",
  details: {},
});
assert.strictEqual(unknownTechnical.message, "Техническое событие");
assert.strictEqual(unknownTechnical.details.legacy_raw_message, "raw technical probe message");
i18n.setLocale("en");
assert.notStrictEqual(explicitUnknownCode.title, "raw internal wording");
assert.strictEqual(events.toTypedEvent({
  event_id: "unknown-explicit-code-en",
  event_type: "unknown_explicit_code",
  event_code: "unknown_explicit_code",
  severity: "info",
  message: "raw internal wording",
}, "operational").title, "State update");
assert.strictEqual(events.toTypedEvent({
  event_id: "health-code-en",
  event_type: "untranslated_legacy_type",
  event_code: "HEALTH_MEMBER_RECOVERED",
  severity: "info",
  message: "raw backend text",
}, "operational").title, "VPN member connectivity recovered");
i18n.setLocale("ru");
const memberTransition = events.toTypedEvent({
  event_id: "member-transition",
  event_code: "HEALTH_MEMBER_STATE_CHANGED",
  event_type: "logical_member_health_transition",
  details: { old_status: "failed", new_status: "healthy" },
}, "operational");
assert.strictEqual(memberTransition.safe_summary, "Состояние участника: ошибка → доступен");
const serverAudit = events.toTypedEvent({
  event_id: "server-audit",
  event_code: "server.preferences_changed",
  event_type: "preferences_changed",
  event_class: "audit",
  details: {
    changed_fields: ["vpn_auto", "secret"],
    previous_value: { vpn_auto: false, secret: "old-token" },
    new_value: { vpn_auto: true, secret: "new-token" },
  },
}, "audit");
assert.strictEqual(serverAudit.safe_summary, "VPN-auto: Нет → Да");
assert.doesNotMatch(serverAudit.safe_summary, /token|secret/i);
const aliasAudit = events.toTypedEvent({
  event_id: "alias-audit",
  event_code: "client.alias_changed",
  event_type: "alias_changed",
  event_class: "audit",
  details: {
    previous_value: { alias_present: true, alias_label: "Old MacBook" },
    new_value: { alias_present: true, alias_label: "MacBook Air" },
  },
  entity_label: "MacBook Air",
}, "audit");
assert.strictEqual(aliasAudit.safe_summary, "Имя клиента: Old MacBook → MacBook Air");
assert.strictEqual(aliasAudit.title, "Имя клиента «MacBook Air» изменено: Old MacBook → MacBook Air");
i18n.setLocale("en");
const aliasAuditEn = events.toTypedEvent({
  event_id: "alias-audit-en",
  event_code: "client.alias_changed",
  event_type: "alias_changed",
  event_class: "audit",
  entity_label: "MacBook Air",
  details: {
    previous_value: { alias_present: true, alias_label: "Old MacBook" },
    new_value: { alias_present: true, alias_label: "MacBook Air" },
  },
}, "audit");
assert.strictEqual(aliasAuditEn.title, "Client “MacBook Air” name changed: Old MacBook → MacBook Air");
assert.strictEqual(aliasAuditEn.safe_summary, "Client name: Old MacBook → MacBook Air");
i18n.setLocale("ru");
const legacyAliasAudit = events.toTypedEvent({
  event_id: "legacy-alias-audit",
  event_code: "client.alias_changed",
  event_class: "audit",
  details: { previous_value: { alias_present: false }, new_value: { alias_present: true } },
}, "audit");
assert.strictEqual(legacyAliasAudit.safe_summary, "Имя задано: Нет → Да");
const summaryApiAliasAudit = events.toTypedEvent({
  event_id: "summary-api-alias-audit",
  event_code: "client.alias_changed",
  event_type: "alias_changed",
  details: {
    previous_value: { alias_present: true, alias_label: "Old MacBook" },
    new_value: { alias_present: true, alias_label: "MacBook Air" },
  },
}, "audit");
assert.strictEqual(summaryApiAliasAudit.safe_summary, "Имя клиента: Old MacBook → MacBook Air");
i18n.setLocale("en");
assert.strictEqual(events.toTypedEvent({
  event_id: "summary-api-alias-audit-en",
  event_code: "client.alias_changed",
  event_type: "alias_changed",
  details: {
    previous_value: { alias_present: true, alias_label: "Old MacBook" },
    new_value: { alias_present: true, alias_label: "MacBook Air" },
  },
}, "audit").safe_summary, "Client name: Old MacBook → MacBook Air");
i18n.setLocale("ru");
const unknownAudit = events.toTypedEvent({
  event_id: "unknown-audit",
  event_code: "unknown.preferences_changed",
  event_type: "untranslated_audit_action",
  event_class: "audit",
  message: "unlocalized backend text",
  details: { previous_value: { vpn_auto: false }, new_value: { vpn_auto: true } },
}, "audit");
assert.strictEqual(unknownAudit.title, "Изменение настроек");
assert.notStrictEqual(unknownAudit.title, "Событие");
assert.strictEqual(unknownAudit.safe_summary, "");
assert.strictEqual(unknownAudit.details.legacy_raw_message, "unlocalized backend text");
i18n.setLocale("en");
assert.strictEqual(events.toTypedEvent({
  event_id: "member-transition-en",
  event_code: "HEALTH_MEMBER_STATE_CHANGED",
  event_type: "logical_member_health_transition",
  details: { old_status: "failed", new_status: "healthy" },
}, "operational").safe_summary, "Member state: failed → healthy");
assert.strictEqual(events.toTypedEvent({
  event_id: "server-audit-en",
  event_code: "server.preferences_changed",
  event_class: "audit",
  details: {
    previous_value: { vpn_auto: false },
    new_value: { vpn_auto: true },
  },
}, "audit").safe_summary, "VPN-auto: No → Yes");
const unknownAuditEn = events.toTypedEvent({
  event_id: "unknown-audit-en",
  event_code: "unknown.preferences_changed",
  event_type: "untranslated_audit_action",
  event_class: "audit",
  message: "unlocalized backend text",
}, "audit");
assert.strictEqual(unknownAuditEn.title, "Settings change");
assert.strictEqual(unknownAuditEn.safe_summary, "");
assert.strictEqual(unknownAuditEn.details.legacy_raw_message, "unlocalized backend text");
i18n.setLocale("ru");

const phase2EventTitles = {
  "job.terminal_outcome": ["Задание завершено", "Job finished"],
  "subscription.source_added": ["Источник подписки добавлен", "Subscription source added"],
  "subscription.source_delete_requested": ["Удаление источника подписки запрошено", "Subscription source deletion requested"],
  "subscription.configuration_changed": ["Настройки подписки изменены", "Subscription settings changed"],
  "subscription.identity_disabled": ["Профиль подписки отключён", "Subscription profile disabled"],
  "core.bypass_enabled": ["Обход ядра включён", "Core bypass enabled"],
  "core.bypass_disabled": ["Обход ядра отключён", "Core bypass disabled"],
};
for (const [eventCode, [ruTitle, enTitle]] of Object.entries(phase2EventTitles)) {
  for (const [locale, expectedTitle] of [["ru", ruTitle], ["en", enTitle]]) {
    i18n.setLocale(locale);
    const event = events.toTypedEvent({
      event_id: `${locale}-${eventCode}`,
      event_type: "legacy_event_type",
      event_code: eventCode,
      severity: "info",
      message: "legacy_event_type: success",
    }, "audit");
    assert.strictEqual(event.title, expectedTitle, `${locale} title for ${eventCode}`);
    assert.strictEqual(event.message, expectedTitle, `${locale} message for ${eventCode}`);
  }
}
i18n.setLocale("ru");

for (const [locale, expectedTitle] of [
  ["ru", "Не удалось завершить удаление источника подписки"],
  ["en", "Subscription source deletion did not complete"],
]) {
  i18n.setLocale(locale);
  const failedDelete = events.toTypedEvent({
    event_id: `delete-failed-${locale}`,
    event_code: "subscription_source_delete_apply_failed",
    event_type: "subscription_source_delete_apply_failed",
    severity: "error",
    details: { outcome: "failure" },
  }, "operational");
  assert.strictEqual(failedDelete.title, expectedTitle);
  assert(events.matchesJournalTab(failedDelete, "error"));
}
i18n.setLocale("ru");

for (const [result, expectedLevel] of [["failed", "error"], ["partial", "warning"]]) {
  const failedAction = events.toTypedEvent({
    event_id: `audit-${result}`,
    event_code: "subscription.configuration_changed",
    event_class: "audit",
    severity: "info",
    details: { result },
  }, "audit");
  assert.strictEqual(failedAction.level, expectedLevel);
  assert.strictEqual(events.matchesJournalTab(failedAction, "error"), true);
}

assert.deepStrictEqual(
  typed.filter((item) => events.matchesJournalTab(item, "all")).map((item) => item.id),
  ["a1", "o1"],
);
assert.deepStrictEqual(
  typed.filter((item) => events.matchesJournalTab(item, "diagnostic")).map((item) => item.id),
  ["d1"],
);
assert.deepStrictEqual(
  typed.filter((item) => events.matchesJournalTab(item, "routing")).map((item) => item.id),
  ["a1", "o1"],
);
assert.strictEqual(typed[0].category, "audit");
assert.strictEqual(
  events.toTypedEvent({
    event_id: "x1",
    timestamp: "2026-08-29T00:00:03Z",
    severity: "error",
    event_type: "runtime_failed",
    entity_type: "xray",
    entity_id: "xray",
    message: "Xray binding failed",
  }, "operational").message,
  "Подключение внешних клиентов недоступно",
);

assert.strictEqual(
  events.toTypedEvent({
    event_id: "x2",
    timestamp: "2026-08-29T00:00:04Z",
    severity: "info",
    event_type: "xray_binding_materialized",
    entity_type: "xray",
    entity_id: "xray:alice",
    message: "xray_binding_materialized",
  }, "operational").message,
  "Маршрут внешнего клиента обновлён",
);

const userVisibleEventTypes = [
  "apply_dry_run_completed",
  "apply_failed",
  "apply_finished",
  "control_plane_database_rebuilt",
  "control_plane_maintenance_completed",
  "control_plane_snapshot_imported",
  "core_bypass_disabled",
  "core_bypass_enabled",
  "database_rebuild_schema_mismatch",
  "database_schema_mismatch_detected",
  "external_action",
  "external_collector_failed",
  "external_collector_scheduler_failed",
  "global_fixed_server_applied",
  "global_fixed_server_cleared",
  "global_fixed_server_expired",
  "job_debug",
  "job_handler_exception",
  "maintenance_scheduler_failed",
  "mihomo_candidate_config_validated",
  "mihomo_candidate_config_written",
  "mihomo_candidate_promote_failed",
  "mihomo_candidate_promoted",
  "mihomo_selective_default_fast_reconciled",
  "probe_result",
  "reconcile_drift",
  "mihomo_reconcile_failed",
  "mihomo_reconcile_skipped",
  "mihomo_reconciled",
  "mutation_set_global_mode_success",
  "routing_artifact_drift_detected",
  "routing_changed",
  "routing_live_drift_detected",
  "rules_full_update_dnsmasq_failed",
  "rules_full_update_failed",
  "rules_full_update_fetch_failed",
  "rules_full_update_noop",
  "rules_full_update_policy_failed",
  "rules_full_update_succeeded",
  "rules_full_update_version_noop",
  "rules_manual_update_dnsmasq_failed",
  "runtime_convergence_cooldown_entered",
  "runtime_convergence_scheduler_failed",
  "runtime_enforcement_probe_failed",
  "runtime_failed",
  "runtime_state_cleanup_completed",
  "startup_dnsmasq_reconcile_failed",
  "startup_intended_routing_reapplied",
  "startup_live_routing_recovered",
  "startup_live_routing_recovery_deferred",
  "startup_live_routing_recovery_failed",
  "startup_mihomo_selector_restore_failed",
  "startup_mihomo_selector_restored",
  "startup_scoped_subject_routing_reapplied",
  "subject_inventory_scheduler_failed",
  "subject_inventory_sync_warning",
  "subject_inventory_synced",
  "subject_server_override_expired",
  "subject_taxonomy_normalized",
  "subject_user_override_expired",
  "subscription_refresh_applied",
  "subscription_refresh_apply_failed",
  "subscription_refresh_completed",
  "subscription_refresh_failed",
  "system_subject_deleted",
  "traffic_accounting_collected",
  "traffic_accounting_completed",
  "traffic_accounting_failed",
  "traffic_collection_partial_failure",
  "traffic_collection_script_error",
  "traffic_collection_script_failed",
  "traffic_collection_script_invalid_json",
  "traffic_collection_script_invalid_shape",
  "traffic_history_cleanup_completed",
  "vpn_auto_server_switched",
  "vpn_watchdog_fail_open_direct",
  "vpn_watchdog_failover",
  "vpn_watchdog_healthy",
  "vpn_watchdog_no_traffic",
  "watchdog_switch_applied",
  "watchdog_switch_suppressed",
  "watchdog_scheduler_failed",
  "xray_binding_materialization_failed",
  "xray_binding_materialized",
  "xray_client_alias_updated",
  "xray_client_create_blocked",
  "xray_client_created",
  "xray_client_deleted",
  "xray_public_subscription_reconcile_crashed",
  "xray_public_subscription_reconcile_failed",
  "xray_reloaded",
  "xray_service_error",
  "xray_subjects_synced",
  "manual_rules_apply_completed",
  "manual_rules_apply_failed",
];

for (const locale of ["ru", "en"]) {
  i18n.setLocale(locale);
  userVisibleEventTypes.forEach((eventType) => {
    const label = events.eventTypeLabel(eventType);
    assert.notStrictEqual(label, eventType, `${locale} missing label for ${eventType}`);
    assert.doesNotMatch(label, /^events\./);
    assert.doesNotMatch(label, /^(mihomo|xray|tailscale|docker)_/i);
    const rendered = events.toTypedEvent({
      event_id: `${locale}-${eventType}`,
      timestamp: "2026-09-05T00:00:00Z",
      event_type: eventType,
      entity_type: eventType.includes("xray") ? "xray" : eventType.includes("vpn") || eventType.includes("mihomo") ? "vpn" : "system",
      message: eventType,
      severity: "info",
    }, "operational");
    assert.notStrictEqual(rendered.message, eventType, `${locale} raw event rendered for ${eventType}`);
    assert.doesNotMatch(rendered.message, /^events\./);
    assert.doesNotMatch(rendered.message, /Mihomo|Xray|Tailscale|Docker/);
  });
}
i18n.setLocale("ru");

const staleFreshness = events.freshnessFor("2026-01-01T00:00:00Z", {
  stale: true,
  now: new Date("2026-09-05T00:00:00Z"),
});
assert.strictEqual(staleFreshness.state, "stale");
assert.match(staleFreshness.text, /Данные устарели/);

assert.strictEqual(
  events.toTypedEvent({
    event_id: "d2",
    timestamp: "2026-08-29T00:00:05Z",
    severity: "error",
    event_type: "probe_result",
    message: "raw probe failed",
  }, "diagnostic").level,
  "error",
);
const diagnosticWithEntity = events.toTypedEvent({
  event_id: "d3",
  timestamp: "2026-08-29T00:00:06Z",
  severity: "error",
  event_type: "probe_result",
  entity_type: "vpn",
  entity_id: "vpn",
}, "diagnostic");
assert.strictEqual(events.matchesJournalTab(diagnosticWithEntity, "error"), false);
assert.strictEqual(events.matchesJournalTab(diagnosticWithEntity, "diagnostic"), true);
const diagnosticWithoutEntity = events.toTypedEvent({
  event_id: "d4",
  timestamp: "2026-08-29T00:00:07Z",
  severity: "error",
  event_type: "runtime_failed",
}, "diagnostic");
assert.strictEqual(diagnosticWithoutEntity.severity, "error");
assert.strictEqual(diagnosticWithoutEntity.level, "error");

const grouped = events.groupRepeatedEvents([
  events.toTypedEvent({ event_id: "w1", timestamp: "2026-08-29T00:00:12Z", severity: "info", event_type: "no_traffic", entity_type: "watchdog", entity_id: "vpn" }, "diagnostic"),
  events.toTypedEvent({ event_id: "w2", timestamp: "2026-08-29T00:00:11Z", severity: "info", event_type: "no_traffic", entity_type: "watchdog", entity_id: "vpn" }, "diagnostic"),
  events.toTypedEvent({ event_id: "w3", timestamp: "2026-08-29T00:00:10Z", severity: "info", event_type: "no_traffic", entity_type: "watchdog", entity_id: "vpn" }, "diagnostic"),
]);
assert.strictEqual(grouped.length, 1);
assert.strictEqual(grouped[0].repeat_count, 3);

const labels = global.FwrouterLabels;
assert.deepStrictEqual(
  [labels.presentationState({ is_active: false }).state, labels.presentationState({ is_active: false }).severity],
  ["inactive", "inactive"],
);
assert.deepStrictEqual(
  [labels.presentationState({ reconcile_state: "stale" }).state, labels.presentationState({ reconcile_state: "stale" }).severity],
  ["warning", "warning"],
);
assert.deepStrictEqual(
  [labels.presentationState({ reconcile_state: "drift" }).state, labels.presentationState({ reconcile_state: "drift" }).severity],
  ["degraded", "warning"],
);
assert.deepStrictEqual(
  [labels.presentationState("unknown").state, labels.presentationState("unknown").severity, labels.presentationState("unknown").action],
  ["unknown", "info", ""],
);
assert.deepStrictEqual(
  [labels.presentationState({ health: { state: "unknown" } }).state, labels.presentationState({ health: { state: "unknown" } }).severity],
  ["unknown", "info"],
);
assert.strictEqual(labels.presentationState({ health: { state: "unknown" }, reconcile_state: "drift" }).state, "degraded");
assert.deepStrictEqual(
  [labels.presentationState({ runtime_state: "failed" }).state, labels.presentationState({ runtime_state: "failed" }).severity],
  ["failed", "error"],
);

assert.strictEqual(i18n.t("events.category.all"), "Все");
assert.strictEqual(i18n.t("events.category.error"), "Ошибки");
assert.strictEqual(i18n.t("events.category.routing"), "Маршрутизация");
assert.strictEqual(i18n.t("events.category.server"), "Серверы");
assert.strictEqual(i18n.t("events.category.system"), "Система");
assert.strictEqual(i18n.t("events.category.controls"), "Управление");
const auditView = events.toTypedEvent({
  event_id: "audit-view-1",
  timestamp: "2026-09-27T00:00:00Z",
  severity: "error",
  event_code: "client.mode_changed",
  event_class: "audit",
  event_type: "mutation_set_subject_admin_mode_success",
  category: "audit",
}, "audit");
assert.strictEqual(auditView.category, "audit");
assert.strictEqual(auditView.journal_category, "audit");
assert.strictEqual(auditView.severity, "info");
assert.strictEqual(auditView.level, "info");
assert.strictEqual(auditView.title, "Режим клиента изменён");
assert.strictEqual(events.matchesJournalTab(auditView, "error"), false);
assert.strictEqual(events.matchesJournalTab(auditView, "audit"), true);
const oldAudit = { event_id: "audit-old", timestamp: "2026-09-01T00:00:00Z", event_class: "audit" };
const noisyPayload = { audit: [], diagnostic: Array.from({ length: 301 }, (_, index) => ({ event_id: `diag-${index}` })) };
const auditMerged = events.mergeAuditEvents(noisyPayload, { audit: [oldAudit, oldAudit] });
assert.strictEqual(auditMerged.audit.length, 1);
assert.strictEqual(auditMerged.audit[0].event_id, "audit-old");
assert.strictEqual(auditMerged.diagnostic.length, 301);
const modeChange = events.toTypedEvent({
  event_id: "mode-change",
  event_code: "client.mode_changed",
  event_class: "audit",
  entity_type: "subject",
  entity_id: "subject-id",
  entity_label: "MacBook Air — Afonin",
  details: { previous_value: { desired_mode: "global" }, new_value: { desired_mode: "vpn" } },
}, "audit");
assert.strictEqual(modeChange.entity_label, "MacBook Air — Afonin");
assert.match(modeChange.safe_summary, /Режим клиента: Global \/ наследование → VPN/);
const membershipChange = events.toTypedEvent({
  event_id: "membership-change",
  event_code: "server.vpn_auto_membership_changed",
  event_class: "audit",
  entity_type: "server_assignment",
  entity_id: "vpn-auto",
  details: { added_count: 1, removed_count: 0, objects_added: ["Edge Europe"] },
}, "audit");
assert.strictEqual(membershipChange.entity_label, "Список VPN-auto");
assert.match(membershipChange.safe_summary, /Добавлено серверов: 1/);
assert.match(membershipChange.safe_summary, /Edge Europe/);
const memberChange = events.toTypedEvent({
  event_id: "member-change",
  event_type: "logical_member_health_transition",
  event_code: "HEALTH_MEMBER_STATE_CHANGED",
  event_class: "operational",
  entity_type: "vpn_member",
  details: { logical_server_label: "Laptop Exit", member_number: 2, old_status: "unknown", new_status: "stale" },
}, "operational");
assert.strictEqual(memberChange.entity_label, "Laptop Exit · участник VPN №2");
document.documentElement.dataset.locale = "en";
assert.strictEqual(i18n.t("events.category.all"), "All");
assert.strictEqual(i18n.t("events.category.error"), "Errors");
assert.strictEqual(i18n.t("events.category.routing"), "Routing");
assert.strictEqual(i18n.t("events.category.server"), "Servers");
assert.strictEqual(i18n.t("events.category.system"), "System");
assert.strictEqual(i18n.t("events.category.controls"), "Management");
const englishModeChange = events.toTypedEvent({
  event_id: "mode-change-en",
  event_code: "routing.global_mode_changed",
  event_class: "audit",
  entity_type: "routing",
  entity_id: "global",
  details: { previous_value: { mode: "direct" }, new_value: { mode: "vpn" } },
}, "audit");
assert.strictEqual(englishModeChange.entity_label, "Global routing");
assert.match(englishModeChange.safe_summary, /Routing mode: Direct → VPN/);
assert.strictEqual(events.toTypedEvent({
  event_id: "audit-view-2",
  timestamp: "2026-09-27T00:00:00Z",
  severity: "warning",
  event_code: "server.assignment_changed",
  event_class: "audit",
  category: "audit",
}, "audit").title, "Client server assignment changed");

console.log("settings-events journal tab semantics ok");
