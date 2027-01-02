const assert = require("assert");
const fs = require("fs");
const path = require("path");

const root = path.resolve(__dirname, "..");
const settings = fs.readFileSync(path.join(root, "static/js/settings.js"), "utf8");

const refreshMatch = settings.match(/async function refreshVpnSubscription\(\) \{([\s\S]*?)\n  \}/);
assert.ok(refreshMatch, "refreshVpnSubscription should exist.");

const refreshBody = refreshMatch[1];

assert.match(
  refreshBody,
  /window\.FwrouterUIAction\.runAction\(\{/,
  "Subscription refresh should use the shared UI action lifecycle.",
);
assert.match(
  refreshBody,
  /id:\s*"settings\.subscription\.refresh"/,
  "Subscription refresh should provide a stable action id.",
);
assert.match(
  refreshBody,
  /button:\s*el\("vpnSubscriptionRefresh"\)/,
  "Subscription refresh should use the refresh button as the button target.",
);
assert.match(
  refreshBody,
  /scope:\s*el\("vpnSubscriptionActions"\)/,
  "Subscription refresh should target only the subscription action row scope.",
);
assert.match(
  refreshBody,
  /resultTarget:\s*el\("vpnSubscriptionState"\)/,
  "Subscription refresh should use the existing state node as the result target.",
);
assert.match(
  refreshBody,
  /messageTarget:\s*el\("vpnSubscriptionState"\)/,
  "Subscription refresh should use the existing state node as the message target.",
);
assert.match(
  refreshBody,
  /pendingMessage:\s*"status\.updating"/,
  "Subscription refresh should preserve the previous pending message key.",
);
assert.match(
  refreshBody,
  /successMessage:\s*null[\s\S]*settings\.subscription\.outcome\.no_op[\s\S]*subscriptionOutcomeMessage/,
  "Subscription refresh should display the verified outcome, including no-op, after reload.",
);
assert.match(
  refreshBody,
  /failedMessage:\s*"status\.error_prefix"/,
  "Subscription refresh should use the existing localized error wrapper.",
);
assert.match(
  refreshBody,
  /fetchApiV2\(`\/subscription\/sources\/\$\{encodeURIComponent\(sourceRef\)\}\/refresh`,\s*\{\s*method:\s*"POST"\s*\}\)/,
  "Subscription refresh must target only the selected saved source.",
);
assert.match(
  refreshBody,
  /job:\s*\(result\) => result\?\.job\?\.job_id \|\| result\?\.job_id/,
  "Subscription refresh should poll the accepted targeted refresh job.",
);
assert.match(
  refreshBody,
  /invalidateSettingsCaches\(\["workspace",\s*"rules",\s*"health",\s*"servers"\]\)/,
  "Subscription refresh should keep the same cache invalidation.",
);
assert.match(
  refreshBody,
  /await loadSettingsWorkspace\(\);/,
  "Subscription refresh should keep the same post-refresh.",
);
assert.doesNotMatch(
  refreshBody,
  /closest\(/,
  "Subscription refresh should not discover targets with closest().",
);

const uiAction = fs.readFileSync(path.join(root, "static/js/fwrouter-ui-action.js"), "utf8");
assert.match(uiAction, /function finishAction/, "ActionManager should keep a success path.");
assert.match(uiAction, /function failAction/, "ActionManager should keep an error path.");

const createMatch = settings.match(/async function createSettingsExternalClient\(form\) \{([\s\S]*?)\n  \}/);
assert.ok(createMatch, "createSettingsExternalClient should exist.");
const createBody = createMatch[1];

assert.match(
  createBody,
  /window\.FwrouterUIAction\.runAction\(\{/,
  "External client create should use the shared UI action lifecycle.",
);
assert.match(
  createBody,
  /id:\s*"settings\.external_client\.create"/,
  "External client create should provide a stable action id.",
);
assert.match(
  createBody,
  /button:\s*submit/,
  "External client create should use the create button as the button target.",
);
assert.match(
  createBody,
  /scope:\s*form/,
  "External client create should target only the create form scope.",
);
assert.match(
  createBody,
  /resultTarget:\s*el\("settingsExternalClientCreateState"\)/,
  "External client create should use the existing status node as result target.",
);
assert.match(
  createBody,
  /messageTarget:\s*el\("settingsExternalClientCreateState"\)/,
  "External client create should use the existing status node as message target.",
);
assert.match(
  createBody,
  /disable:\s*\[aliasInput,\s*emailInput,\s*submit,\s*toggle\]/,
  "External client create should disable form controls while running.",
);
assert.match(
  createBody,
  /pendingMessage:\s*"status\.saving"/,
  "External client create should preserve the previous pending message key.",
);
assert.match(
  createBody,
  /successMessage:\s*"settings\.external_client\.created"/,
  "External client create should preserve the previous success message key.",
);
assert.match(
  createBody,
  /failedMessage:\s*"status\.error_prefix"/,
  "External client create should use the existing localized error wrapper.",
);
assert.match(
  createBody,
  /fetchApiV2\("\/xray\/clients"[\s\S]*method:\s*"POST"/,
  "External client create should keep the same backend API call.",
);
assert.match(
  createBody,
  /toggleSettingsExternalClientCreate\(false\)[\s\S]*settingsClientsTab\s*=\s*"external_client"[\s\S]*invalidateSettingsCaches\(\["workspace",\s*"inventory",\s*"display",\s*"rules",\s*"health"\]\)[\s\S]*await loadSettingsWorkspace\(\);[\s\S]*await loadSettingsInventory\(\{\s*force:\s*true,\s*live_observations:\s*true\s*\}\);/,
  "External client create should keep the same successful refresh sequence.",
);
assert.match(
  createBody,
  /\}\)\.catch\(\(\)\s*=>\s*\{\}\);/,
  "External client create should keep errors handled by UI lifecycle without bubbling to the delegated submit handler.",
);
assert.doesNotMatch(
  createBody,
  /closest\(/,
  "External client create should not discover targets with closest().",
);
assert.match(
  settings,
  /const VALIDATION_RESULT_ICON_MS = 30000;/,
  "Validation result markers should stay visible for about 30 seconds.",
);
assert.match(
  settings,
  /const VALIDATION_RESULT_FLASH_MS = 4500;/,
  "Validation color flash should stay short.",
);
assert.match(
  settings,
  /function flashValidationTarget\(node,\s*tone = "error"\)/,
  "Settings validation feedback should target explicit nodes instead of broad scope helpers.",
);
assert.doesNotMatch(
  settings,
  /createPendingHelpers|flashScopeResult/,
  "Settings mutation validation should not use legacy broad visual lifecycle helpers.",
);
assert.match(
  createBody,
  /flashValidationTarget\(aliasInput \|\| el\("settingsExternalClientCreateState"\),\s*"error"\)/,
  "External client alias validation should flash the input or explicit message target.",
);
assert.match(
  createBody,
  /flashValidationTarget\(emailInput \|\| el\("settingsExternalClientCreateState"\),\s*"error"\)/,
  "External client email validation should flash the input or explicit message target.",
);

function bodyBetween(start, end) {
  const startIndex = settings.indexOf(start);
  assert.notStrictEqual(startIndex, -1, `${start} should exist.`);
  const endIndex = end ? settings.indexOf(end, startIndex + start.length) : -1;
  return settings.slice(startIndex, endIndex === -1 ? undefined : endIndex);
}

assert.match(
  settings,
  /const SETTINGS_TAB_STORAGE_KEY = "fwrouter\.ui\.settingsTab\.v1"/,
  "Settings should persist the last selected tab under a stable storage key.",
);
assert.match(
  settings,
  /let settingsTab = readStoredSettingsTab\(\);/,
  "Settings should restore the last tab before bootstrap loaders run.",
);
assert.match(
  settings,
  /function normalizeSettingsTab\(value\)[\s\S]*SETTINGS_TAB_VALUES\.has\(normalized\) \? normalized : "all"/,
  "Settings should validate restored tab values.",
);
assert.match(
  settings,
  /function persistSettingsTab\(value\)[\s\S]*window\.localStorage\.setItem\(SETTINGS_TAB_STORAGE_KEY, normalizeSettingsTab\(value\)\)/,
  "Settings tab changes should be saved to localStorage.",
);
assert.match(
  settings,
  /if \(source === "controls"\) \{[\s\S]*setSettingsTab\(source\);[\s\S]*syncSettingsTabs\(\);[\s\S]*loadSettingsProxyServers\(true\);[\s\S]*return;/,
  "Opening Settings Controls should persist the tab and force-refresh the proxy list.",
);
assert.match(
  settings,
  /if \(isJournalTab\(settingsTab\)\) \{[\s\S]*loadSettingsLogs\(\{ source: settingsTab \}\);[\s\S]*\} else if \(settingsTab === "controls"\) \{[\s\S]*loadSettingsProxyServers\(true\);/,
  "Reloading Settings on a restored Controls tab should immediately load the proxy list.",
);
assert.match(
  settings,
  /const custom = \(settingsServers \|\| \[\]\)\.filter\(\(server\) => String\(server\.kind \|\| ""\) === "custom_https_proxy"\)/,
  "Settings proxy rendering should keep showing custom proxy rows from the servers API.",
);
assert.match(
  fs.readFileSync(path.join(root, "index.html"), "utf8"),
  /id="settingsRulesActions"[\s\S]*id="vpnSubscriptionActions"[\s\S]*id="settingsProxyForm"[\s\S]*id="settingsProxyActions"/,
  "Settings markup should expose narrow action/form scopes for rules, subscription, and proxy actions.",
);
assert.match(
  settings,
  /function settingsProxyScope\(\) \{\s*return el\("settingsProxyForm"\) \|\| el\("settingsProxyActions"\);\s*\}/,
  "Proxy create should scope pending feedback to the form/actions instead of the whole proxy card body.",
);
assert.doesNotMatch(
  settings,
  /settingsProxyScope\(\)[\s\S]*settings-proxy-card__body/,
  "Proxy create scope should not include the proxy list/card body.",
);

const migratedSimpleSettingsActions = [
  {
    name: "Rules save",
    body: bodyBetween("async function saveRules()", "async function saveVpnSubscriptionUrl()"),
    id: "settings.rules.save",
    api: /fetchApiV2\("\/rules\/manual"[\s\S]*method:\s*"POST"/,
    button: /button:\s*el\("rulesSave"\)/,
    scope: /scope:\s*el\("settingsRulesActions"\)/,
    result: /resultTarget:\s*el\("rulesState"\)/,
    message: /messageTarget:\s*el\("rulesState"\)/,
    disable: /disable:\s*\[el\("rulesText"\),\s*el\("rulesSave"\)\]/,
    pending: /pendingMessage:\s*"status\.saving"/,
    success: /successMessage:\s*null/,
    refresh: /invalidateSettingsCaches\(\["rules",\s*"health"\]\)[\s\S]*await loadRulesUpstreamStatus\(\);/,
  },
  {
    name: "Proxy create",
    body: bodyBetween("async function createSettingsProxy()", "async function deleteSettingsProxy"),
    id: "settings.proxy.create",
    api: /fetchApiV2\("\/servers\/custom\/proxy"[\s\S]*method:\s*"POST"/,
    button: /button:\s*el\("settingsProxyCreate"\)/,
    scope: /scope:\s*settingsProxyScope\(\)/,
    result: /resultTarget:\s*el\("settingsProxyState"\)/,
    message: /messageTarget:\s*el\("settingsProxyState"\)/,
    disable: /disable:\s*settingsProxyControls\(\)/,
    pending: /pendingMessage:\s*"status\.saving"/,
    success: /successMessage:\s*"status\.ready"/,
    refresh: /setSettingsProxyType\("http"\)[\s\S]*await loadSettingsProxyServers\(true\);/,
  },
  {
    name: "Proxy delete",
    body: bodyBetween("async function deleteSettingsProxy", "async function saveSettingsItem"),
    id: "settings.proxy.delete",
    api: /fetchApiV2\(`\/servers\/custom\/proxy\/\$\{encodeURIComponent\(normalized\)\}\?requested_by=ui`[\s\S]*method:\s*"DELETE"/,
    button: /button:\s*triggerNode/,
    scope: /scope:\s*settingsProxyRowFromButton\(triggerNode\) \|\| el\("settingsProxyList"\)/,
    result: /resultTarget:\s*el\("settingsProxyState"\)/,
    message: /messageTarget:\s*el\("settingsProxyState"\)/,
    disable: /disable:\s*\[triggerNode\]/,
    pending: /pendingMessage:\s*"status\.deleting"/,
    success: /successMessage:\s*"status\.ready"/,
    refresh: /await loadSettingsProxyServers\(true\);/,
  },
  {
    name: "External client delete",
    body: bodyBetween("async function deleteSettingsExternalClient(clientId, triggerNode)", "async function deleteSettingsExternalClientGroup"),
    id: "settings.external_client.delete",
    api: /fetchApiV2\(`\/xray\/clients\/\$\{encodeURIComponent\(normalized\)\}`[\s\S]*method:\s*"DELETE"/,
    button: /button:\s*triggerNode/,
    scope: /scope:\s*getSettingsClientRow\(normalized\)/,
    result: /resultTarget:\s*el\("settingsClientsState"\)/,
    message: /messageTarget:\s*el\("settingsClientsState"\)/,
    disable: /disable:\s*\[triggerNode\]/,
    pending: /pendingMessage:\s*"status\.deleting"/,
    success: /successMessage:\s*"status\.ok"/,
    refresh: /invalidateSettingsCaches\(\["workspace",\s*"inventory",\s*"rules",\s*"health"\]\)[\s\S]*await loadSettingsWorkspace\(\);/,
  },
  {
    name: "External client group delete",
    body: bodyBetween("async function deleteSettingsExternalClientGroup", "async function deleteSettingsSystemSubject"),
    id: "settings.external_client_group.delete",
    api: /fetchApiV2\(`\/xray\/subscription-profiles\/\$\{encodeURIComponent\(deleteRef\)\}`[\s\S]*method:\s*"DELETE"/,
    button: /button:\s*triggerNode/,
    scope: /scope:\s*getSettingsClientRow\(normalized\)/,
    result: /resultTarget:\s*el\("settingsClientsState"\)/,
    message: /messageTarget:\s*el\("settingsClientsState"\)/,
    disable: /disable:\s*\[triggerNode\]/,
    pending: /pendingMessage:\s*"status\.deleting"/,
    success: /successMessage:\s*"status\.ok"/,
    refresh: /invalidateSettingsCaches\(\["workspace",\s*"inventory",\s*"rules",\s*"health"\]\)[\s\S]*await loadSettingsWorkspace\(\);/,
  },
  {
    name: "System subject delete",
    body: bodyBetween("async function deleteSettingsSystemSubject", "function toggleSettingsTrafficChoice"),
    id: "settings.system_subject.delete",
    api: /fetchApiV2\(`\/system-subjects\/\$\{encodeURIComponent\(normalized\)\}\?requested_by=ui`[\s\S]*method:\s*"DELETE"/,
    button: /button:\s*triggerNode/,
    scope: /scope:\s*getSettingsClientRow\(normalized\)/,
    result: /resultTarget:\s*el\("settingsClientsState"\)/,
    message: /messageTarget:\s*el\("settingsClientsState"\)/,
    disable: /disable:\s*\[triggerNode\]/,
    pending: /pendingMessage:\s*"status\.deleting"/,
    success: /successMessage:\s*"status\.ok"/,
    refresh: /invalidateSettingsCaches\(\["workspace",\s*"inventory",\s*"health"\]\)[\s\S]*await loadSettingsWorkspace\(\);/,
  },
];

const groupDeleteBody = bodyBetween("async function deleteSettingsExternalClientGroup", "async function deleteSettingsSystemSubject");
assert.match(groupDeleteBody, /group\?\.delete_ref/);
assert.doesNotMatch(groupDeleteBody, /subscription_url|xray-subscription:|slice\(|subscription_enabled|\.enabled/);

migratedSimpleSettingsActions.forEach((action) => {
  assert.match(
    action.body,
    /window\.FwrouterUIAction\.runAction\(\{/,
    `${action.name} should use the shared UI action lifecycle.`,
  );
  assert.match(action.body, new RegExp(`id:\\s*"${action.id.replace(/[.]/g, "\\.")}"`), `${action.name} should provide a stable action id.`);
  assert.match(action.body, action.api, `${action.name} should keep the same backend API call.`);
  assert.match(action.body, action.button, `${action.name} should use an explicit button target.`);
  assert.match(action.body, action.scope, `${action.name} should use an explicit narrow scope target.`);
  assert.match(action.body, action.result, `${action.name} should use the existing status node as result target.`);
  assert.match(action.body, action.message, `${action.name} should use the existing status node as message target.`);
  assert.match(action.body, action.disable, `${action.name} should disable only explicit controls.`);
  assert.match(action.body, action.pending, `${action.name} should use the existing pending i18n key.`);
  assert.match(action.body, action.success, `${action.name} should preserve the previous success behavior.`);
  assert.match(action.body, /failedMessage:\s*"status\.error_prefix"/, `${action.name} should keep the existing localized error wrapper.`);
  assert.match(action.body, action.refresh, `${action.name} should keep the previous refresh side effects.`);
  assert.match(action.body, /\}\)\.catch\(/, `${action.name} should keep delegated handlers from receiving handled UI errors.`);
  assert.doesNotMatch(action.body, /closest\(/, `${action.name} should not discover lifecycle targets with closest().`);
});

assert.match(
  settings,
  /deleteSettingsExternalClient\(id,\s*deleteBtn\)[\s\S]*deleteSettingsExternalClientGroup\(id,\s*deleteBtn\)[\s\S]*deleteSettingsSystemSubject\(id,\s*deleteBtn\)/,
  "Delegated settings client delete handlers should pass the real action button target.",
);
assert.match(
  settings,
  /deleteSettingsProxy\(serverId,\s*deleteProxyBtn\)/,
  "Delegated proxy delete handler should pass the real action button target.",
);

const migratedMediumSettingsActions = [
  {
    name: "Subscription save",
    body: bodyBetween("async function saveVpnSubscriptionUrl()", "async function refreshVpnSubscription()"),
    id: "settings.subscription.save",
    api: /fetchApiV2\("\/subscription"[\s\S]*method:\s*"POST"/,
    button: /button:\s*el\("vpnSubscriptionSave"\)/,
    scope: /scope:\s*el\("vpnSubscriptionActions"\)/,
    result: /resultTarget:\s*el\("vpnSubscriptionState"\)/,
    message: /messageTarget:\s*el\("vpnSubscriptionState"\)/,
    disable: /disable:\s*\[[\s\S]*vpnSubscriptionUrlInputs\(\)[\s\S]*el\("vpnSubscriptionAddUrl"\)[\s\S]*el\("vpnSubscriptionSave"\)[\s\S]*\]/,
    pending: /pendingMessage:\s*"status\.saving"/,
    success: /successMessage:\s*null/,
    failed: /failedMessage:\s*\{\s*key:\s*"status\.error_prefix"[\s\S]*"settings\.subscription\.batch\.failed"/,
    refresh: /lastVpnSubscriptionBatchResult\s*=\s*normalizeSubscriptionOperationResult\(data\)[\s\S]*subscriptionOutcomeMessage[\s\S]*invalidateSettingsCaches\(\["workspace",\s*"health",\s*"servers"\]\)[\s\S]*await loadSettingsWorkspace\(\);/,
  },
  {
    name: "Rules apply",
    body: bodyBetween("async function refreshRules()", "async function updateAllRules()"),
    id: "settings.rules.apply",
    api: /fetchApiV2\("\/rules\/manual\/apply"[\s\S]*method:\s*"POST"/,
    button: /button:\s*el\("rulesRefresh"\)/,
    scope: /scope:\s*el\("settingsRulesActions"\)/,
    result: /resultTarget:\s*el\("rulesState"\)/,
    message: /messageTarget:\s*el\("rulesState"\)/,
    disable: /disable:\s*\[el\("rulesText"\),\s*el\("rulesRefresh"\),\s*el\("rulesSave"\)\]/,
    pending: /pendingMessage:\s*"status\.applying"/,
    success: /successMessage:\s*"status\.ok"/,
    failed: /failedMessage:\s*"status\.error_prefix"/,
    refresh: /invalidateSettingsCaches\(\["rules",\s*"health"\]\)[\s\S]*await loadRules\(\{\s*force:\s*true\s*\}\);/,
    errorSideEffect: /catch\(async \(e\)[\s\S]*await loadRulesUpstreamStatus\(\);[\s\S]*renderRulesStatus/,
  },
  {
    name: "Rules full update",
    body: bodyBetween("async function updateAllRules()", "async function saveRules()"),
    id: "settings.rules.full_update",
    api: /fetchApiV2\("\/rules\/full-update"[\s\S]*method:\s*"POST"/,
    button: /button:\s*el\("rulesRefreshAll"\)/,
    scope: /scope:\s*el\("settingsRulesActions"\)/,
    result: /resultTarget:\s*el\("rulesState"\)/,
    message: /messageTarget:\s*el\("rulesState"\)/,
    disable: /disable:\s*\[el\("rulesText"\),\s*el\("rulesRefresh"\),\s*el\("rulesRefreshAll"\),\s*el\("rulesSave"\)\]/,
    pending: /pendingMessage:\s*"status\.refreshing"/,
    success: /successMessage:\s*null/,
    failed: /failedMessage:\s*"status\.error_prefix"/,
    refresh: /invalidateSettingsCaches\(\["rules",\s*"health",\s*"inventory"\]\)[\s\S]*await loadRules\(\{\s*force:\s*true\s*\}\);[\s\S]*await loadSettingsWorkspace\(\);[\s\S]*settings\.rules\.result\.updated/,
    errorSideEffect: /catch\(async \(e\)[\s\S]*await loadRulesUpstreamStatus\(\);/,
  },
  {
    name: "External connection create",
    body: bodyBetween("async function submitSettingsExternalSystem", "function buildSettingsConnectionPatchPayload"),
    id: "settings.external_connection.create",
    api: /fetchApiV2\("\/ui\/external-connections"[\s\S]*method:\s*"POST"/,
    button: /button:\s*submit/,
    scope: /scope:\s*form/,
    result: /resultTarget:\s*el\("settingsClientsState"\)/,
    message: /messageTarget:\s*el\("settingsClientsState"\)/,
    disable: /disable:\s*settingsFormControls\(form\)/,
    pending: /pendingMessage:\s*"status\.saving"/,
    success: /successMessage:\s*"status\.ok"/,
    failed: /failedMessage:\s*"status\.error_prefix"/,
    refresh: /closeSettingsExternalSystemDialog\(\)[\s\S]*invalidateSettingsCaches\(\["workspace",\s*"inventory",\s*"display",\s*"health"\]\)[\s\S]*await loadSettingsWorkspace\(\);[\s\S]*settingsClientsTab\s*=\s*"connections"/,
  },
  {
    name: "External connection update",
    body: bodyBetween("async function saveSettingsConnectionDetails", "function syncSettingsConnectionEditForm"),
    id: "settings.external_connection.update",
    api: /fetchApiV2\(`\/ui\/external-connections\/\$\{encodeURIComponent\(connectionId\)\}`[\s\S]*method:\s*"PATCH"/,
    button: /button:\s*submit/,
    scope: /scope:\s*form/,
    result: /resultTarget:\s*el\("settingsClientsState"\)/,
    message: /messageTarget:\s*el\("settingsClientsState"\)/,
    disable: /disable:\s*settingsFormControls\(form\)/,
    pending: /pendingMessage:\s*"status\.saving"/,
    success: /successMessage:\s*"status\.ok"/,
    failed: /failedMessage:\s*"status\.error_prefix"/,
    refresh: /invalidateSettingsCaches\(\["workspace",\s*"inventory",\s*"display",\s*"health"\]\)[\s\S]*await loadSettingsWorkspace\(\);[\s\S]*openSettingsConnectionDetails\(connectionId\);/,
  },
  {
    name: "External connection delete",
    body: bodyBetween("async function deleteSettingsExternalSystem", "function wire()"),
    id: "settings.external_connection.delete",
    api: /fetchApiV2\(`\/ui\/external-connections\/\$\{encodeURIComponent\(connectionId\)\}`[\s\S]*method:\s*"DELETE"/,
    button: /button,\s*\n\s*scope:\s*getSettingsSystemRow\(connectionId\) \|\| button/,
    scope: /scope:\s*getSettingsSystemRow\(connectionId\) \|\| button/,
    result: /resultTarget:\s*el\("settingsClientsState"\)/,
    message: /messageTarget:\s*el\("settingsClientsState"\)/,
    disable: /disable:\s*\[button\]/,
    pending: /pendingMessage:\s*"status\.deleting"/,
    success: /successMessage:\s*"status\.ok"/,
    failed: /failedMessage:\s*"status\.error_prefix"/,
    refresh: /closeSettingsConnectionDetails\(\)[\s\S]*invalidateSettingsCaches\(\["workspace",\s*"inventory",\s*"display",\s*"health"\]\)[\s\S]*await loadSettingsWorkspace\(\);[\s\S]*settingsClientsTab\s*=\s*"connections"/,
  },
];

migratedMediumSettingsActions.forEach((action) => {
  assert.match(action.body, /window\.FwrouterUIAction\.runAction\(\{/, `${action.name} should use the shared UI action lifecycle.`);
  assert.match(action.body, new RegExp(`id:\\s*"${action.id.replace(/[.]/g, "\\.")}"`), `${action.name} should provide a stable action id.`);
  assert.match(action.body, action.api, `${action.name} should keep the same backend API call.`);
  assert.match(action.body, action.button, `${action.name} should use an explicit button target.`);
  assert.match(action.body, action.scope, `${action.name} should use an explicit narrow scope target.`);
  assert.match(action.body, action.result, `${action.name} should use the existing status node as result target.`);
  assert.match(action.body, action.message, `${action.name} should use the existing status node as message target.`);
  assert.match(action.body, action.disable, `${action.name} should disable only explicit controls.`);
  assert.match(action.body, action.pending, `${action.name} should use the existing pending i18n key.`);
  assert.match(action.body, action.success, `${action.name} should preserve the previous success behavior.`);
  assert.match(action.body, action.failed, `${action.name} should keep localized error behavior.`);
  assert.match(action.body, action.refresh, `${action.name} should keep previous refresh side effects.`);
  if (action.errorSideEffect) assert.match(action.body, action.errorSideEffect, `${action.name} should keep its previous error side effect.`);
});

const visibilityBody = bodyBetween("async function toggleSettingsVisibility(", "function getSettingsSystemRow(");
assert.match(visibilityBody, /scope:\s*row \|\| button/);
assert.doesNotMatch(visibilityBody, /applyDisplaySettings|loadSettingsWorkspace|renderSettingsClients|renderSettingsConnections|openSettingsConnectionDetails/);

const saveSettingsItemBody = bodyBetween(
  "async function saveSettingsItem(subjectId, forcedMode, triggerNode)",
  "async function deleteSettingsExternalClient",
);

assert.match(
  saveSettingsItemBody,
  /window\.FwrouterUIAction\.runAction\(\{/,
  "Settings item save should use the shared UI action lifecycle.",
);
assert.match(
  saveSettingsItemBody,
  /id:\s*"settings\.client\.save"/,
  "Settings item save should provide a stable action id.",
);
assert.match(
  saveSettingsItemBody,
  /button:\s*actionButton[\s\S]*scope:\s*row \|\| actionButton[\s\S]*resultTarget:\s*el\("settingsClientsState"\)[\s\S]*messageTarget:\s*el\("settingsClientsState"\)/,
  "Settings item save should use explicit button, row scope, result target, and message target.",
);
assert.match(
  saveSettingsItemBody,
  /disable:\s*controls/,
  "Settings item save should disable only controls from the current row.",
);
assert.match(
  saveSettingsItemBody,
  /pendingMessage:\s*"status\.saving"[\s\S]*successMessage:\s*"status\.ok"[\s\S]*failedMessage:\s*"status\.error_prefix"/,
  "Settings item save should use existing i18n lifecycle keys.",
);
assert.match(
  saveSettingsItemBody,
  /settingsClientActionAdapter\(client\)[\s\S]*fetchApiV2\(`\/xray\/clients\/\$\{encodeURIComponent\(clientId\)\}`[\s\S]*method:\s*"PATCH"/,
  "Settings item save should keep the Xray client PATCH branch.",
);
assert.match(
  saveSettingsItemBody,
  /fetchApiV2\(`\/subjects\/\$\{encodeURIComponent\(normalized\)\}\/alias`[\s\S]*method:\s*"PATCH"/,
  "Settings item save should keep the subject alias PATCH branch.",
);
assert.match(
  saveSettingsItemBody,
  /return fetchApiV2\(`\/subjects\/\$\{encodeURIComponent\(normalized\)\}\/mode`[\s\S]*method:\s*"POST"[\s\S]*actor_scope:\s*"admin"[\s\S]*run_now:\s*false/,
  "Settings item save should keep the subject mode POST payload.",
);
assert.match(
  saveSettingsItemBody,
  /job:\s*\(modeAction\) => modeAction\?\.job\?\.job_id/,
  "Settings item save should expose the mode job id to ActionManager polling.",
);
assert.match(
  saveSettingsItemBody,
  /onProgress:\s*\(status\) => status === "queued" \? "status\.queued" : "status\.applying"/,
  "Settings item save should keep queued/applying progress messages through ActionManager.",
);
assert.match(
  saveSettingsItemBody,
  /saveTrafficPreference\(normalized, selectedTraffic\)[\s\S]*invalidateSettingsCaches\(\["workspace",\s*"inventory",\s*"display",\s*"rules",\s*"health"\]\)[\s\S]*await loadSettingsWorkspace\(\);/,
  "Settings item save should keep the row-specific traffic update and workspace refresh.",
);
assert.match(
  saveSettingsItemBody,
  /return \{ resultTarget: freshRow \|\| freshSaveButton \|\| freshModeSelect \|\| actionButton \};/,
  "Settings item save should retarget success feedback after row refresh.",
);
assert.doesNotMatch(
  saveSettingsItemBody,
  /setPendingStateMany|setPendingScope|finally\s*\{/,
  "Settings item save should not keep manual pending lifecycle cleanup.",
);

async function lanDraftCases() {
  // Rebuild controls from the actual inventory markup, not the pre-refresh objects.
  let rows;
  function getAttribute(key) {
    if (key === "aria-busy") return this.busy ?? null;
    return key === "aria-pressed" ? this.pressed : null;
  }
  function setPending(scope, controls, pending) {
    scope.busy = String(pending);
    for (const control of controls.filter(Boolean)) {
      control.busy = pending ? "true" : null;
      control.disabled = pending;
    }
  }
  function visibilityButton(dataset, pressed) {
    return { dataset, pressed, disabled: false, getAttribute, closest: () => null,
      classList: { toggle() {} }, setAttribute(key, value) { if (key === "aria-pressed") this.pressed = value; } };
  }
  const docker = visibilityButton({ settingsSystemToggle: "docker" }, "true");
  const wrap = {
    meta: {},
    querySelectorAll: () => rows,
    set innerHTML(html) {
      this.markup = html;
      rows = html.split('data-settings-client-row="').slice(1).map(body => {
        const id = body.split('"')[0];
        const alias = { value: body.match(/data-settings-alias-for="[^"]+"\s+value="([^"]*)"/)[1] };
        const [, original, attrs, choices] = body.match(/data-settings-mode-original="([^"]*)"([^>]*)>([\s\S]*?)<\/select>/);
        const options = [...choices.matchAll(/<option value="([^"]*)"([^>]*)>([^<]*)/g)].map(([, value, flags, textContent]) =>
          ({ value, textContent, selected: flags.includes("selected"), disabled: flags.includes("disabled") }));
        const select = {
          dataset: { settingsModeOriginal: original }, options, disabled: attrs.includes("disabled"),
          value: options.find(option => option.selected)?.value, dispatchEvent() {},
          get selectedOptions() { return options.filter(option => option.value === this.value); },
        };
        const buttons = [...body.matchAll(/data-settings-mode-value="[^"]+"\s+data-mode="([^"]+)"\s+aria-selected="([^"]+)"/g)]
          .map(([, mode, selected]) => ({ dataset: { mode }, "aria-selected": selected,
            classList: { toggle() {} }, setAttribute(key, value) { this[key] = value; } }));
        const power = { pressed: body.match(/data-settings-power-toggle="[^"]+"[^>]*aria-pressed="([^"]+)"/)?.[1] };
        const [, target, pressed] = body.match(/data-settings-admin-visibility="([^"]+)"[^>]*aria-pressed="([^"]+)"/);
        const visibility = visibilityButton({ settingsAdminVisibility: target }, pressed);
        const metrics = [...body.matchAll(/data-settings-traffic-choice="[^"]+"\s+data-metric="([^"]+)"\s+aria-pressed="([^"]+)"/g)]
          .map(([, metric, pressed]) => ({ dataset: { settingsTrafficChoice: id, metric }, pressed,
            setAttribute(key, value) { this.pressed = value; },
            classList: { contains: () => pressed === "true", toggle: (_, value) => { pressed = String(value); } } }));
        const save = { dataset: { settingsSaveItem: body.match(/data-settings-save-item="([^"]+)"/)[1] },
          disabled: false, getAttribute, classList: new Set() };
        return {
          dataset: { settingsClientRow: id }, alias, select, buttons, save, power, visibility, metrics,
          label: { textContent: body.match(/data-settings-mode-label="[^"]+">([^<]*)/)[1] },
          classList: new Set(), getAttribute,
          querySelectorAll: key => key.includes("traffic-choice") ? metrics : buttons,
          querySelector(key) {
            if (key.includes("admin-visibility")) return this.visibility;
            if (key.includes("save-item")) return this.save;
            return key.includes("alias-for") ? alias : key.includes("mode-for") ? select : null;
          },
        };
      });
    },
  };
  const row = id => rows.find(item => item.dataset.settingsClientRow === id);
  const listeners = new Map();
  const document = {
    documentElement: { dataset: { view: "settings" } },
    addEventListener(type, fn) { listeners.set(type, fn); },
    dispatchEvent(event) { listeners.get(event.type)?.(event); },
    querySelectorAll(selector) {
      const item = row(selector.split('"')[1]);
      if (selector.includes("traffic-choice")) return item?.metrics || [];
      if (selector.includes("admin-visibility")) return [item.visibility];
      return selector.includes("system-toggle") ? [docker] : [];
    },
    querySelector(selector) {
      const [, key, id] = selector.match(/^\[data-settings-([\w-]+)="([^"]+)"\]$/);
      const item = row(id);
      return { "client-row": item, "mode-root": item, "mode-label": item?.label, "power-toggle": item?.power,
        "mode-for": item?.select, "alias-for": item?.alias, "save-item": item?.save }[key] || null;
    },
  };
  const writes = [], errors = [];
  let release, rejectInventory, delayVisibility, delayMetricPut, rejectVisibility = false;
  let display = { hidden_subject_ids: [], system_visibility: { docker: true }, subject_traffic_preferences: {} };
  let workspaceReads = 0, inventoryReads = 0;
  const delayed = [];
  function delayWorkspace() {
    let start, finish, fail;
    const started = new Promise(resolve => { start = resolve; });
    delayed.push(() => new Promise((resolve, reject) => {
      const snapshot = display;
      finish = () => resolve({ workspace: { display_settings: snapshot } });
      fail = () => reject(new Error("workspace unavailable"));
      start();
    }));
    return { started, release: () => finish(), reject: () => fail() };
  }
  const window = {
    FwrouterUI: { escapeHtml: String, trafficMetricLabel: String, formatTrafficBytes: String },
    FwrouterSettingsEvents: { freshnessFor: () => ({ text: '', state: 'unknown' }) },
    FwrouterUIAction: { async runAction(opts) {
      setPending(opts.scope, opts.disable, true);
      try {
        const action = await opts.action();
        await opts.refresh(action, action.job && { job_id: action.job.job_id, status: "success" });
      } finally {
        setPending(opts.scope, opts.disable, false);
      }
    } },
  };
  for (const file of ["fwrouter-labels.js", "fwrouter-settings-inventory.js"]) {
    new Function("window", fs.readFileSync(path.join(root, "static/js", file), "utf8"))(window);
  }
  const lan = { subject_id: "B", inventory_role: "lan_client", implementation_kind: "lan",
    mac_address: "02:00:00:00:00:02", is_active: true, supports_expected_alias: true,
    alias: null, display_name: "Laptop", committed_desired_mode: "DISABLED", effective_mode: "DIRECT" };
  const a = { ...lan, subject_id: "A", mac_address: "02:00:00:00:00:01" };
  const fetchApiV2 = async (url, opts) => {
    if (url === "/ui/settings/workspace") {
      workspaceReads++;
      return delayed.length ? delayed.shift()() : { workspace: { display_settings: display } };
    }
    if (url.startsWith("/ui/settings/inventory?")) {
      inventoryReads++;
      return new Promise((resolve, reject) => { release = resolve; rejectInventory = reject; });
    }
    if (url === "/ui/settings/display" && !opts.method) {
      return { display_settings: display, supports_traffic_pair_update: true };
    }
    const data = JSON.parse(opts.body);
    writes.push([url, data]);
    if (url === "/ui/settings/display") {
      assert.strictEqual(opts.method, "PUT");
      const pair = data.subject_traffic_preferences?.[0];
      const hidden = data.hidden_subject_ids?.[0];
      const system = data.system_visibility?.[0];
      if (pair) display = { ...display, subject_traffic_preferences: { [pair.subject_id]: pair.selected } };
      if (pair && delayMetricPut) await delayMetricPut();
      if (hidden && delayVisibility) await delayVisibility();
      if (hidden && !rejectVisibility) {
        const ids = display.hidden_subject_ids.filter(id => id !== hidden.subject_id);
        display = { ...display, hidden_subject_ids: hidden.hidden ? [...ids, hidden.subject_id] : ids };
      }
      if (system) display = { ...display, system_visibility: { [system.system_id]: system.visible } };
      return { display_settings: display };
    }
    if (opts.method === "POST") return { job: { job_id: "mode" } };
    const client = url === "/subjects/A/alias" ? a : lan;
    return { subject: { ...client, alias: data.alias, subject_role: client.inventory_role,
      detail: { mac_address: client.mac_address } } };
  };
  const api = new Function("document", "window", "wrap", "fetchApiV2", "errors", [
    bodyBetween("let vpnSubscriptionSavedOnServer =", "let settingsLogSearchTimer ="),
    bodyBetween("const READ_CACHE_TTL_MS =", "const settingsReadCache ="),
    "const { settingsModeOptions, subjectAliasPayload, subjectAliasConfirmed, subjectModeRejected, subjectDomainCategory } = window.FwrouterLabels;",
    "const { renderSettingsClientsHtml, settingsClientActionAdapter, normalizeTrafficPreferences, TRAFFIC_METRIC_KEYS } = window.FwrouterSettingsInventory;",
    'const modeLabel = window.FwrouterLabels.settingsModeLabel, escapeHtml = window.FwrouterUI.escapeHtml;',
    'const CSS = { escape: id => id }, Event = class {}, renderSettingsCounts = () => "counts";',
    'const el = id => ({ settingsClientsWrap: wrap, settingsClientsMeta: wrap.meta })[id] || null;',
    'const settingsReadCache = { inventory: new Map(), events: { payload: {} } }, settingsTab = "all", dataStore = null;',
    'const noop = () => {}, t = key => key, actionMessage = String, setText = (_, msg) => errors.push(msg);',
    'const syncSettingsClientTabs = noop, syncSettingsExternalClientCreate = noop, clearDynamicStatus = noop, setDynamicStatus = noop;',
    'const normalizeSubscriptionPayload = noop, subscriptionMetadataUrls = () => [], renderVpnSubscriptionDeleteSources = noop;',
    'const renderVpnAutoExclusiveControls = noop, renderProviderManagedControls = noop, syncVpnSubscriptionHint = noop;',
    'const renderSubscriptionMeta = noop, CustomEvent = class {};',
    'const renderProxyList = noop, isJournalTab = () => true, renderSettingsLogsPayload = noop, syncVpnSubscriptionDynamicLabels = noop;',
    bodyBetween("function slugifySystemId(", "function settingsConnectionById("),
    bodyBetween("function queueDisplayWrite(", "function renderSubscriptionMeta("),
    bodyBetween("function applyDisplaySettings(", "function mountClientListSetting("),
    bodyBetween("function cacheNow(", "function updateRefreshStatus("),
    bodyBetween("function renderSettingsClients()", "function closeSettingsModeDropdowns("),
    bodyBetween("function setSettingsModeValue(", "function toggleSettingsModeDropdown("),
    bodyBetween("function inventoryRolesForDomainTab(", "function mergeSettingsInventoryHealth("),
    bodyBetween("async function loadSettingsInventory(", "async function loadSettingsProxyServers("),
    bodyBetween("function toggleSettingsTrafficChoice(", "function addSettingsExternalSystem("),
    saveSettingsItemBody,
    bodyBetween('document.addEventListener("fwrouter:locale",', "\n})();"),
    'return { render: renderSettingsInventoryPayload, save: saveSettingsItem, choose: setSettingsModeValue,',
    '  pick: toggleSettingsTrafficChoice, toggle: toggleSettingsVisibility, load: loadSettingsWorkspace,',
    '  tab(value, options) { settingsClientsTab = value; return loadSettingsInventory(options); },',
    '  system: () => settingsSystemVisibility.docker,',
    '  pending: (tab = "all") => getInventoryCacheEntry(tab).promise };',
  ].join("\n"))(document, window, wrap, fetchApiV2, errors);

  api.render({ items: [{ ...a }, { ...lan }] });
  row("A").alias.value = "Desk";
  await api.save("A");
  const pending = api.pending();
  assert.ok(pending && release, "A's workspace refresh must have started the inventory read");
  const old = row("B");
  old.alias.value = "  Study  ";
  api.choose("B", "vpn");
  release({ items: [{ ...a, alias: "Desk" }, { ...lan, effective_mode: "VPN" }] });
  await pending;
  const b = row("B");
  assert.notStrictEqual(b, old);
  assert.strictEqual(b.alias.value, "  Study  ");
  assert.strictEqual(b.select.value, "vpn");
  assert.strictEqual(b.select.dataset.settingsModeOriginal, "disabled");
  assert.strictEqual(b.select.dataset.settingsModeDirty, "1");
  assert.strictEqual(b.label.textContent, "mode.vpn");
  assert.deepStrictEqual(b.buttons.filter(button => button["aria-selected"] === "true").map(button => button.dataset.mode), ["vpn"]);
  assert.strictEqual(b.power.pressed, "false");
  assert.ok(b.classList.has("is-local-dirty") && b.save.classList.has("is-attention"));
  assert.ok(!row("A").classList.has("is-local-dirty"));
  await api.save("A");
  assert.deepStrictEqual(writes, [["/subjects/A/alias", { alias: "Desk", expected_alias: null }]]);
  await api.save("B");
  assert.deepStrictEqual(writes.slice(1), [
    ["/subjects/B/alias", { alias: "Study", expected_alias: null }],
    ["/subjects/B/mode", { mode: "vpn", actor_scope: "admin", requested_by: "ui", run_now: false }],
  ]);
  const confirmed = api.pending();
  assert.ok(confirmed && confirmed !== pending);
  release({ items: [{ ...lan, alias: "Study", committed_desired_mode: "VPN" }] });
  await confirmed;
  await api.save("B");
  assert.strictEqual(writes.length, 3);

  function repaint(next, previous = [lan], prepare = () => {}) {
    api.render({ items: [] });
    api.render({ items: previous });
    row("B").alias.value = "Draft";
    api.choose("B", "vpn");
    prepare(row("B"));
    api.render({ items: next });
    return row("B");
  }
  for (const next of [
    [lan, lan], [{ ...lan, alias: undefined }], [{ ...lan, mac_address: a.mac_address }], [{ ...lan, supports_expected_alias: false }],
    [{ ...lan, is_active: false }], [{ ...lan, inventory_role: "vless_client", implementation_kind: "xray" }],
  ]) {
    const current = repaint(next);
    assert.strictEqual(current.alias.value, "");
    assert.strictEqual(current.select.value, "disabled");
    assert.ok(!current.classList.has("is-local-dirty"));
  }
  assert.strictEqual(repaint([]), undefined);
  assert.ok(!repaint([lan], [lan, lan]).classList.has("is-local-dirty"));
  assert.ok(!repaint([lan], [lan], item => { item.getAttribute = () => "true"; }).classList.has("is-local-dirty"));
  for (const change of [
    item => { item.visibility = null; },
    item => { item.visibility.disabled = false; },
    item => { item.visibility.busy = null; },
    item => { item.visibility.dataset.settingsAdminVisibility = "A"; },
    item => { item.save = null; },
    item => { item.save.disabled = true; },
    item => { item.save.busy = "true"; },
    item => { item.save.dataset.settingsSaveItem = "A"; },
  ]) {
    const current = repaint([lan], [lan], item => {
      setPending(item, [item.visibility], true);
      change(item);
    });
    assert.ok(!current.classList.has("is-local-dirty"));
  }
  for (const saveFirst of [true, false]) {
    const current = repaint([lan], [lan], item => {
      const save = [item.save, item.alias, item.select], visibility = [item.visibility];
      for (const controls of saveFirst ? [save, visibility] : [visibility, save]) setPending(item, controls, true);
    });
    assert.ok(!current.classList.has("is-local-dirty"));
  }
  const named = { ...lan, alias: "  Study  " };
  const cleared = repaint([named], [named], item => { item.alias.value = ""; });
  assert.strictEqual(cleared.alias.value, "");
  const disabled = repaint([lan], [lan], item => { item.select.disabled = item.alias.disabled = true; });
  assert.ok(!disabled.classList.has("is-local-dirty"));
  const blocked = repaint([lan], [lan], item => { item.select.selectedOptions[0].disabled = true; });
  assert.strictEqual(blocked.select.value, "disabled");
  assert.strictEqual(blocked.alias.value, "Draft");
  for (const alias of ["", " ", "Elsewhere"]) {
    const changed = repaint([{ ...lan, alias }]);
    assert.strictEqual(changed.alias.value, alias);
    assert.strictEqual(changed.select.value, "vpn");
  }
  for (const patch of [{ committed_desired_mode: "DIRECT" }, { supported_admin_modes: ["disabled", "direct"] }]) {
    const changed = repaint([{ ...lan, ...patch }]);
    assert.strictEqual(changed.alias.value, "Draft");
    assert.strictEqual(changed.select.value, changed.select.dataset.settingsModeOriginal);
    assert.strictEqual(changed.select.dataset.settingsModeDirty, undefined);
  }
  assert.deepStrictEqual(errors, []);
  assert.strictEqual(writes.length, 3);

  // A saves a pair. While its workspace response is in flight, B hides itself
  // with only one metric selected. The obsolete display must never be rendered.
  const items = [{ ...a }, { ...lan }];
  api.render({ items: [] });
  api.render({ items });
  const selected = id => row(id).metrics.filter(m => m.pressed === "true").map(m => m.dataset.metric);
  const oldB = row("B");
  const reads = workspaceReads, inventories = inventoryReads;
  const stale = delayWorkspace(), retry = delayWorkspace();
  api.pick(row("A").metrics[2]);
  api.pick(row("A").metrics[0]);
  const saving = api.save("A");
  await stale.started;
  api.pick(oldB.metrics[2]);
  await api.toggle(oldB.visibility);
  assert.strictEqual(oldB.visibility.pressed, "false");
  assert.strictEqual(workspaceReads, reads + 1);
  stale.release();
  await retry.started;
  assert.strictEqual(inventoryReads, inventories);
  retry.release();
  await saving;
  const refreshed = api.pending();
  assert.ok(refreshed);
  release({ items });
  await refreshed;
  assert.notStrictEqual(row("B"), oldB);
  assert.strictEqual(row("B").visibility.pressed, "false");
  assert.deepStrictEqual(selected("B"), ["vpn_tx_bytes"]);
  assert.ok(row("B").classList.has("is-local-dirty"));
  assert.deepStrictEqual(selected("A"), ["direct_rx_bytes", "vpn_tx_bytes"]);
  assert.deepStrictEqual(writes.slice(3), [
    ["/ui/settings/display", { subject_traffic_preferences: [{ subject_id: "A",
      expected: ["vpn_rx_bytes", "vpn_tx_bytes"], selected: selected("A") }] }],
    ["/ui/settings/display", { hidden_subject_ids: [{ subject_id: "B", hidden: true }] }],
  ]);

  // Both attempts conflict. A's invalidation left no workspace, but a locale
  // repaint must still use the confirmed subject and system visibility.
  const older = delayWorkspace(), newer = delayWorkspace();
  api.pick(row("A").metrics[0]);
  api.pick(row("A").metrics[2]);
  const again = api.save("A");
  await older.started;
  await api.toggle(row("A").visibility);
  older.release();
  await newer.started;
  await api.toggle(docker);
  newer.release();
  await again;
  assert.strictEqual(workspaceReads, reads + 4);
  assert.strictEqual(inventoryReads, inventories + 1);
  const beforeLocale = row("B");
  document.dispatchEvent(new Event("fwrouter:locale"));
  assert.notStrictEqual(row("B"), beforeLocale);
  assert.strictEqual(row("A").visibility.pressed, "false");
  assert.strictEqual(row("B").visibility.pressed, "false");
  assert.strictEqual(api.system(), false);
  assert.deepStrictEqual(selected("B"), ["vpn_tx_bytes"]);

  // An unconfirmed echo must neither change visibility nor cause a retry.
  const current = delayWorkspace();
  const reading = api.load();
  await current.started;
  rejectVisibility = true;
  await api.toggle(row("B").visibility);
  assert.strictEqual(row("B").visibility.pressed, "false");
  current.release();
  await reading;
  assert.strictEqual(workspaceReads, reads + 5);
  const last = api.pending();
  assert.ok(last);
  release({ items });
  await last;
  assert.strictEqual(row("B").visibility.pressed, "false");
  assert.deepStrictEqual(selected("B"), ["vpn_tx_bytes"]);
  assert.strictEqual(writes.length, 9);
  assert.deepStrictEqual(writes.at(-1), ["/ui/settings/display", { hidden_subject_ids: [{ subject_id: "B", hidden: false }] }]);

  // Reverse the order: A's inventory finishes while B's visibility PUT is pending.
  rejectVisibility = false;
  for (const refused of [true, false]) {
    const start = writes.length, before = inventoryReads;
    const expected = selected("A");
    const direct = expected.includes("direct_rx_bytes");
    api.pick(row("A").metrics[direct ? 0 : 2]);
    api.pick(row("A").metrics[direct ? 2 : 0]);
    const goal = selected("A");
    await api.save("A");
    const inventory = api.pending();
    assert.ok(inventory && inventoryReads === before + 1);
    const b = row("B");
    b.alias.value = "  Study  ";
    api.choose("B", "vpn");
    const started = Promise.withResolvers(), reply = Promise.withResolvers();
    delayVisibility = () => { started.resolve(); return reply.promise; };
    const toggle = api.toggle(b.visibility);
    await started.promise;
    assert.strictEqual(b.getAttribute("aria-busy"), "true");
    assert.ok(b.visibility.disabled && !b.save.disabled && !b.alias.disabled && !b.select.disabled);
    release({ items });
    await inventory;
    assert.notStrictEqual(row("B"), b);
    assert.strictEqual(row("B").visibility.pressed, "false");
    assert.strictEqual(row("B").getAttribute("aria-busy"), null);
    assert.ok(!row("B").visibility.disabled && !row("B").save.disabled);
    assert.strictEqual(row("B").alias.value, "  Study  ");
    assert.strictEqual(row("B").select.value, "vpn");
    if (refused) reply.reject(new Error("visibility refused"));
    else reply.resolve();
    await toggle;
    delayVisibility = null;
    assert.strictEqual(row("B").visibility.pressed, String(!refused));
    assert.strictEqual(row("B").alias.value, "  Study  ");
    assert.strictEqual(row("B").select.value, "vpn");
    assert.strictEqual(row("B").select.dataset.settingsModeDirty, "1");
    assert.deepStrictEqual(selected("B"), ["vpn_tx_bytes"]);
    assert.deepStrictEqual(selected("A"), goal);
    assert.deepStrictEqual(writes.slice(start), [
      ["/ui/settings/display", { subject_traffic_preferences: [{ subject_id: "A", expected, selected: goal }] }],
      ["/ui/settings/display", { hidden_subject_ids: [{ subject_id: "B", hidden: false }] }],
    ]);
  }

  // A workspace read started before A's metric update. Even if its own refresh
  // fails, the new pair and B's drafts must survive locale changes and the late read.
  {
    const start = writes.length, before = workspaceReads;
    const stale = delayWorkspace(), reload = delayWorkspace();
    const loading = api.load();
    await stale.started;
    const expected = selected("A");
    const direct = expected.includes("direct_rx_bytes");
    api.pick(row("A").metrics[direct ? 0 : 2]);
    api.pick(row("A").metrics[direct ? 2 : 0]);
    const goal = selected("A");
    const started = Promise.withResolvers(), reply = Promise.withResolvers();
    delayMetricPut = () => { started.resolve(); return reply.promise; };
    const saving = api.save("A");
    try {
      await Promise.race([started.promise, reload.started, saving]);
      assert.strictEqual(writes.length, start + 1);
      assert.strictEqual(workspaceReads, before + 1, "The metric PUT must still be awaiting its reply");
      const beforeReply = row("A");
      document.dispatchEvent(new Event("fwrouter:locale"));
      assert.notStrictEqual(row("A"), beforeReply);
      assert.deepStrictEqual(selected("A"), goal);
    } finally {
      delayMetricPut = null;
      reply.resolve();
    }
    await reload.started;
    const checkRows = () => {
      assert.deepStrictEqual(rows.map(item => item.dataset.settingsClientRow), ["A", "B"]);
      assert.deepStrictEqual(selected("A"), goal);
      assert.strictEqual(row("A").visibility.pressed, "false");
      assert.strictEqual(api.system(), false);
      assert.deepStrictEqual(selected("B"), ["vpn_tx_bytes"]);
      assert.strictEqual(row("B").alias.value, "  Study  ");
      assert.strictEqual(row("B").select.value, "vpn");
      assert.strictEqual(row("B").select.dataset.settingsModeDirty, "1");
    };
    document.dispatchEvent(new Event("fwrouter:locale"));
    checkRows();
    reload.reject();
    await saving;
    assert.strictEqual(errors.pop(), "status.error_prefix");
    document.dispatchEvent(new Event("fwrouter:locale"));
    checkRows();
    stale.release();
    await loading;
    assert.strictEqual(workspaceReads, before + 3, "The stale read must retry against the confirmed pair");
    const inventory = api.pending();
    assert.ok(inventory);
    release({ items });
    await inventory;
    checkRows();
    assert.deepStrictEqual(writes.slice(start), [
      ["/ui/settings/display", { subject_traffic_preferences: [{ subject_id: "A", expected, selected: goal }] }],
    ]);
  }

  // The last real inventory response cached All; row B still has three unsent edits.
  const external = { subject_id: "C", inventory_role: "vless_client", implementation_kind: "xray",
    alias: "External", committed_desired_mode: "VPN", effective_mode: "VPN", is_active: true };
  const beforeWrites = writes.length, beforeErrors = errors.length;
  for (const fail of [true, false]) {
    const before = inventoryReads;
    const loading = api.tab("external_client");
    assert.strictEqual(inventoryReads, before + 1);
    const returning = api.tab("all");
    assert.strictEqual(inventoryReads, before + 1, "All should return from cache");
    await returning;
    const restored = rows;
    if (fail) rejectInventory(new Error("late external read"));
    else release({ items: [external] });
    await loading;
    assert.strictEqual(rows, restored, "inactive tab must not repaint All");
    assert.deepStrictEqual(rows.map(item => item.dataset.settingsClientRow), ["A", "B"]);
    assert.strictEqual(row("B").alias.value, "  Study  ");
    assert.strictEqual(row("B").select.value, "vpn");
    assert.strictEqual(row("B").select.dataset.settingsModeDirty, "1");
    assert.ok(row("B").classList.has("is-local-dirty"));
    assert.deepStrictEqual(selected("B"), ["vpn_tx_bytes"]);
    assert.strictEqual(inventoryReads, before + 1);
    assert.strictEqual(errors.length, beforeErrors);
    assert.strictEqual(writes.length, beforeWrites);
  }
  const after = inventoryReads;
  const cached = api.tab("external_client");
  assert.strictEqual(inventoryReads, after, "late success filled only its own cache");
  await cached;
  assert.strictEqual(row("C").alias.value, "External");
  const active = api.tab("external_client", { force: true });
  assert.strictEqual(inventoryReads, after + 1);
  release({ items: [{ ...external, alias: "Updated" }] });
  await active;
  assert.strictEqual(row("C").alias.value, "Updated");
  // A stale finally must not release a newer same-tab request.
  const firstRead = api.tab("external_client", { force: true });
  const firstDone = release;
  const secondRead = api.tab("external_client", { force: true });
  const secondDone = release;
  const owner = api.pending("external_client");
  assert.ok(owner);
  firstDone({ items: [{ ...external, alias: "Older" }] });
  await firstRead;
  assert.strictEqual(api.pending("external_client"), owner);
  document.dispatchEvent(new Event("fwrouter:locale"));
  assert.strictEqual(row("C").alias.value, "Updated");
  secondDone({ items: [{ ...external, alias: "Newer" }] });
  await secondRead;
  assert.strictEqual(row("C").alias.value, "Newer");
  await api.tab("connections");
  wrap.meta.textContent = "";
  wrap.markup = "";
  document.dispatchEvent(new Event("fwrouter:locale"));
  assert.strictEqual(wrap.meta.textContent, "settings.connections.meta");
  assert.match(wrap.markup, /settings\.connections\.empty/);
  assert.strictEqual(inventoryReads, after + 3);
  assert.strictEqual(errors.length, beforeErrors);
  assert.strictEqual(writes.length, beforeWrites);
  const oldLan = api.tab("local_client");
  const releaseOld = release;
  const other = api.tab("infrastructure");
  const releaseOther = release;
  const newLan = api.tab("local_client");
  assert.strictEqual(inventoryReads, after + 6);
  releaseOld({ items: [a] });
  releaseOther({ items: [] });
  await Promise.all([oldLan, other]);
  assert.ok(api.pending("local_client"));
  release({ items: [lan] });
  await newLan;
  assert.deepStrictEqual(rows.map(item => item.dataset.settingsClientRow), ["B"]);
  for (const bad of [{ items: [a], complete: false }, { items: [a, a] }, {}]) {
    const refresh = api.tab("local_client", { force: true });
    release(bad);
    await refresh;
    assert.strictEqual(rows.length, 0);
  }
  assert.strictEqual(errors.length, beforeErrors + 3);
}

async function trafficPreferenceCases() {
  const keys = ["direct_rx_bytes", "direct_tx_bytes", "vpn_rx_bytes", "vpn_tx_bytes"];
  const rows = {};
  for (const id of ["A", "B"]) {
    rows[id] = keys.map((metric, i) => {
      let selected = i >= 2;
      return { dataset: { settingsTrafficChoice: id, metric }, setAttribute() {},
        classList: { contains: () => selected, toggle: (_, value) => { selected = value; } } };
    });
  }
  const mode = { value: "vpn", dataset: { settingsModeOriginal: "direct" }, dispatchEvent() {} };
  const alias = { value: "" }, label = {}, renames = [];
  const option = { dataset: { mode: "direct" }, classList: { toggle() {} },
    setAttribute(key, value) { this[key] = value; } };
  const jobs = [];
  let duringJob, rejectAlias, ack, storedAlias;
  const mac = "02:00:00:00:00:01";
  function toggle(dataset, pressed, dialog = false) {
    return { dataset, pressed, isConnected: true, closest: () => dialog,
      getAttribute() { return this.pressed; },
      setAttribute(key, value) { if (key === "aria-pressed") this.pressed = value; },
      classList: { toggle(key, value) { this[key] = value; } } };
  }
  const subject = toggle({ settingsAdminVisibility: "A" }, "true");
  const docker = toggle({ settingsSystemToggle: "docker" }, "false");
  const detail = toggle(docker.dataset, "false", true);
  let subjectButton = subject;
  let systemButtons = [docker, detail];
  const events = [], actions = [];
  let reads = 0;
  const stateClasses = new Set(["is-unsaved"]);
  const clientsState = {
    id: "settingsClientsState",
    classList: { add: name => stateClasses.add(name), remove: name => stateClasses.delete(name) },
  };
  const document = {
    querySelector: selector => ({
      '[data-settings-mode-for="B"]': mode, '[data-settings-alias-for="B"]': alias,
      '[data-settings-mode-label="B"]': label, '[data-settings-mode-root="B"]': { querySelectorAll: () => [option] },
      '[data-settings-system-row="docker"]': { classList: docker.classList },
    })[selector] || null,
    dispatchEvent(event) { if (event.type === "fwrouter:display-settings-updated") events.push(event.detail.display_settings); },
    reloads: 0,
    querySelectorAll: selector => selector.includes("traffic-choice") ? rows[selector.split('"')[1]]
      : selector === '[data-settings-admin-visibility="A"]' ? [subjectButton]
      : systemButtons.filter(button => button.dataset.settingsSystemToggle === selector.split('"')[1]),
  };
  const writes = [], errors = [];
  let server = { hidden_subject_ids: ["other"], system_visibility: { docker: false },
    show_inactive: true, subject_traffic_preferences: {} };
  let duringPut, supportsPairUpdate = true;
  const fetchApiV2 = async (url, opts) => {
    if (opts.method === "PATCH") {
      const payload = JSON.parse(opts.body);
      renames.push(payload);
      if (rejectAlias) throw Object.assign(new Error("rename rejected"), { status: 422 });
      if ("expected_alias" in payload) {
        if (payload.expected_alias !== storedAlias) throw Object.assign(new Error("conflict"), { code: "SUBJECT_ALIAS_CONFLICT" });
        storedAlias = payload.alias;
      }
      return { subject: { subject_id: "B", alias: payload.alias, subject_role: "lan_client",
        implementation_kind: "lan", detail: { mac_address: mac }, ...ack } };
    }
    if (opts.method === "POST") {
      assert.strictEqual(url, "/subjects/B/mode");
      jobs.push(JSON.parse(opts.body).mode);
      return { job: { job_id: "mode-1", status: "queued" } };
    }
    assert.strictEqual(url, "/ui/settings/display");
    if (!opts.method) {
      reads++;
      assert.strictEqual(opts.cache, "no-store");
      return { display_settings: server, supports_traffic_pair_update: supportsPairUpdate };
    }
    assert.strictEqual(opts.method, "PUT");
    const payload = JSON.parse(opts.body);
    writes.push(payload);
    const reply = duringPut?.();
    if (reply) return reply;
    if (payload.subject_traffic_preferences) {
      const [{ subject_id, expected, selected }] = payload.subject_traffic_preferences;
      const pairs = server.subject_traffic_preferences;
      const latest = pairs[subject_id] ?? keys.slice(2);
      if (![expected, selected].some(pair => pair.every(key => latest.includes(key)))) {
        throw Object.assign(new Error("conflict"), { status: 409, code: "UI_TRAFFIC_PAIR_CONFLICT" });
      }
      server = { ...server, subject_traffic_preferences: { ...pairs, [subject_id]: selected } };
    } else if (payload.hidden_subject_ids) {
      const [{ subject_id, hidden }] = payload.hidden_subject_ids;
      const ids = new Set(server.hidden_subject_ids);
      if (hidden) ids.add(subject_id);
      else ids.delete(subject_id);
      server = { ...server, hidden_subject_ids: [...ids] };
    } else {
      const [{ system_id, visible }] = payload.system_visibility;
      server = { ...server, system_visibility: { ...server.system_visibility, [system_id]: visible } };
    }
    return { display_settings: server };
  };
  const window = { FwrouterUIAction: { async runAction(opts) {
    const visibility = opts.id.startsWith("settings.display.");
    if (visibility) {
      actions.push(opts);
      opts.disable.forEach(button => { button.disabled = true; });
    }
    try {
      const response = await opts.action();
      const id = opts.job?.(response);
      if (id) duringJob?.();
      await opts.refresh(response, id ? { job_id: id, status: "success" } : undefined);
    }
    catch (error) { errors.push(error.message); throw error; }
    finally { if (visibility) opts.disable.forEach(button => { button.disabled = false; }); }
  } } };
  new Function("window", fs.readFileSync(path.join(root, "static/js/fwrouter-labels.js"), "utf8"))(window);
  const api = new Function("document", "window", "fetchApiV2", "rows", "TRAFFIC_METRIC_KEYS", "clientsState", [
    bodyBetween("let settingsInventoryItems =", "let settingsInventoryRequestSeq ="),
    'settingsInventoryItems = Object.keys(rows).map(subject_id => ({ subject_id, inventory_role: "docker_runtime", alias: null }));',
    'const { settingsModeOptions, subjectAliasPayload, subjectAliasConfirmed, subjectModeRejected } = window.FwrouterLabels;',
    'const modeLabel = value => value, Event = class {};',
    bodyBetween("function setSettingsModeValue(", "function toggleSettingsModeDropdown("),
    'let settingsWorkspace = {}, settingsClientsTab = "all";',
    'const CSS = { escape: id => id }, CustomEvent = class { constructor(type, opts) { this.type = type; this.detail = opts.detail; } }, t = key => key, noop = () => {};',
    'const el = id => id === clientsState.id ? clientsState : null, setText = noop, settingsClientActionAdapter = noop, invalidateSettingsCaches = () => { settingsWorkspace = null; };',
    'const renderSettingsClients = noop, loadSettingsWorkspace = () => { document.reloads++; }, normalizeTrafficPreferences = value => value;',
    'const systemVisibilityFromSettings = settings => ({ ...settings.system_visibility }), syncSettingsClientTabs = noop;',
    'const getSettingsClientRow = id => ({ querySelectorAll: () => rows[id], querySelector: noop, classList: { add: noop } });',
    bodyBetween("function slugifySystemId(", "function systemVisibilityFromSettings("),
    bodyBetween("function queueDisplayWrite(", "function renderSubscriptionMeta("),
    bodyBetween("function applyDisplaySettings(", "function mountClientListSetting("),
    saveSettingsItemBody,
    bodyBetween("function toggleSettingsTrafficChoice(", "function addSettingsExternalSystem("),
    'return { settingsInventoryItems, trafficDrafts, toggleSettingsTrafficChoice, saveSettingsItem, toggleSettingsVisibility, toggleSettingsPower, setSettingsModeValue,',
    '  acceptDisplay(display) { settingsWorkspace = { display_settings: display }; applyDisplaySettings(); },',
    '  get displaySnapshot() { return settingsWorkspace?.display_settings; } };',
  ].join("\n"))(document, window, fetchApiV2, rows, keys, clientsState);

  const pick = (id, index) => api.toggleSettingsTrafficChoice(rows[id][index]);
  pick("B", 2);
  pick("A", 2);
  pick("A", 0);
  await api.saveSettingsItem("B");
  assert.strictEqual(writes.length, 0, "One choice cannot be saved");
  for (const capability of [undefined, false, "true"]) {
    supportsPairUpdate = capability;
    await api.saveSettingsItem("A");
    assert.strictEqual(stateClasses.has("is-unsaved"), false);
    assert.deepStrictEqual(errors.splice(0), ["settings.unsaved"]);
    assert.ok(api.trafficDrafts.has("A"));
    assert.strictEqual(writes.length, 0);
  }
  supportsPairUpdate = true;
  duringPut = () => { server = { ...server, subject_traffic_preferences: { B: keys.slice(0, 2) } }; };
  await api.saveSettingsItem("A");
  duringPut = null;
  assert.deepStrictEqual(writes[0], { subject_traffic_preferences: [
    { subject_id: "A", expected: keys.slice(2), selected: [keys[0], keys[3]] },
  ] });
  assert.deepStrictEqual(server.subject_traffic_preferences, { A: [keys[0], keys[3]], B: keys.slice(0, 2) });
  assert.deepStrictEqual(api.trafficDrafts.get("B").selected, [keys[3]]);
  assert.ok(!api.trafficDrafts.has("A"));
  const beforeVisibility = reads;
  await api.toggleSettingsVisibility(subject);
  await api.toggleSettingsVisibility(detail);
  assert.deepStrictEqual(writes.slice(1), [
    { hidden_subject_ids: [{ subject_id: "A", hidden: true }] },
    { system_visibility: [{ system_id: "docker", visible: true }] },
  ]);
  assert.strictEqual(reads, beforeVisibility);
  assert.deepStrictEqual(actions.map(action => [action.id, action.button, action.disable, action.successMessage]), [
    ["settings.display.subject_visibility", subject, [subject], null],
    ["settings.display.system_visibility", detail, [docker, detail], "status.ok"],
  ]);
  for (const action of actions) {
    assert.ok(action.scope);
    assert.strictEqual(action.resultTarget, clientsState);
    assert.strictEqual(action.messageTarget, clientsState);
    assert.strictEqual(action.pendingMessage, "status.saving");
    assert.strictEqual(action.failedMessage, "status.error_prefix");
  }
  assert.strictEqual(subject.pressed, "false");
  assert.strictEqual(subject.textContent, "inventory.hidden");
  assert.strictEqual(docker.pressed, "true");
  assert.strictEqual(detail.pressed, "true");
  assert.strictEqual(docker.textContent, "settings.connections.show");
  assert.strictEqual(detail.textContent, "settings.connections.disable_display");
  assert.deepStrictEqual(events.at(-2).hidden_subject_ids, ["other", "A"]);
  assert.strictEqual(events.at(-1), server);
  assert.deepStrictEqual(api.trafficDrafts.get("B").selected, [keys[3]]);
  assert.deepStrictEqual(errors, []);

  pick("B", 1);
  // B changed elsewhere while A was saved. Neither a refresh nor a retry grants overwrite.
  await api.saveSettingsItem("B");
  await api.saveSettingsItem("B");
  assert.strictEqual(writes.length, 3);
  assert.deepStrictEqual(errors.splice(0), ["settings.client_list.conflict", "settings.client_list.conflict"]);
  assert.deepStrictEqual(api.trafficDrafts.get("B"), { base: keys.slice(2), selected: [keys[1], keys[3]] });

  server.subject_traffic_preferences.B = keys.slice(2);
  mode.dataset.settingsModeDirty = "1";
  const before = document.reloads;
  duringPut = () => { server.subject_traffic_preferences.B = keys.slice(0, 2); };
  await api.saveSettingsItem("B");
  assert.deepStrictEqual(errors.splice(0), ["settings.client_list.conflict"]);
  assert.strictEqual(writes.length, 4);
  assert.deepStrictEqual(api.trafficDrafts.get("B"), { base: keys.slice(2), selected: [keys[1], keys[3]] });
  assert.strictEqual(document.reloads, before + 1);
  assert.strictEqual(mode.dataset.settingsModeDirty, undefined);
  server.subject_traffic_preferences.B = keys.slice(2);
  duringPut = () => { throw Object.assign(new Error("old server"), { status: 422 }); };
  await api.saveSettingsItem("B");
  assert.strictEqual(writes.length, 5, "No map fallback after a server downgrade");
  assert.deepStrictEqual(errors.splice(0), ["old server"]);
  duringPut = () => ({ display_settings: server }); // The response still contains the old B.
  await api.saveSettingsItem("B");
  assert.deepStrictEqual(errors, ["settings.unsaved"]);
  assert.deepStrictEqual(api.trafficDrafts.get("B").selected, [keys[1], keys[3]]);
  server.subject_traffic_preferences.A = keys.slice(2);
  duringPut = () => { pick("B", 1); };
  await api.saveSettingsItem("B");
  assert.deepStrictEqual(jobs, ["vpn"], "A successful mode job is not replayed after a traffic conflict");
  assert.deepStrictEqual(writes.at(-1), { subject_traffic_preferences: [
    { subject_id: "B", expected: keys.slice(2), selected: [keys[1], keys[3]] },
  ] });
  assert.deepStrictEqual(server.subject_traffic_preferences, { A: keys.slice(2), B: [keys[1], keys[3]] });
  assert.deepStrictEqual(api.trafficDrafts.get("B"), { base: [keys[1], keys[3]], selected: [keys[3]] });
  assert.deepStrictEqual(errors, ["settings.unsaved"]);

  duringPut = null;
  const count = writes.length;
  pick("B", 1); // Back to the acknowledged pair, even though the server changed.
  server.subject_traffic_preferences.B = keys.slice(0, 2);
  await api.saveSettingsItem("B");
  assert.ok(!api.trafficDrafts.has("B"));
  pick("A", 0);
  pick("A", 2); // Server A already has this pair.
  await api.saveSettingsItem("A");
  assert.ok(!api.trafficDrafts.has("A"));
  assert.strictEqual(writes.length, count);
  assert.deepStrictEqual(errors, ["settings.unsaved"]);

  mode.dataset.settingsModeOriginal = "direct"; // Next edit starts after a subsequent readback.
  api.setSettingsModeValue("B", "vpn");
  duringJob = () => api.setSettingsModeValue("B", "direct");
  const reloads = document.reloads;
  await api.saveSettingsItem("B");
  assert.deepStrictEqual(jobs, ["vpn", "vpn"]);
  assert.strictEqual(mode.dataset.settingsModeOriginal, "vpn");
  assert.strictEqual(mode.dataset.settingsModeDirty, "1");
  assert.strictEqual(document.reloads, reloads, "Newer mode input must survive the preceding job");
  assert.deepStrictEqual(errors, ["settings.unsaved"]);
  assert.deepStrictEqual(renames, [], "Mode and traffic changes do not rename a subject");
  await api.saveSettingsItem("B", "global");
  assert.strictEqual(jobs.length, 2, "Forced mode must respect Docker capabilities");
  duringJob = null;
  await api.saveSettingsItem("B");
  assert.deepStrictEqual(jobs, ["vpn", "vpn", "direct"]);
  assert.strictEqual(mode.dataset.settingsModeOriginal, "direct");
  assert.strictEqual(mode.dataset.settingsModeDirty, undefined);

  errors.length = 0;
  pick("B", 3);
  pick("B", 0);
  api.setSettingsModeValue("B", "vpn");
  alias.value = "Desk";
  rejectAlias = true;
  await api.saveSettingsItem("B");
  assert.strictEqual(mode.value, "vpn", "A PATCH rejection is not a mode rejection");
  rejectAlias = false;
  duringJob = () => { throw Object.assign(new Error("denied"), { job: { status: "failed" } }); };
  await api.saveSettingsItem("B");
  assert.strictEqual(mode.value, "direct");
  assert.strictEqual(mode.dataset.settingsModeDirty, undefined);
  assert.strictEqual(label.textContent, "direct");
  assert.strictEqual(option["aria-selected"], "true");
  assert.strictEqual(alias.value, "Desk");
  assert.deepStrictEqual(api.trafficDrafts.get("B").selected, [keys[0], keys[1]]);

  const power = { dataset: { settingsPowerToggle: "B", enabled: "1", restoreMode: "direct" } };
  await api.toggleSettingsPower(power);
  assert.strictEqual(power.dataset.enabled, "1");
  assert.strictEqual(jobs.at(-1), "disabled");
  assert.deepStrictEqual(renames.splice(0), [{ alias: "Desk" }, { alias: "Desk" }], "Do not replay the acknowledged rename");
  assert.deepStrictEqual(errors, ["rename rejected", "denied", "denied"]);

  const lan = { subject_id: "B", mac_address: mac, is_active: true, supports_expected_alias: true,
    inventory_role: "lan_client", implementation_kind: "lan", alias: null, display_name: "Laptop" };
  api.settingsInventoryItems.push(lan);
  api.setSettingsModeValue("B", "vpn");
  alias.value = " Office ";
  const beforeJobs = jobs.length;
  await api.saveSettingsItem("B"); // A legacy row and a guarded row share the same ID.
  api.settingsInventoryItems.splice(1, 1);
  lan.alias = undefined;
  await api.saveSettingsItem("B");
  assert.strictEqual(errors.at(-1), "api_error.SUBJECT_ALIAS_UNSUPPORTED");
  assert.deepStrictEqual(renames, []);

  lan.alias = null;
  storedAlias = "  Desk  "; // A different tab renamed the client after this row rendered.
  await api.saveSettingsItem("B");
  assert.strictEqual(errors.at(-1), "conflict");
  assert.strictEqual(alias.value, " Office ");
  assert.strictEqual(lan.alias, null);
  lan.alias = storedAlias; // Explicit fresh inventory, then a new attempt.
  ack = { detail: { mac_address: "changed" } };
  await api.saveSettingsItem("B");
  assert.strictEqual(errors.at(-1), "state.apply_unconfirmed");
  assert.strictEqual(lan.alias, "  Desk  ");
  assert.strictEqual(jobs.length, beforeJobs);
  assert.strictEqual(mode.value, "vpn");
  assert.deepStrictEqual(api.trafficDrafts.get("B").selected, [keys[0], keys[1]]);

  lan.alias = storedAlias;
  alias.value = "";
  ack = { alias: "" };
  await api.saveSettingsItem("B");
  assert.strictEqual(errors.at(-1), "state.apply_unconfirmed");
  assert.strictEqual(jobs.length, beforeJobs);
  assert.strictEqual(lan.alias, "Office");
  ack = null;
  lan.alias = storedAlias;
  alias.value = " New ";
  await api.saveSettingsItem("B");
  assert.strictEqual(errors.at(-1), "denied");
  assert.strictEqual(lan.alias, "New");
  assert.strictEqual(mode.value, "direct");
  duringJob = null;
  api.setSettingsModeValue("B", "vpn");
  await api.saveSettingsItem("B");
  assert.strictEqual(jobs.length, beforeJobs + 2);
  assert.deepStrictEqual(renames, [
    { alias: "Office", expected_alias: null }, { alias: "Office", expected_alias: "  Desk  " },
    { alias: null, expected_alias: "Office" }, { alias: "New", expected_alias: null },
  ], "No downgrade or replay after a mode failure");

  errors.length = 0;
  const eventCount = events.length;
  const start = writes.length;
  const readCount = reads;
  duringPut = () => { throw Object.assign(new Error("old server"), { status: 422 }); };
  await api.toggleSettingsVisibility(detail);
  duringPut = () => ({ display_settings: server });
  await api.toggleSettingsVisibility(docker);
  await api.toggleSettingsVisibility(subject);
  assert.deepStrictEqual(errors, ["old server", "settings.unsaved", "settings.unsaved"]);
  assert.strictEqual(events.length, eventCount);
  assert.strictEqual(writes.length, start + 3, "No fallback to a whole list or map");
  assert.strictEqual(subject.pressed, "false");
  assert.strictEqual(docker.pressed, "true");
  assert.strictEqual(detail.pressed, "true");

  let release;
  duringPut = () => new Promise(resolve => { release = resolve; });
  const first = api.toggleSettingsVisibility(docker);
  await Promise.resolve();
  assert.strictEqual(typeof release, "function");
  assert.ok(docker.disabled && detail.disabled);
  assert.strictEqual(docker.pressed, "true");
  detail.isConnected = false;
  const other = toggle({ settingsSystemToggle: "host" }, "true");
  const opened = toggle(docker.dataset, "true", true);
  systemButtons = [docker, other, opened];
  const next = api.toggleSettingsVisibility(subject);
  subjectButton = toggle(subject.dataset, "false");
  await Promise.resolve();
  assert.strictEqual(writes.length, start + 4);
  duringPut = null;
  server = { ...server, system_visibility: { docker: false, host: true } };
  release({ display_settings: server });
  await Promise.all([first, next]);
  assert.strictEqual(writes.length, start + 5);
  assert.strictEqual(reads, readCount);
  assert.strictEqual(docker.pressed, "false");
  assert.strictEqual(detail.pressed, "true");
  assert.strictEqual(other.pressed, "true");
  assert.strictEqual(opened.pressed, "false");
  assert.strictEqual(opened.textContent, "settings.connections.enable_display");
  assert.strictEqual(subject.pressed, "false");
  assert.strictEqual(subjectButton.pressed, "true");
  assert.deepStrictEqual(server.hidden_subject_ids, ["other"]);
  assert.strictEqual(events.at(-1), server);

  // A committed response arrives after Settings has already rendered a newer workspace.
  pick("B", 0);
  const pendingB = api.trafficDrafts.get("B");
  assert.deepStrictEqual(pendingB.selected, [keys[1]]);
  pick("A", 2);
  pick("A", 0);
  const pairA = [keys[0], keys[3]];
  const delayedAck = Promise.withResolvers();
  const posted = Promise.withResolvers();
  duringPut = () => {
    posted.resolve();
    return delayedAck.promise;
  };
  const writesBefore = writes.length, eventsBefore = events.length, reloadsBefore = document.reloads;
  const delayedSave = api.saveSettingsItem("A");
  await posted.promise;
  const older = { ...server, subject_traffic_preferences: { ...server.subject_traffic_preferences, A: pairA } };
  server = { ...older, hidden_subject_ids: ["other", "A"],
    system_visibility: { ...older.system_visibility, docker: true },
    subject_traffic_preferences: { ...older.subject_traffic_preferences, A: [keys[1], keys[2]] } };
  api.acceptDisplay(server);
  delayedAck.resolve({ display_settings: older });
  await delayedSave; // The fixture's follow-up records a reload but supplies no replacement.
  assert.strictEqual(document.reloads, reloadsBefore + 1);
  assert.strictEqual(events.length, eventsBefore);
  assert.strictEqual(api.displaySnapshot, server);
  assert.strictEqual(api.trafficDrafts.get("B"), pendingB);
  assert.deepStrictEqual(pendingB.selected, [keys[1]]);
  assert.ok(!api.trafficDrafts.has("A"));
  assert.deepStrictEqual(writes.slice(writesBefore), [
    { subject_traffic_preferences: [{ subject_id: "A", expected: keys.slice(2), selected: pairA }] },
  ]);
}

// Run the actual Settings callbacks with controllable reads and UI action teardown.
function manualHarness(typed = false) {
  const nodes = {};
  const el = (id) => nodes[id] ||= { value: "", disabled: false };
  const requests = [];
  const replies = [];
  const views = [], cards = [], reconciles = [];
  let disclosure = null;
  nodes.rulesPolicyView = {
    querySelector: selector => selector === ".settings-policy-decisions" ? disclosure : null,
    set innerHTML(_) { disclosure = { open: false }; },
  };
  const listeners = {};
  const document = { documentElement: { dataset: { view: "settings" } },
    addEventListener(name, callback) { listeners[name] = callback; } };
  const window = {
    addEventListener: document.addEventListener,
    setTimeout: callback => callback(), // Allow a deferred reconcile to arrive after the initial render.
    confirm: () => true,
    FwrouterUIAction: {
      async runAction(options) {
        try {
          const result = await options.action();
          await options.refresh(result);
        } finally {
          options.disable.forEach((node) => { node.disabled = false; });
        }
      },
    },
  };
  const fetchApiV2 = async (path, opts) => {
    requests.push([path, opts]);
    const reply = await replies.shift();
    if (reply instanceof Error) throw reply;
    if (typeof reply === "function") return reply();
    return reply;
  };
  const code = bodyBetween("const rulesEditor =", "async function saveVpnSubscriptionUrl()") +
    bodyBetween("async function refreshSettingsOnReturn()", "function renderProxyList()");
  const actions = new Function("el", "document", "window", "fetchApiV2", "typed", "views", "cards", "reconciles", [
    'const t = key => key, setText = (id, value) => { el(id).value = value; };',
    'const settingsReadCache = {rules:{}}, READ_CACHE_TTL_MS = {rules: typed ? 30000 : 0};',
    'let settingsTab = "rules", lastRulesStatusPayload = null, lastRulesValidationMessage = "";',
    'let settingsAutoRefreshBusy = false, settingsAutoRefreshLastAt = 0, lastRulesPolicyPayload = null;',
    'const AUTO_REFRESH_MIN_INTERVAL_MS = 0, settingsHasPendingUi = () => false, isJournalTab = () => false;',
    'const noop = () => {}, clearDynamicStatus = noop, loadSettingsWorkspace = noop, rulesActionMessage = e => e.message;',
    'const toUnixSeconds = noop, formatLocaleNumber = String, rulesValidationMessage = () => "";',
    'const renderRulesContext = status => cards.push(status.state), renderRoutingPolicyHtml = payload => views.push(payload);',
    'const apiPathSupported = () => typed, fetchJson = () => Promise.resolve(reconciles.shift() || {items: []});',
    'const invalidateSettingsCaches = () => { settingsReadCache.rules = {}; };',
    bodyBetween("function cacheNow()", "function inventoryCacheKey("),
    bodyBetween("function restoreDisclosureOpen(", "function normalizeSettingsTab("),
    bodyBetween("function renderRulesStatus(", "async function fetchDiagnosticsReport("),
    code,
    'bindSettingsRefreshOnReturn();',
    'return {loadRules, saveRules, refreshRules, updateAllRules, reloadManualRules, manualEdited, renderRulesPayload,',
    '  details: ensureRulesPolicyDetailsLoaded, invalidate: invalidateSettingsCaches, tab: name => { settingsTab = name; }};',
  ].join("\n"))(el, document, window, fetchApiV2, typed, views, cards, reconciles);
  return { ...actions, el, window, document, replies, requests, listeners, views, cards, reconciles,
    get disclosure() { return disclosure; },
    type(text) { el("rulesText").value = text; actions.manualEdited(); },
    posts() { return requests.filter(([, opts]) => opts.method === "POST"); },
  };
}

function rulesReply(draft, active = "VPN active.example\n", normalized = draft || "", valid = true) {
  return { rules: {
    state: { status: "pending" },
    manual: { draft_present: draft !== null, draft_text: draft, active_text: active,
      draft_version: (draft === null ? "a" : draft ? "b" : "c").repeat(64),
      draft_validation: { valid, errors: valid ? [] : [{ code: "INVALID" }],
        normalized_text: normalized, rules: normalized ? [{}] : [] } },
  } };
}

async function manualSummaryCases() {
  function summary(draft, action) {
    const active = action + " active.example\n";
    const reply = rulesReply(draft, active);
    reply.rules.state.selective_default = "direct";
    if (draft) reply.rules.manual.draft_validation.rules = [{ action, value: "saved.example" }];
    reply.rules.metadata = [{ ruleset_type: "effective", status: "success",
      last_success_at: "2026-03-16T12:00:00Z", metadata_json: { effective_counts: { total: 1 } } }];
    reply.rules.manual.active_validation = { valid: true, normalized_text: active, errors: [],
      rules: [{ action, value: "active.example" }] };
    return reply;
  }
  const a = summary("VPN saved.example\n", "VPN");
  const b = summary("", "DIRECT");
  const typed = id => [{ rules: { reconcile: { state: "in_sync" } } },
    { subjects: { items: [{ entity: { id } }] } }, { routing: {} }];
  const assertSummaryB = h => {
    const policy = h.views.at(-1);
    assert.strictEqual(policy.rulesSummary, b.rules);
    assert.deepStrictEqual(policy.subjects.items, []);
    assert.strictEqual(policy.rulesSummary.manual.active_validation.rules[0].action, "DIRECT");
    assert.strictEqual(h.cards.at(-1).active_status, "settings.rules.active.unconfirmed");
  };

  for (const prior of ["closed", "loaded", "pending"]) {
    const h = manualHarness(true);
    h.replies.push(a);
    await h.loadRules();
    assert.strictEqual(h.views.at(-1).rulesSummary, a.rules);
    let release, late;
    if (prior === "loaded") {
      h.disclosure.open = true;
      late = new Promise(resolve => { release = resolve; });
      h.reconciles.push(late);
      h.replies.push(...typed("A"));
      await h.details();
      assert.strictEqual(h.views.at(-1).subjects.items[0].entity.id, "A");
      assert.strictEqual(h.cards.at(-1).active_status, "settings.rules.active.applied");
    } else if (prior === "pending") {
      h.disclosure.open = true;
      let notify;
      const started = new Promise(resolve => { notify = resolve; });
      const [rules, subjects, routing] = typed("A");
      h.replies.push(() => { notify(); return new Promise(resolve => { release = () => resolve(rules); }); },
        subjects, routing);
      late = h.details();
      await started;
    }

    h.replies.push(b);
    await h.reloadManualRules();
    assertSummaryB(h);
    assert.strictEqual(h.disclosure.open, prior !== "closed");
    assert.strictEqual(h.el("rulesText").value, "");
    assert.match(h.el("rulesDraftInfo").value, /empty/);
    h.type("DIRECT newer.example");
    h.disclosure.open = true;
    h.replies.push(...typed("B"));
    const before = h.cards.length;
    const details = h.details();
    if (prior === "closed") {
      await details;
    } else {
      h.tab("controls");
      await details;
      assert.strictEqual(h.cards.length, before, "A hidden Rules pane cannot replace the Controls card");
      h.tab("rules");
      await h.loadRules();
    }
    const rendered = h.views.length;
    if (release) {
      release({ items: [{ id: "late-A" }] });
      await late;
    }
    assert.strictEqual(h.views.length, rendered);
    assert.strictEqual((await h.loadRules()).rules, b.rules);
    assert.strictEqual(h.views.at(-1).rulesSummary, b.rules);
    assert.strictEqual(h.views.at(-1).subjects.items[0].entity.id, "B");
    assert.strictEqual(h.cards.at(-1).active_status, "settings.rules.active.applied");
    assert.strictEqual(h.disclosure.open, true);
    assert.strictEqual(h.el("rulesText").value, "DIRECT newer.example");
    assert.ok(h.el("rulesRefresh").disabled && !h.el("rulesSave").disabled);
    assert.strictEqual(h.requests.filter(([url]) => url === "/rules/summary").length, 2);
    assert.strictEqual(h.posts().length, 0);
  }

  for (const direct of [false, true]) {
    const h = manualHarness(true);
    h.replies.push(a, ...typed("A"));
    await h.loadRules({ force: true });
    h.invalidate();
    h.replies.push(b, ...typed("B"));
    if (!direct) {
      await h.loadRules();
      assertSummaryB(h);
    }
    await h.details();
    assert.strictEqual(h.views.at(-1).rulesSummary, b.rules);
    assert.strictEqual(h.views.at(-1).subjects.items[0].entity.id, "B");
    assert.strictEqual(h.requests.filter(([url]) => url === "/rules/summary").length, 2);
    assert.strictEqual(h.posts().length, 0);
  }
}

async function manualEditorCases() {
  await manualSummaryCases();
  const existing = rulesReply("VPN saved.example\n");
  const empty = rulesReply("");
  const absent = rulesReply(null, null);
  const old = rulesReply(null);
  delete old.rules.manual.draft_present;
  const unversioned = rulesReply("VPN saved.example\n");
  delete unversioned.rules.manual.draft_version;
  for (const reply of [old, unversioned, { rules: {} }, new Error("offline")]) {
    const h = manualHarness();
    h.replies.push(reply);
    await h.loadRules();
    h.type("DIRECT mine.example");
    await h.saveRules();
    await h.refreshRules();
    assert.ok(h.el("rulesRefresh").disabled && h.el("rulesSave").disabled);
    assert.strictEqual(h.requests.length, 1);
  }

  for (const reply of [empty, existing, rulesReply("# only a comment", null, ""),
      rulesReply("VPN saved.example", null, "VPN saved.example\n")]) {
    const h = manualHarness();
    const manual = reply.rules.manual;
    const applied = rulesReply(manual.draft_text, manual.draft_validation.normalized_text || null,
      manual.draft_validation.normalized_text);
    applied.rules.state = { status: "success", last_apply_job_id: "job1" };
    h.replies.push(reply, reply, { job: { job_id: "job1" } }, applied);
    await h.loadRules();
    assert.strictEqual(h.el("rulesText").value, manual.draft_text);
    assert.strictEqual(h.el("rulesRefresh").disabled, false);
    if (!manual.draft_validation.normalized_text) {
      assert.match(h.el("rulesDraftInfo").value, /empty|clear/);
      h.window.confirm = () => false;
      await h.refreshRules();
      assert.strictEqual(h.requests.length, 1);
      h.window.confirm = () => true;
    }
    await h.refreshRules();
    assert.deepStrictEqual(h.posts().map(([path, opts]) => [path, JSON.parse(opts.body)]),
      [["/rules/manual/apply", { requested_by: "ui", run_now: true, expected_draft_version: manual.draft_version }]]);
    assert.strictEqual(h.el("rulesRefresh").disabled, false);
    assert.strictEqual(h.el("rulesText").value, manual.draft_text);
  }

  const create = manualHarness();
  create.replies.push(absent, absent, empty, empty);
  await create.loadRules();
  assert.ok(create.el("rulesRefresh").disabled && !create.el("rulesSave").disabled);
  await create.saveRules();
  assert.deepStrictEqual(JSON.parse(create.posts()[0][1].body),
    { text: "", requested_by: "ui", expected_draft_version: absent.rules.manual.draft_version });
  assert.strictEqual(create.el("rulesRefresh").disabled, false);

  const stale = manualHarness();
  stale.replies.push(rulesReply(null), absent);
  await stale.loadRules();
  assert.strictEqual(stale.el("rulesText").value, "VPN active.example\n");
  stale.type("local");
  await stale.saveRules();
  assert.strictEqual(stale.posts().length, 0);
  assert.strictEqual(stale.el("rulesText").value, "local");
  assert.match(stale.el("rulesDraftInfo").value, /conflict/);

  const changedOwner = manualHarness();
  const moved = rulesReply(existing.rules.manual.draft_text);
  moved.rules.manual.draft_version = "d".repeat(64);
  changedOwner.replies.push(existing, moved);
  await changedOwner.loadRules();
  await changedOwner.refreshRules();
  assert.strictEqual(changedOwner.posts().length, 0);
  assert.match(changedOwner.el("rulesDraftInfo").value, /conflict/);

  for (const kind of ["saveRules", "refreshRules"]) {
    const race = manualHarness();
    const code = "RULES_DRAFT_CONFLICT";
    race.replies.push(existing, existing, Object.assign(new Error("conflict"), {
      code, payload: { ok: false, data: {}, error: { code } },
    }));
    await race.loadRules();
    if (kind === "saveRules") race.type("local");
    await race[kind]();
    await race[kind]();
    assert.strictEqual(race.posts().length, 1);
    assert.strictEqual(JSON.parse(race.posts()[0][1].body).expected_draft_version, existing.rules.manual.draft_version);
    assert.strictEqual(race.el("rulesText").value, kind === "saveRules" ? "local" : existing.rules.manual.draft_text);
    assert.match(race.el("rulesDraftInfo").value, /conflict/);
  }

  const h = manualHarness();
  h.replies.push(existing, existing, empty);
  await h.loadRules();
  h.type("unsaved");
  h.document.activeElement = h.el("rulesText");
  await h.listeners.focus();
  h.renderRulesPayload(empty);
  await h.listeners.pageshow();
  assert.strictEqual(h.el("rulesText").value, "unsaved");
  assert.ok(h.el("rulesRefresh").disabled && h.el("rulesSave").disabled);
  h.window.confirm = () => { h.type("new input"); return true; };
  h.replies.push(existing);
  await h.reloadManualRules();
  assert.strictEqual(h.el("rulesText").value, "new input");

  const late = manualHarness();
  let resolveFirst;
  late.replies.push(new Promise((resolve) => { resolveFirst = resolve; }), empty);
  const first = late.loadRules();
  await late.loadRules({ force: true });
  resolveFirst(existing);
  await first;
  assert.strictEqual(late.el("rulesText").value, "");
  assert.match(late.el("rulesDraftInfo").value, /empty/);
  late.replies.push(existing);
  await late.refreshRules();
  assert.strictEqual(late.posts().length, 0);
  assert.ok(late.el("rulesRefresh").disabled);

  const delayed = manualHarness();
  let resolveRead;
  delayed.replies.push(new Promise((resolve) => { resolveRead = resolve; }));
  const read = delayed.loadRules();
  delayed.type("before first read");
  resolveRead(existing);
  await read;
  assert.strictEqual(delayed.el("rulesText").value, "before first read");
  assert.ok(delayed.el("rulesSave").disabled);

  const reload = manualHarness();
  let resolveReload;
  reload.replies.push(empty, new Promise((resolve) => { resolveReload = resolve; }));
  await reload.loadRules();
  const loading = reload.reloadManualRules();
  reload.type("typed during reload");
  resolveReload(existing);
  await loading;
  assert.strictEqual(reload.el("rulesText").value, "typed during reload");
  assert.ok(reload.el("rulesRefresh").disabled);

  const invalid = manualHarness();
  const bad = rulesReply("bad", null, "", false);
  const failure = Object.assign(new Error("invalid"), { code: "RULES_VALIDATION_FAILED",
    payload: { ok: false, data: bad } });
  invalid.replies.push(existing, existing, failure, bad);
  await invalid.loadRules();
  invalid.type("bad");
  await invalid.saveRules();
  assert.match(invalid.el("rulesDraftInfo").value, /invalid/);
  assert.ok(invalid.el("rulesRefresh").disabled);
  invalid.type("fix");
  assert.strictEqual(invalid.el("rulesSave").disabled, false);

  for (const [result, owner, expected] of [
    [{ stage: "commit", changed: true, reconcile_complete: true }, "full", "result.updated"],
    [{ stage: "commit", changed: true, reconcile_complete: false }, "full", "result.saved_unconfirmed"],
    [{ stage: "version_noop", changed: false }, "full", "result.already_current"],
    [{ stage: "commit", changed: true, reconcile_complete: true }, "other", "editor.unverified"],
    [{ stage: "noop" }, "full", "editor.unverified"],
    [{ stage: "noop", changed: false }, null, "editor.unverified"],
  ]) {
    const full = manualHarness();
    const snapshot = structuredClone(existing);
    snapshot.rules.state = { status: "success", last_update_job_id: owner };
    full.replies.push(existing, { job: { job_id: "full", status: "success",
      result: { job_id: "full", status: "success", job_status: "success", ...result } } },
      owner ? snapshot : new Error("readback failed"));
    await full.loadRules();
    await full.updateAllRules();
    assert.strictEqual(full.el("rulesState").value, "settings.rules." + expected);
  }

  const concurrent = manualHarness();
  let finishSave;
  const saved = new Promise((resolve) => { finishSave = resolve; });
  let notifyPost;
  const posted = new Promise((resolve) => { notifyPost = resolve; });
  concurrent.replies.push(existing, existing, () => { notifyPost(); return saved; }, empty);
  await concurrent.loadRules();
  concurrent.type("");
  const saving = concurrent.saveRules();
  await posted;
  await concurrent.refreshRules();
  await concurrent.reloadManualRules();
  await concurrent.updateAllRules();
  assert.strictEqual(concurrent.requests.length, 3);
  concurrent.type("newer");
  finishSave(empty);
  await saving;
  assert.strictEqual(concurrent.el("rulesText").value, "newer");
  assert.ok(concurrent.el("rulesRefresh").disabled && !concurrent.el("rulesSave").disabled);

  const job = manualHarness();
  const running = rulesReply("VPN saved.example\n");
  running.rules.state.status = "running";
  job.replies.push(running);
  await job.loadRules();
  job.type("edits");
  await job.saveRules();
  await job.updateAllRules();
  assert.strictEqual(job.requests.length, 1);
  assert.ok(job.el("rulesRefresh").disabled && job.el("rulesSave").disabled);

  const settled = structuredClone(existing);
  settled.rules.state.status = "failed";
  for (const action of ["saveRules", "refreshRules"]) {
    const waiting = manualHarness();
    waiting.replies.push(existing, running, running, settled);
    await waiting.loadRules();
    if (action === "saveRules") waiting.type("DIRECT local.example");
    const text = waiting.el("rulesText").value;

    await waiting[action]();
    assert.match(waiting.el("rulesDraftInfo").value, /running/);
    waiting.renderRulesPayload(settled); // Rendering a cached summary is not a fresh observation.
    assert.ok(waiting.el("rulesSave").disabled && waiting.el("rulesRefresh").disabled);
    await waiting.listeners.focus();
    assert.ok(waiting.el("rulesSave").disabled && waiting.el("rulesRefresh").disabled);
    await waiting.listeners.pageshow();
    assert.strictEqual(waiting.el("rulesText").value, text);
    assert.strictEqual(waiting.el("rulesSave").disabled, action !== "saveRules");
    assert.strictEqual(waiting.el("rulesRefresh").disabled, action !== "refreshRules");
    assert.strictEqual(waiting.el("rulesRefreshAll").disabled, false);
    assert.strictEqual(waiting.posts().length, 0);
  }

  // The full update can take the lock after preflight but before Save reaches the server.
  const activeJob = { job_id: "job-lock", status: "running" };
  for (const [active, fresh, issue] of [
    [activeJob, settled, "dirty"],
    [{ ...activeJob, status: "queued" }, settled, "dirty"],
    [activeJob, moved, "conflict"],
    [activeJob, { rules: {} }, "unknown"],
    [{ ...activeJob, status: "failed" }, settled, "unknown"],
    [{ status: "running" }, settled, "unknown"],
  ]) {
    const locked = manualHarness();
    const code = "JOB_CONFLICT";
    const refusal = Object.assign(new Error("locked"), {
      code, payload: { ok: false, error: { code }, data: { active_job: active } },
    });
    locked.replies.push(existing, existing, refusal, running, fresh, settled);
    await locked.loadRules();
    locked.type("DIRECT local.example");
    await locked.saveRules();
    if (issue === "dirty") assert.match(locked.el("rulesDraftInfo").value, /running/);
    locked.renderRulesPayload(settled);
    assert.ok(locked.el("rulesSave").disabled);
    await locked.listeners.focus();
    assert.ok(locked.el("rulesSave").disabled);
    await locked.listeners.pageshow();
    if (issue !== "dirty") await locked.listeners.focus();
    assert.strictEqual(locked.el("rulesDraftInfo").value, 'settings.rules.editor.' + issue);
    assert.strictEqual(locked.el("rulesText").value, "DIRECT local.example");
    assert.strictEqual(locked.el("rulesSave").disabled, issue !== "dirty");
    assert.ok(locked.el("rulesRefresh").disabled);
    assert.strictEqual(locked.posts().length, 1);
    assert.strictEqual(JSON.parse(locked.posts()[0][1].body).expected_draft_version, existing.rules.manual.draft_version);
  }

  for (const [reply, issue] of [
    [moved, "conflict"],
    [rulesReply("DIRECT changed.example"), "conflict"], // Same token, different text.
    [{ rules: {} }, "unknown"],
  ]) {
    const waiting = manualHarness();
    waiting.replies.push(existing, running, reply, settled);
    await waiting.loadRules();
    waiting.type("DIRECT local.example");
    await waiting.saveRules();
    await waiting.listeners.focus();
    await waiting.listeners.pageshow(); // Neither conflict nor unknown clears on a later matching read.
    assert.strictEqual(waiting.el("rulesDraftInfo").value, `settings.rules.editor.${issue}`);
    assert.strictEqual(waiting.el("rulesText").value, "DIRECT local.example");
    assert.ok(waiting.el("rulesSave").disabled && waiting.el("rulesRefresh").disabled);
    assert.strictEqual(waiting.posts().length, 0);
  }

  const mismatch = manualHarness();
  const wrong = rulesReply("", "VPN still-active.example\n");
  wrong.rules.state = { status: "success", last_apply_job_id: "job2" };
  mismatch.replies.push(empty, empty, { job: { job_id: "job2" } }, wrong);
  await mismatch.loadRules();
  await mismatch.refreshRules();
  assert.match(mismatch.el("rulesDraftInfo").value, /unverified/);
  assert.ok(mismatch.el("rulesRefresh").disabled);
}

const manualDeadline = setTimeout(() => assert.fail("Settings actions did not settle"), 5000);
Promise.all([manualEditorCases(), trafficPreferenceCases(), lanDraftCases()]).then(() => console.log("fwrouter settings UI action integration contract ok"))
  .catch((error) => { console.error(error); process.exitCode = 1; })
  .finally(() => clearTimeout(manualDeadline));
