// settings.js — settings panel: admin event journal + routing rules
(function () {
  const el = (id) => document.getElementById(id);
  const t = (key, params) => window.FwrouterI18n?.t(key, params) || key;
  const AUTO_REFRESH_MIN_INTERVAL_MS = 2000;
  const SETTINGS_TAB_STORAGE_KEY = "fwrouter.ui.settingsTab.v1";
  const SETTINGS_TAB_VALUES = new Set(["all", "error", "watchdog", "routing", "server", "system", "diagnostic", "rules", "diagnostics", "controls"]);

  let settingsTab = readStoredSettingsTab();
  let loadedEvents = [];
  let searchQuery = "";
  let levelFilter = "";
  let selectedEventIndex = -1;
  let lastSelectedEventId = "";
  let selectedEventAdvancedOpen = false;
  let vpnSubscriptionSavedOnServer = false;
  let vpnSubscriptionSources = [];
  let settingsBootstrapped = false;
  let settingsWorkspace = null;
  let clientListSettingController = null;
  let settingsClientsTab = "all";
  let settingsServers = [];
  let settingsInventoryItems = [];
  let settingsHiddenSubjectIds = new Set();
  let settingsTrafficPreferences = {};
  const trafficDrafts = new Map();
  let trafficWrite = Promise.resolve();
  let settingsSystemVisibility = {};
  let settingsWorkspaceRevision = 0;
  let settingsInventoryRequestSeq = 0;
  let settingsInventoryHydrationSeq = 0;
  const settingsInventoryHydrations = new Map();
  let settingsInventoryAbortController = null;
  let settingsLogSearchTimer = null;
  let settingsAutoRefreshBusy = false;
  let settingsAutoRefreshLastAt = 0;
  let lastRulesValidationMessage = "";
  let lastRulesPolicyPayload = null;
  let lastRulesStatusPayload = null;
  let lastVpnSubscriptionBatchResult = null;
  let apiPathSupportPromise = null;
  let rulesPolicyRefreshTimer = null;
  const READ_CACHE_TTL_MS = {
    events: 60000,
    diagnostics: 10000,
    rules: 30000,
    inventory: 10000,
  };
  const settingsReadCache = {
    events: { payload: null, loadedAt: 0, promise: null },
    diagnostics: { payload: null, loadedAt: 0, promise: null },
    rules: { payload: null, loadedAt: 0, promise: null },
    inventory: new Map(),
  };
  let fullDiagnosticsCache = { payload: null, loadedAt: 0, promise: null, error: false };
  const fullEventCache = window.FwrouterSettingsLazyRead.createLazyReadCache({ limit: 40, ttlMs: 60000 });

  function restoreDisclosureOpen(details) {
    if (!details || details.open) return;
    // Full reads are bound to explicit summary clicks, never native toggle
    // events, since restoring open state during a rerender also emits toggle.
    details.open = true;
  }

  function normalizeSettingsTab(value) {
    const normalized = String(value || "").trim();
    return SETTINGS_TAB_VALUES.has(normalized) ? normalized : "all";
  }

  function readStoredSettingsTab() {
    try {
      return normalizeSettingsTab(window.localStorage.getItem(SETTINGS_TAB_STORAGE_KEY));
    } catch (_) {
      return "all";
    }
  }

  function persistSettingsTab(value) {
    try {
      window.localStorage.setItem(SETTINGS_TAB_STORAGE_KEY, normalizeSettingsTab(value));
    } catch (_) {
      // ignore storage errors
    }
  }

  function setSettingsTab(value) {
    settingsTab = normalizeSettingsTab(value);
    persistSettingsTab(settingsTab);
  }

  const {
    fetchJson,
    fetchApiV2,
    actionMessage,
    escapeHtml,
    setText,
    setDynamicStatus,
    clearDynamicStatus,
    translateBackendMessage,
  } = window.FwrouterUI;
  const dataStore = window.FwrouterDataStore || null;

  const {
    formatTs,
    categoryLabel,
    levelLabel,
    toLegacyEvent,
    toLegacyTechnicalEvent,
    toTypedEvent,
    toUnixSeconds,
    isJournalTab,
    matchesJournalTab,
    mergeAuditEvents,
  } = window.FwrouterSettingsEvents;
  const {
    settingsModeLabel: modeLabel,
    subjectDomainCategory,
    settingsModeOptions,
    subjectAliasPayload,
    subjectAliasConfirmed,
    subjectModeRejected,
  } = window.FwrouterLabels;

  const VALIDATION_RESULT_FLASH_MS = 4500;
  const VALIDATION_RESULT_ICON_MS = 30000;

  function flashValidationTarget(node, tone = "error") {
    if (!node) return;
    window.clearTimeout(Number(node.dataset.validationResultFlashTimer || 0));
    window.clearTimeout(Number(node.dataset.validationResultIconTimer || 0));
    node.classList.remove("is-success-scope", "is-error-scope", "has-result-icon");
    node.removeAttribute("data-result-icon");
    if (tone !== "success" && tone !== "error") return;

    node.dataset.resultIcon = tone === "success" ? "✓" : "×";
    node.classList.add("has-result-icon", tone === "success" ? "is-success-scope" : "is-error-scope");
    node.dataset.validationResultFlashTimer = String(window.setTimeout(() => {
      node.classList.remove("is-success-scope", "is-error-scope");
      delete node.dataset.validationResultFlashTimer;
    }, VALIDATION_RESULT_FLASH_MS));
    node.dataset.validationResultIconTimer = String(window.setTimeout(() => {
      node.classList.remove("has-result-icon");
      node.removeAttribute("data-result-icon");
      delete node.dataset.validationResultIconTimer;
    }, VALIDATION_RESULT_ICON_MS));
  }
  const {
    TRAFFIC_METRIC_KEYS,
    normalizeTrafficPreferences,
    renderSettingsClientsHtml,
    renderSettingsCounts,
    settingsClientActionAdapter,
  } = window.FwrouterSettingsInventory;
  const {
    renderSelectedEventContextHtml,
    renderRulesContextHtml,
    renderEventsHtml,
  } = window.FwrouterSettingsJournal;
  const {
    renderRoutingPolicyHtml,
    renderDiagnosticsHtml,
  } = window.FwrouterSettingsDomainState;

  function normalizeApiPath(path) {
    return String(path || "").split("?")[0];
  }

  async function apiPathSupported(path) {
    const normalized = normalizeApiPath(path);
    if (!apiPathSupportPromise) {
      apiPathSupportPromise = fetchJson("/api/v2/openapi.json", { cache: "no-store" })
        .then((schema) => new Set(Object.keys(schema?.paths || {})))
        .catch(() => null);
    }
    const paths = await apiPathSupportPromise;
    if (!paths) return false;
    return paths.has(normalized);
  }

  function formatLocaleNumber(value) {
    return Number(value || 0).toLocaleString(window.FwrouterI18n?.locale?.() || "ru-RU");
  }

  function cacheNow() {
    return Date.now();
  }

  function cacheFresh(entry, ttlMs) {
    return Boolean(entry?.payload) && cacheNow() - Number(entry.loadedAt || 0) < ttlMs;
  }

  function setCachePayload(entry, payload) {
    entry.payload = payload;
    entry.loadedAt = cacheNow();
    return payload;
  }

  function inventoryCacheKey(tab) {
    return String(tab || "all");
  }

  function getInventoryCacheEntry(tab) {
    const key = inventoryCacheKey(tab);
    if (!settingsReadCache.inventory.has(key)) {
      settingsReadCache.inventory.set(key, { payload: null, loadedAt: 0, promise: null });
    }
    return settingsReadCache.inventory.get(key);
  }

  function invalidateSettingsCaches(scopes) {
    const wanted = new Set(Array.isArray(scopes) ? scopes : [scopes]);
    if (wanted.has("journal")) settingsReadCache.events = { payload: null, loadedAt: 0, promise: null };
    if (wanted.has("rules")) settingsReadCache.rules = { payload: null, loadedAt: 0, promise: null };
    if (wanted.has("health") || wanted.has("diagnostics")) {
      settingsReadCache.diagnostics = { payload: null, loadedAt: 0, promise: null };
    }
    if (wanted.has("inventory")) {
      settingsReadCache.inventory.clear();
      settingsInventoryRequestSeq += 1;
      settingsInventoryHydrationSeq += 1;
      settingsInventoryAbortController?.abort();
    }
    if (wanted.has("workspace")) settingsWorkspace = null;
    if (wanted.has("servers")) settingsServers = [];
    const dataStoreKeys = [];
    if (wanted.has("workspace")) dataStoreKeys.push("settingsWorkspace");
    if (wanted.has("inventory")) dataStoreKeys.push("settingsInventory");
    if (wanted.has("servers")) dataStoreKeys.push("servers");
    if (wanted.has("display")) dataStoreKeys.push("settingsDisplay");
    if (dataStoreKeys.length) dataStore?.invalidate?.(dataStoreKeys);
  }

  function updateRefreshStatus(id, key, background) {
    if (background) {
      setText(id, t("status.refreshing"));
    } else {
      setDynamicStatus(id, key);
    }
  }

  function normalizeSubscriptionUrlList(values) {
    const urls = [];
    const seen = new Set();
    (values || []).forEach((item) => {
      const url = String(item || "").trim();
      if (!url || seen.has(url)) return;
      seen.add(url);
      urls.push(url);
    });
    return { urls };
  }

  function subscriptionMetadataUrls(subscription) {
    const items = subscription?.metadata?.subscriptions?.items;
    if (!Array.isArray(items)) return [];
    return normalizeSubscriptionUrlList(
      items
        .filter((item) => item && item.enabled !== false)
        .map((item) => item.url)
    ).urls;
  }

  function safeSubscriptionSourceLabel(item, index) {
    const display = String(item?.display_label || "").trim();
    const candidate = String(item?.display_name || item?.label || item?.name || "").trim();
    const safePlainLabel = (value) => value && value.length <= 120
      && !/^(?:sub|server|member|source|logical|node|entity|uuid)[:_-]/i.test(value)
      && !/^(?:https?:\/\/|[\w.-]+\.[a-z]{2,}(?::\d+)?(?:\/|$))/i.test(value)
      && !/[@?#]/.test(value)
      && !/(?:token|password|secret|credential)=/i.test(value);
    const safeOriginLabel = /^https?:\/\/(?:[a-z0-9.-]+(?::\d{1,5})?|\[[0-9a-f:]+\](?::\d{1,5})?)\/…(?:\s+\(\d+\))?$/i.test(display);
    if (safeOriginLabel) return display;
    if (safePlainLabel(display)) return display;
    if (safePlainLabel(candidate)) {
      return candidate;
    }
    return t("html.settings.saved_subscription_source_number", { index: Number(index || 1) });
  }

  function renderVpnSubscriptionDeleteSources(subscription) {
    const select = el("vpnSubscriptionDeleteSource");
    const button = el("vpnSubscriptionDelete");
    if (!select || !button) return;
    const selectedSourceRef = select.value;
    vpnSubscriptionSources = (Array.isArray(subscription?.metadata?.subscriptions?.items)
      ? subscription.metadata.subscriptions.items : [])
      .filter((item) => item && String(item.source_ref || "").trim());
    select.innerHTML = vpnSubscriptionSources.map((item, index) =>
      `<option value="${escapeHtml(String(item.source_ref))}">${escapeHtml(safeSubscriptionSourceLabel(item, index + 1))}</option>`
    ).join("");
    if (vpnSubscriptionSources.some((item) => String(item.source_ref) === selectedSourceRef)) {
      select.value = selectedSourceRef;
    }
    const hasSource = vpnSubscriptionSources.length > 0;
    const showSourceSelect = vpnSubscriptionSources.length > 1;
    select.hidden = !showSourceSelect;
    const enhancedSelect = select.closest(".lg-select");
    if (enhancedSelect) enhancedSelect.style.display = showSourceSelect ? "" : "none";
    window.FwrouterLiquidSelect?.refresh(enhancedSelect?.parentElement || select.parentElement);
    button.hidden = !hasSource;
    button.disabled = !hasSource;
    syncVpnSubscriptionHint();
  }

  function normalizeSubscriptionPayload(j) {
    return String(
      (j && (
        j.url ||
        j.subscription_url ||
        j.subscriptionUrl ||
        j.value
      )) || ""
    ).trim();
  }

  function syncLevelDropdown() {
    const root = el("adminEventsLevel");
    const trigger = el("adminEventsLevelTrigger");
    const menu = el("adminEventsLevelMenu");
    const label = el("adminEventsLevelLabel");

    if (!root || !trigger || !menu || !label) return;

    const text = levelFilter ? levelLabel(levelFilter) : t("settings.level.all");

    label.textContent = text;
    trigger.setAttribute("aria-expanded", root.classList.contains("is-open") ? "true" : "false");
    menu.hidden = !root.classList.contains("is-open");

    menu.querySelectorAll("[data-level-value]").forEach((btn) => {
      btn.classList.toggle("is-active", (btn.dataset.levelValue || "") === levelFilter);
    });
  }

  function getEventSourceIndex(item) {
    const explicit = Number(item?.source_index);
    if (Number.isFinite(explicit) && explicit >= 0) return explicit;
    const idx = loadedEvents.indexOf(item);
    return idx >= 0 ? idx : -1;
  }

  function renderSelectedEventContext() {
    const card = document.querySelector("#settings-top .settings-summary-card");
    const title = document.querySelector("#settings-top .settings-summary-card .panel__head .label");
    const body = document.querySelector("#settings-top .settings-summary-card__body");

    if (!card || !body) return;

    if (title) {
      title.textContent = t("settings.details.event");
    }

    const item = loadedEvents[selectedEventIndex];
    const priorDisclosure = body.querySelector("[data-event-full-disclosure]");
    if (priorDisclosure) selectedEventAdvancedOpen = Boolean(priorDisclosure.open);
    card.classList.toggle("has-selected-event", Boolean(item));
    const full = item?.event_id ? fullEventCache.peek(String(item.event_id)) : null;
    const selectedId = String(item?.event_id || item?.id || "");
    if (selectedId !== lastSelectedEventId) selectedEventAdvancedOpen = false;
    lastSelectedEventId = selectedId;
    body.innerHTML = renderSelectedEventContextHtml(item ? { ...item, advanced_event: full?.value || null, advanced_loading: Boolean(full?.promise), advanced_error: Boolean(full?.error) } : item);
    if (selectedEventAdvancedOpen) restoreDisclosureOpen(body.querySelector("[data-event-full-disclosure]"));
  }

  function renderDiagnosticsView(wrap, report, fullReport = fullDiagnosticsCache.payload, fullError = fullDiagnosticsCache.error) {
    const wasOpen = Boolean(wrap.querySelector("[data-diagnostics-full]")?.open);
    wrap.innerHTML = renderDiagnosticsHtml(report || {}, fullReport, fullError);
    if (wasOpen) restoreDisclosureOpen(wrap.querySelector("[data-diagnostics-full]"));
  }

  async function loadFullEvent(eventId, force = false) {
    const id = String(eventId || "");
    if (!id) return;
    let entry = fullEventCache.peek(id);
    if (!force && entry?.value && Date.now() - entry.loadedAt < 60000) return entry.value;
    if (entry?.promise) return entry.promise;
    if (entry) entry.error = false;
    const pending = fullEventCache.read(id, () => fetchJson(`/api/v2/events/${encodeURIComponent(id)}`, { cache: "no-store" }), force);
    // The bounded cache may evict this entry while the request is pending.
    // Keep the object reference so completion can still populate its result.
    entry = fullEventCache.peek(id);
    return pending
      .then((result) => {
        entry.value = result?.found ? result.event : null;
        entry.error = !entry.value;
        return entry.value;
      })
      .catch(() => { entry.error = true; return null; })
      .finally(() => {
        if (loadedEvents[selectedEventIndex]?.event_id === id) {
          renderSelectedEventContext();
          restoreDisclosureOpen(document.querySelector("#settings-top [data-event-full-disclosure]"));
        }
      });
  }

  function renderRulesContext(status) {
    const card = document.querySelector("#settings-top .settings-summary-card");
    const title = document.querySelector("#settings-top .settings-summary-card .panel__head .label");
    const body = document.querySelector("#settings-top .settings-summary-card__body");

    if (!card || !body) return;

    if (title) {
      title.textContent = t("settings.details.rules");
    }

    body.innerHTML = renderRulesContextHtml(status);
  }

  function syncSelectedEventRows() {
    document.querySelectorAll("#settings-top [data-event-row]").forEach((row) => {
      const idx = Number(row.dataset.eventRow);
      row.classList.toggle("is-selected", idx === selectedEventIndex);
    });
  }

  function selectSettingsEvent(index) {
    const next = Number(index);

    if (!Number.isFinite(next) || next < 0 || !loadedEvents[next]) {
      selectedEventIndex = -1;
    } else {
      selectedEventIndex = next;
    }

    syncSelectedEventRows();
    renderSelectedEventContext();
  }

  function syncVpnSubscriptionHint() {
    const input = el("vpnSubscriptionUrl");
    const hint = el("vpnSubscriptionHint");

    if (!input || !hint) return;

    const urls = collectVpnSubscriptionUrls();
    const active = urls.length > 0 || vpnSubscriptionSavedOnServer;

    hint.classList.toggle("is-active", active);
    hint.classList.toggle("is-empty", !active);

    if (urls.length > 0) {
      hint.textContent = t("settings.subscription.active");
    } else {
      hint.textContent = vpnSubscriptionSavedOnServer ? t("settings.subscription.saved") : t("settings.subscription.not_set");
    }

    syncVpnSubscriptionSubmitLabel();
    renderVpnSubscriptionBatchResult();
  }

  function vpnSubscriptionUrlInputs() {
    return Array.from(document.querySelectorAll("[data-vpn-subscription-url-input], #vpnSubscriptionUrl"));
  }

  function collectVpnSubscriptionUrls() {
    return normalizeSubscriptionUrlList(vpnSubscriptionUrlInputs().map((input) => input.value)).urls;
  }

  function populateVpnSubscriptionFields(urls) {
    const first = el("vpnSubscriptionUrl");
    if (!first) return;
    const normalized = normalizeSubscriptionUrlList(urls).urls;
    resetVpnSubscriptionExtraFields();
    first.value = normalized[0] || "";
    normalized.slice(1).forEach((url) => addVpnSubscriptionField(url));
    syncVpnSubscriptionHint();
  }

  function syncVpnSubscriptionSubmitLabel() {
    const save = el("vpnSubscriptionSave");
    if (!save) return;
    const key = collectVpnSubscriptionUrls().length > 1
      ? "html.settings.save_subscriptions"
      : "html.settings.save_subscription";
    save.dataset.i18n = key;
    save.textContent = t(key);
  }

  function addVpnSubscriptionField(value = "") {
    const list = el("vpnSubscriptionUrlList");
    if (!list) return null;

    const row = document.createElement("div");
    row.className = "settings-subscription-url-row settings-subscription-url-row--extra";
    row.innerHTML = `
      <label class="field settings-subscription-field">
        <span class="field__label">${escapeHtml(t("html.settings.subscription_url"))}</span>
        <input
          class="input input--mono settings-subscription-input"
          type="url"
          placeholder="https://example.com/subscription"
          autocomplete="off"
          spellcheck="false"
          data-vpn-subscription-url-input
        />
      </label>
      <button class="btn settings-subscription-remove" type="button" data-vpn-subscription-remove>${escapeHtml(t("html.settings.remove_subscription_field"))}</button>
    `;
    const input = row.querySelector("[data-vpn-subscription-url-input]");
    if (input) input.value = value;
    list.appendChild(row);
    syncVpnSubscriptionHint();
    return input;
  }

  function resetVpnSubscriptionExtraFields() {
    document.querySelectorAll("[data-vpn-subscription-remove]").forEach((button) => {
      button.closest(".settings-subscription-url-row--extra")?.remove();
    });
  }

  function syncVpnSubscriptionDynamicLabels() {
    document.querySelectorAll(".settings-subscription-url-row--extra .field__label").forEach((node) => {
      node.textContent = t("html.settings.subscription_url");
    });
    document.querySelectorAll("[data-vpn-subscription-remove]").forEach((node) => {
      node.textContent = t("html.settings.remove_subscription_field");
    });
    syncVpnSubscriptionSubmitLabel();
  }

  function renderVpnSubscriptionBatchResult() {
    const target = el("vpnSubscriptionBatchResult");
    if (!target) return;
    if (!lastVpnSubscriptionBatchResult) {
      target.hidden = true;
      target.innerHTML = "";
      return;
    }

    const batch = normalizeSubscriptionOperationResult(lastVpnSubscriptionBatchResult);
    const errors = Array.isArray(batch.items) ? batch.items.filter((item) => !item.ok) : [];
    const sourceOutcomes = Array.isArray(batch.source_outcomes) ? batch.source_outcomes : [];
    const failedSources = sourceOutcomes.filter((item) => ["partial", "failed", "unconfirmed", "error"].includes(String(item?.outcome || "").toLowerCase()));
    const operationOutcome = String(batch.outcome || "").toLowerCase();
    const operationFailed = ["partial", "failed", "unconfirmed"].includes(operationOutcome);
    const operationReason = translateBackendMessage(String(batch.error_message || batch.message || ""))
      || t(`settings.subscription.outcome.${operationOutcome || "failed"}`);
    if (!errors.length && !failedSources.length && !operationFailed && sourceOutcomes.length) {
      target.hidden = true;
      target.innerHTML = "";
      return;
    }
    const failureReason = (item) => {
      const code = String(item?.error?.code || item?.error_code || "").trim();
      const localized = code ? t(`api_error.${code}`) : "";
      if (localized && localized !== `api_error.${code}`) return localized;
      return translateBackendMessage(String(
        item?.error?.message || item?.error?.error_message || item?.error_message || ""
      )) || actionMessage({ payload: { error: item?.error || { code: code || "SUBSCRIPTION_BATCH_FAILED" } } });
    };
    const receivedServers = Array.isArray(batch.items)
      ? batch.items.reduce((sum, item) => sum + (item && item.ok ? Number(item.servers_count || 0) : 0), 0)
      : 0;
    const newServers = Number(batch.imported_servers || 0);
    const knownServers = Math.max(0, receivedServers - newServers);
    const updatedServers = receivedServers;
    target.hidden = false;
    const showSummary = Array.isArray(batch.items) || ["received_servers", "imported_servers", "errors"].some((key) => batch[key] !== undefined);
    target.innerHTML = `
      ${operationFailed && !failedSources.length && !errors.length ? `
        <div class="settings-subscription-batch-result__visible-errors" role="alert">
          <div class="settings-subscription-batch-result__error"><strong>${escapeHtml(t("settings.subscription.all_sources"))}</strong><span>${escapeHtml(operationReason)}</span></div>
        </div>
      ` : ""}
      ${failedSources.length ? `
        <div class="settings-subscription-batch-result__visible-errors" role="alert">
          ${failedSources.map((item, index) => `
            <div class="settings-subscription-batch-result__error">
              <strong>${escapeHtml(safeSubscriptionSourceLabel(item, index + 1))}</strong>
              <span>${escapeHtml(translateBackendMessage(String(item.error_message || "")) || t(`settings.subscription.outcome.${String(item.outcome || "failed")}`))}</span>
            </div>
          `).join("")}
        </div>
      ` : ""}
      ${showSummary ? `<div class="settings-subscription-batch-result__summary">
        <span>${escapeHtml(t("settings.subscription.batch.received", { count: receivedServers }))}</span>
        <span>${escapeHtml(t("settings.subscription.batch.new_servers", { count: newServers }))}</span>
        <span>${escapeHtml(t("settings.subscription.batch.known_servers", { count: knownServers }))}</span>
        <span>${escapeHtml(t("settings.subscription.batch.updated_servers", { count: updatedServers }))}</span>
        <span>${escapeHtml(t("settings.subscription.batch.errors", { count: Number(batch.errors || errors.length) }))}</span>
      </div>` : ""}
      ${errors.length && !failedSources.length ? `
        <div class="settings-subscription-batch-result__visible-errors" role="alert">
          ${errors.map((item) => `
            <div class="settings-subscription-batch-result__error">
              <strong>${escapeHtml(item.url_label || t("settings.subscription.batch.url_index", { index: item.url_index || "-" }))}</strong>
              <span>${escapeHtml(failureReason(item))}</span>
            </div>
          `).join("")}
        </div>
      ` : ""}
      ${failedSources.length || (!failedSources.length && errors.length) || (operationFailed && batch.error_code) ? `
        <details class="admin-advanced settings-subscription-batch-result__details">
          <summary class="admin-advanced__summary">${escapeHtml(t("settings.subscription.batch.details"))}</summary>
          <div class="settings-subscription-batch-result__errors">
            ${failedSources.map((item) => `<div class="settings-subscription-batch-result__error"><span>${escapeHtml(String(item.error_code || item.outcome || ""))}</span><span>${escapeHtml(String(item.source_ref || ""))}</span></div>`).join("")}
            ${!failedSources.length ? errors.map((item) => `<div class="settings-subscription-batch-result__error"><span class="mono">${escapeHtml(String(item.error?.code || item.error_code || "SUBSCRIPTION_BATCH_FAILED"))}</span><span>${escapeHtml(String(item.stage || ""))}</span></div>`).join("") : ""}
            ${operationFailed && batch.error_code ? `<div class="settings-subscription-batch-result__error"><span>${escapeHtml(String(batch.error_code))}</span></div>` : ""}
          </div>
        </details>
      ` : ""}
    `;
  }

  function slugifySystemId(value) {
    return String(value || "")
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9а-яё_]+/gi, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 64);
  }

  function systemVisibilityFromSettings(settings) {
    const result = {
      local_client: true,
      external_client: true,
      service: true,
      infrastructure: true,
      lan: true,
      external_network_source: true,
      vless_client: true,
      vpn_runtime: true,
      docker: true,
      host: true,
    };
    const source = settings && typeof settings.system_visibility === "object"
      ? settings.system_visibility
      : {};
    Object.entries(source).forEach(([key, value]) => {
      const systemId = slugifySystemId(key);
      if (systemId) result[systemId] = Boolean(value);
    });
    return result;
  }

  function systemVisible(systemId, settings) {
    const visibility = Object.keys(settingsSystemVisibility).length
      ? settingsSystemVisibility
      : systemVisibilityFromSettings(settings || {});
    const normalized = slugifySystemId(systemId);
    return normalized ? visibility[normalized] !== false : true;
  }

  function renderSettingsConnections() {
    const wrap = el("settingsClientsWrap");
    if (!wrap) return;
    const meta = el("settingsClientsMeta");
    if (meta) meta.textContent = t("settings.connections.meta");
    const systems = Array.isArray(settingsWorkspace?.display_systems)
      ? settingsWorkspace.display_systems.filter((system) => system?.show_in_connections !== false)
      : [];
    syncSettingsClientTabs();
    syncSettingsExternalClientCreate();
    if (!systems.length) {
      wrap.innerHTML = `
        <div class="settings-events__empty muted">
          ${escapeHtml(t("settings.connections.empty"))}
        </div>
      `;
      return;
    }
    const kindLabel = {
      core: "core",
      managed: "managed",
      external: "external",
      inventory: "inventory",
    };
    wrap.innerHTML = `
      <div class="settings-systems__list">
        ${systems.map((system) => {
      const systemKey = settingsConnectionKey(system);
      const visible = systemVisible(systemKey, settingsWorkspace?.display_settings);
      const count = Number(system.count || 0);
      const custom = Boolean(system.custom);
      const kind = String(system.kind || system.lifecycle_mode || "external").toLowerCase();
      const connectionType = String(system.connection_type || "").toLowerCase();
      const description = settingsSystemDescription(system);
      const readiness = system.readiness && typeof system.readiness === "object" ? system.readiness : null;
      const readinessDetails = readiness && readiness.details && typeof readiness.details === "object" ? readiness.details : {};
      const missingFields = readiness && Array.isArray(readiness.missing_fields) ? readiness.missing_fields : [];
      const infoItems = [
        system.connection_id ? ["connection_id", system.connection_id] : null,
        system.connection_type !== "display_only" && system.integration_mode ? [t("settings.connections.info.integration"), integrationModeLabel(system.integration_mode)] : null,
        connectionType !== "display_only" && system.refresh_mode ? [t("settings.connections.info.refresh"), refreshModeLabel(system.refresh_mode)] : null,
        system.replacement_target ? [t("settings.connections.info.replaces"), replacementTargetLabel(system.replacement_target)] : null,
        system.runtime_type ? [t("settings.connections.info.runtime"), system.runtime_type] : null,
        system.location ? [t("settings.connections.info.location"), connectionLocationLabel(system.location)] : null,
        system.address ? [t("settings.connections.info.address"), system.address] : null,
        readiness?.state ? [t("settings.connections.info.readiness"), readinessLabel(readiness.state)] : null,
        readinessDetails.active_as_runtime_adapter ? [t("settings.connections.info.runtime_adapter"), t("runtime.active")] : null,
        readinessDetails.runtime_adapter_role ? [t("settings.connections.info.role"), readinessDetails.runtime_adapter_role] : null,
        readinessDetails.role === "vpn_dataplane" && readinessDetails.tcp_redir_port_present === false ? ["TCP redir", t("settings.connections.not_set")] : null,
        readinessDetails.role === "vpn_dataplane" && readinessDetails.udp_tproxy_port_present === false ? ["UDP TProxy", t("settings.connections.not_set")] : null,
        missingFields.length ? [t("settings.connections.info.missing"), missingFields.join(", ")] : null,
        system.last_seen_at ? [t("settings.connections.info.last_seen"), formatTs(system.last_seen_at)] : null,
        system.last_action ? [t("settings.connections.info.action"), system.last_action] : null,
        system.channel ? [t("settings.connections.info.channel"), system.channel] : null,
      ].filter(Boolean);
      return `
        <div
          class="settings-client-row settings-system-row${visible ? " is-visible" : " is-hidden"}"
          data-settings-system-row="${escapeHtml(systemKey)}"
          data-settings-system-open="${escapeHtml(systemKey)}"
          tabindex="0"
          role="button"
          title="${escapeHtml(t("settings.connections.open_details"))}"
        >
          <div class="settings-system-row__main">
            <div class="settings-system-row__title">${escapeHtml(settingsSystemLabel(system))}</div>
            <div class="settings-system-row__meta muted">${escapeHtml(description || t("settings.connections.display_meta"))}</div>
            ${infoItems.length ? `
              <div class="settings-system-row__info">
                ${infoItems.map(([label, value]) => `
                  <div class="settings-system-row__info-item">
                    <span>${escapeHtml(label)}</span>
                    <strong>${escapeHtml(value || "—")}</strong>
                  </div>
                `).join("")}
              </div>
            ` : ""}
          </div>
          <div class="settings-system-row__badges">
            <span class="pill settings-system-row__kind">${escapeHtml(kindLabel[kind] || kind)}</span>
            ${connectionType ? `<span class="pill settings-system-row__kind">${escapeHtml(connectionRoleLabel(system))}</span>` : ""}
            ${count ? `<span class="pill mono">${escapeHtml(String(count))}</span>` : ""}
            <button
              class="pill settings-system-row__toggle${visible ? " is-shown" : " is-hidden"}"
              type="button"
              data-settings-system-toggle="${escapeHtml(systemKey)}"
              aria-pressed="${visible ? "true" : "false"}"
              title="${escapeHtml(t("settings.connections.show_title"))}"
            >${escapeHtml(visible ? t("settings.connections.show") : t("settings.connections.hidden"))}</button>
            ${custom ? `
              <button
                class="pill settings-system-row__delete"
                type="button"
                data-settings-system-delete="${escapeHtml(systemKey)}"
                title="${escapeHtml(t("settings.connections.delete_title"))}"
              >${escapeHtml(t("inventory.delete"))}</button>
            ` : ""}
          </div>
        </div>
      `;
        }).join("")}
      </div>
    `;
  }

  function settingsConnectionById(systemId) {
    const normalized = slugifySystemId(systemId);
    const systems = Array.isArray(settingsWorkspace?.display_systems)
      ? settingsWorkspace.display_systems
      : [];
    return systems.find((item) => settingsConnectionKey(item) === normalized) || null;
  }

  function settingsConnectionKey(system) {
    if (system?.custom) return slugifySystemId(system?.connection_id);
    return slugifySystemId(system?.system_id || system?.id);
  }

  function settingsSystemI18nKey(system, field) {
    const systemId = String(system?.system_id || "").trim();
    if (!systemId || system?.custom) return "";
    return `display.system.${field}.${systemId}`;
  }

  function settingsSystemLabel(system) {
    const key = settingsSystemI18nKey(system, "title");
    if (key) {
      const label = t(key);
      if (label !== key) return label;
    }
    return String(system?.label || system?.system_id || "").trim();
  }

  function settingsSystemDescription(system) {
    const key = settingsSystemI18nKey(system, "description");
    if (key) {
      const description = t(key);
      if (description !== key) return description;
    }
    return String(system?.description || system?.status_text || "").trim();
  }

  function connectionRoleLabel(system) {
    const role = system.api_guide?.role || system.readiness?.details?.role;
    if (role === "traffic_accounting") return t("settings.connections.role.traffic_accounting");
    if (role === "explicit_client_runtime") return t("settings.connections.replacement_external_client");
    if (role === "vpn_dataplane") return t("settings.connections.replacement_vpn_dataplane");
    if (role === "unsupported") return t("settings.connections.target_unavailable");
    return connectionTypeLabel(system.connection_type);
  }

  function connectionTypeLabel(value) {
    const raw = String(value || "").toLowerCase();
    if (raw === "external_management") return t("settings.connections.type.external_management");
    if (raw === "external_vpn_module") return t("settings.connections.type.external_vpn_module");
    if (raw === "external_network_source" || raw === "external_network") return t("settings.connections.type.external_network_source");
    if (raw === "display_only") return t("settings.connections.type.display_only");
    return raw || "external";
  }

  function integrationModeLabel(value) {
    const raw = String(value || "").toLowerCase();
    if (raw === "api_push") return t("settings.connections.integration.api_push");
    if (raw === "http_poll") return t("settings.connections.integration.http_poll");
    if (raw === "command_probe") return t("settings.connections.integration.command_probe");
    if (raw === "file_read") return t("settings.connections.integration.file_read");
    return raw || "—";
  }

  function refreshModeLabel(value) {
    const raw = String(value || "").toLowerCase();
    if (raw === "on_change") return t("settings.connections.refresh.on_change");
    if (raw === "manual") return t("settings.connections.refresh.manual");
    if (raw === "interval") return t("settings.connections.refresh.interval");
    return raw || "—";
  }

  function readinessLabel(value) {
    const raw = String(value || "").toLowerCase();
    if (raw === "active") return t("settings.connections.readiness.active");
    if (raw === "ready") return t("settings.connections.readiness.ready");
    if (raw === "seen") return t("settings.connections.readiness.seen");
    if (raw === "incomplete") return t("settings.connections.readiness.incomplete");
    return raw || "—";
  }

  function runtimeReplacementTargets() {
    const targets = settingsWorkspace?.runtime_replacement_targets;
    return Array.isArray(targets) ? targets : [];
  }

  function replacementTargetLabel(value) {
    const raw = String(value || "").toLowerCase();
    const targets = runtimeReplacementTargets();
    const target = targets.find((item) => item.target === raw);
    if (!target) return raw || "—";
    const label = target.role === "vpn_dataplane"
      ? t("settings.connections.replacement_vpn_dataplane")
      : t("settings.connections.replacement_external_client");
    return targets.some((item) => item.role === target.role && item.target !== raw)
      ? `${label} (${raw})` : label;
  }

  function connectionLocationLabel(value) {
    const raw = String(value || "").trim().toLowerCase();
    const key = raw === "docker"
      ? "settings.connections.location.docker"
      : raw === "host"
        ? "settings.connections.location.host"
        : raw === "ip"
          ? "settings.connections.location.ip"
          : "settings.connections.location.manual";
    return t(key);
  }

  function renderExternalConnectionGuide(system) {
    const guideJson = connectionGuideJson(system);
    return `
      <div class="settings-system-guide">
        <div class="settings-system-guide__head">
          <strong>${escapeHtml(t("settings.connections.json_title"))}</strong>
          <button class="settings-system-guide__copy" type="button" data-settings-copy-guide="${escapeHtml(settingsConnectionKey(system))}">${escapeHtml(t("settings.connections.copy"))}</button>
        </div>
        <pre class="settings-system-guide__json"><code>${escapeHtml(guideJson)}</code></pre>
      </div>
    `;
  }

  function connectionGuideJson(system) {
    const guide = system && system.api_guide && typeof system.api_guide === "object" ? system.api_guide : {};
    const connectionType = String(system.connection_type || "external_management").toLowerCase();
    const fallbackGuide = {
      connection_type: connectionType,
      configure: {
        connection_id: settingsConnectionKey(system),
        system_id: slugifySystemId(system.system_id || settingsConnectionKey(system)),
        label: system.label || "",
        location: system.location || "manual",
        address: system.address || "",
      },
    };
    return JSON.stringify(Object.keys(guide).length ? guide : fallbackGuide, null, 2);
  }

  function connectionSettingsJson(system) {
    const settings = {
      connection_id: system.connection_id || "",
      system_id: system.system_id || "",
      label: system.label || "",
      kind: system.kind || "",
      lifecycle_mode: system.lifecycle_mode || "",
      connection_type: system.connection_type || "",
      location: system.location || "",
      address: system.address || "",
      runtime_type: system.runtime_type || "",
      replacement_target: system.replacement_target || "",
      integration_mode: system.integration_mode || "api_push",
      refresh_mode: system.refresh_mode || "on_change",
      endpoints: system.endpoints || {},
      capabilities: system.capabilities || {},
      collector_config: system.collector_config || {},
      readiness: system.readiness || {},
    };
    return JSON.stringify(settings, null, 2);
  }

  function keyValueLine(value) {
    const data = value && typeof value === "object" && !Array.isArray(value) ? value : {};
    return Object.entries(data)
      .filter(([, val]) => String(val || "").trim())
      .map(([key, val]) => `${key}=${val}`)
      .join(", ");
  }

  function renderSettingsConnectionDetailInfo(system) {
    const readiness = system.readiness && typeof system.readiness === "object" ? system.readiness : {};
    const details = readiness.details && typeof readiness.details === "object" ? readiness.details : {};
    const missing = Array.isArray(readiness.missing_fields) ? readiness.missing_fields : [];
    const rows = [
      [t("settings.connections.info.connection_id"), system.connection_id || ""],
      [t("settings.connections.info.requested_by"), system.requested_by || ""],
      [t("settings.connections.info.collector"), system.collector || ""],
      [t("settings.connections.info.role"), connectionRoleLabel(system)],
      [t("settings.connections.info.integration"), system.connection_type === "display_only" ? "" : integrationModeLabel(system.integration_mode)],
      [t("settings.connections.info.refresh"), system.connection_type === "display_only" ? "" : refreshModeLabel(system.refresh_mode)],
      [t("settings.connections.info.replaces"), replacementTargetLabel(system.replacement_target)],
      [t("settings.connections.info.runtime"), system.runtime_type || ""],
      [t("settings.connections.info.location"), connectionLocationLabel(system.location)],
      [t("settings.connections.info.address"), system.address || ""],
      [t("settings.connections.info.readiness"), readinessLabel(readiness.state)],
      [t("settings.connections.info.missing"), missing.join(", ")],
      [t("settings.connections.info.runtime_adapter"), details.active_as_runtime_adapter ? t("runtime.active") : ""],
      [t("settings.connections.info.last_seen"), system.last_seen_at ? formatTs(system.last_seen_at) : ""],
    ].filter(([, value]) => String(value || "").trim());
    return `
      <div class="settings-connection-detail__info">
        ${rows.map(([label, value]) => `
          <div class="settings-system-row__info-item">
            <span>${escapeHtml(label)}</span>
            <strong>${escapeHtml(value || "—")}</strong>
          </div>
        `).join("")}
      </div>
    `;
  }

  function openSettingsConnectionDetails(systemId) {
    const system = settingsConnectionById(systemId);
    if (!system) return;
    closeSettingsConnectionDetails();
    const dialog = document.createElement("div");
    dialog.className = "settings-connection-dialog settings-connection-detail";
    dialog.dataset.settingsConnectionDetailSystem = settingsConnectionKey(system);
    const title = String(settingsSystemLabel(system) || t("settings.connections.details")).trim();
    dialog.innerHTML = `
      <div class="settings-connection-dialog__backdrop" data-settings-connection-detail-close></div>
      <section class="settings-connection-dialog__panel settings-connection-detail__panel" role="dialog" aria-modal="true" aria-label="${escapeHtml(title)}">
        <div class="settings-connection-dialog__head">
          <div>
            <h3>${escapeHtml(title)}</h3>
            <div class="settings-connection-detail__subtitle">${escapeHtml(connectionRoleLabel(system))}</div>
          </div>
          <button class="settings-connection-dialog__close" type="button" data-settings-connection-detail-close aria-label="${escapeHtml(t("settings.connections.close"))}">×</button>
        </div>
        ${renderSettingsConnectionDetailInfo(system)}
        ${renderSettingsConnectionDetailActions(system)}
        ${renderSettingsConnectionEditForm(system)}
        <div class="settings-connection-detail__sections">
          <section class="settings-connection-detail__section">
            <div class="settings-connection-detail__section-title">${escapeHtml(t("settings.connections.settings_json"))}</div>
            <pre class="settings-system-guide__json"><code>${escapeHtml(connectionSettingsJson(system))}</code></pre>
          </section>
          <section class="settings-connection-detail__section">
            <div class="settings-connection-detail__section-title">
              <span>${escapeHtml(t("settings.connections.contract_json"))}</span>
              <button class="settings-system-guide__copy" type="button" data-settings-copy-guide="${escapeHtml(settingsConnectionKey(system))}">${escapeHtml(t("settings.connections.copy"))}</button>
            </div>
            <pre class="settings-system-guide__json"><code>${escapeHtml(connectionGuideJson(system))}</code></pre>
          </section>
        </div>
      </section>
    `;
    document.body.appendChild(dialog);
    dialog.querySelector("[data-settings-connection-detail-close]")?.focus?.();
  }

  function closeSettingsConnectionDetails() {
    document.querySelector(".settings-connection-detail")?.remove();
  }

  function renderSettingsConnectionDetailActions(system) {
    const systemId = settingsConnectionKey(system);
    const visible = systemVisible(systemId, settingsWorkspace?.display_settings);
    const custom = Boolean(system.custom);
    return `
      <div class="settings-connection-detail__actions" aria-label="${escapeHtml(t("settings.connections.actions"))}">
        <button
          class="settings-connection-detail__action settings-connection-detail__action--toggle${visible ? " is-shown" : " is-hidden"}"
          type="button"
          data-settings-system-toggle="${escapeHtml(systemId)}"
          aria-pressed="${visible ? "true" : "false"}"
        >${escapeHtml(visible ? t("settings.connections.disable_display") : t("settings.connections.enable_display"))}</button>
        ${custom ? `
          <button
            class="settings-connection-detail__action settings-connection-detail__action--delete"
            type="button"
            data-settings-system-delete="${escapeHtml(systemId)}"
          >${escapeHtml(t("settings.connections.delete"))}</button>
        ` : `
          <button
            class="settings-connection-detail__action settings-connection-detail__action--unavailable"
            type="button"
            disabled
            title="${escapeHtml(t("settings.connections.auto_discovered_title"))}"
          >${escapeHtml(t("settings.connections.delete_unavailable"))}</button>
        `}
      </div>
    `;
  }

  function renderSettingsConnectionEditForm(system) {
    if (!(system?.custom || system?.customizable)) return "";
    const systemId = settingsConnectionKey(system);
    const connectionType = String(system.connection_type || "external_management");
    const integrationMode = normalizeIntegrationMode(system.integration_mode);
    const refreshMode = normalizeRefreshMode(system.refresh_mode, integrationMode);
    const endpoints = keyValueLine(system.endpoints || {});
    const collectorConfig = JSON.stringify(system.collector_config || JSON.parse(externalCollectorPlaceholder(integrationMode, refreshMode)), null, 2);
    const displayOnly = connectionType === "display_only";
    const showRuntime = !displayOnly && connectionType !== "external_management";
    return `
      <form
        class="settings-connection-detail__edit"
        data-settings-connection-edit="${escapeHtml(systemId)}"
        data-settings-connection-edit-type="${escapeHtml(connectionType)}"
      >
        <div class="settings-connection-detail__section-title">${escapeHtml(t("settings.connections.edit"))}</div>
        <div class="settings-connection-detail__edit-grid">
          <label class="field">
            <span>${escapeHtml(t("html.settings.name"))}</span>
            <input class="input" name="label" autocomplete="off" value="${escapeHtml(system.label || "")}" />
          </label>
          <label class="field">
            <span>${escapeHtml(t("html.settings.type"))}</span>
            <input class="input" value="${escapeHtml(connectionRoleLabel(system))}" disabled />
          </label>
          <label class="field">
            <span>${escapeHtml(t("settings.connections.info.replaces"))}</span>
            ${connectionType === "external_vpn_module" && !system.replacement_target
              ? `<select class="input" name="replacement_target" required>
                  <option value="">—</option>
                  ${runtimeReplacementTargets().map(({ target }) =>
                    `<option value="${escapeHtml(target)}">${escapeHtml(replacementTargetLabel(target))}</option>`
                  ).join("")}
                </select>`
              : `<input class="input" value="${escapeHtml(replacementTargetLabel(system.replacement_target))}" disabled />`}
          </label>
          <label class="field">
            <span>${escapeHtml(t("settings.connections.location"))}</span>
            <select class="input" name="location">
              ${["docker", "host", "ip", "manual"].map((value) => `
                <option value="${escapeHtml(value)}"${String(system.location || "manual") === value ? " selected" : ""}>${escapeHtml(connectionLocationLabel(value))}</option>
              `).join("")}
            </select>
          </label>
          <label class="field">
            <span>${escapeHtml(t("html.settings.address"))}</span>
            <input class="input" name="address" autocomplete="off" value="${escapeHtml(system.address || "")}" />
          </label>
          ${showRuntime ? `
            <label class="field">
              <span>${escapeHtml(t("settings.connections.runtime_type"))}</span>
              <input class="input" name="runtime_type" autocomplete="off" value="${escapeHtml(system.runtime_type || "")}" />
            </label>
          ` : ""}
          ${displayOnly ? "" : `
          <label class="field">
            <span>${escapeHtml(t("settings.connections.integration_mode"))}</span>
            <select class="input" name="integration_mode" data-settings-connection-edit-integration>
              ${["api_push", "http_poll", "command_probe", "file_read"].map((value) => `
                <option value="${escapeHtml(value)}"${integrationMode === value ? " selected" : ""}>${escapeHtml(integrationModeLabel(value))}</option>
              `).join("")}
            </select>
          </label>
          <label class="field">
            <span>${escapeHtml(t("settings.connections.refresh_mode"))}</span>
            <select class="input" name="refresh_mode" data-settings-connection-edit-refresh${integrationMode === "api_push" ? " disabled" : ""}>
              ${["on_change", "manual", "interval"].map((value) => `
                <option value="${escapeHtml(value)}"${refreshMode === value ? " selected" : ""}${integrationMode !== "api_push" && value === "on_change" ? " disabled" : ""}>${escapeHtml(refreshModeLabel(value))}</option>
              `).join("")}
            </select>
          </label>
          ${showRuntime ? `
            <label class="field settings-connection-detail__wide">
              <span>${escapeHtml(t("settings.connections.endpoints"))}</span>
              <textarea class="input" name="endpoints" rows="3" spellcheck="false">${escapeHtml(endpoints)}</textarea>
            </label>
          ` : ""}
          <label class="field settings-connection-detail__wide">
            <span>${escapeHtml(t("settings.connections.collector_config"))}</span>
            <textarea class="input" name="collector_config" rows="6" spellcheck="false">${escapeHtml(collectorConfig)}</textarea>
          </label>
          `}
        </div>
        <div class="settings-connection-detail__edit-actions">
          <button class="btn btn--primary" type="submit">${escapeHtml(t("inventory.save"))}</button>
        </div>
      </form>
    `;
  }

  function queueDisplayWrite(save) {
    const update = trafficWrite.then(save);
    trafficWrite = update.catch(() => {});
    return update;
  }

  function saveTrafficPreference(subjectId, draft) {
    return queueDisplayWrite(async () => {
      const current = await fetchApiV2("/ui/settings/display", { cache: "no-store" });
      const preferences = current?.display_settings?.subject_traffic_preferences;
      if (!preferences || typeof preferences !== "object" || Array.isArray(preferences)) {
        throw new Error(t("settings.unsaved"));
      }
      const { base, selected } = draft;
      const samePair = (pair, other) => Array.isArray(pair) && pair.length === 2 && other.every(key => pair.includes(key));
      const changed = !samePair(base, selected);
      const latest = Object.hasOwn(preferences, subjectId) ? preferences[subjectId] : ["vpn_rx_bytes", "vpn_tx_bytes"];
      let display = current.display_settings;
      if (changed && !samePair(latest, selected)) {
        if (current.supports_traffic_pair_update !== true) throw new Error(t("settings.unsaved"));
        if (!samePair(latest, base)) throw new Error(t("settings.client_list.conflict"));
        const result = await fetchApiV2("/ui/settings/display", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ subject_traffic_preferences: [{ subject_id: subjectId, expected: base, selected }] }),
        }).catch((error) => {
          if (error.status === 409) throw new Error(t("settings.client_list.conflict"));
          throw error;
        });
        display = result?.display_settings;
        const saved = display?.subject_traffic_preferences;
        if (!saved || Array.isArray(saved) || !Object.hasOwn(saved, subjectId) || !samePair(saved[subjectId], selected)) {
          throw new Error(t("settings.unsaved"));
        }
      }
      const pending = trafficDrafts.get(subjectId);
      if (pending === draft) trafficDrafts.delete(subjectId);
      else if (pending && changed) pending.base = selected;
      return display;
    });
  }

  function renderSubscriptionMeta() {
    const meta = el("vpnSubscriptionMeta");
    if (!meta) return;

    const subscription = (settingsWorkspace && settingsWorkspace.subscription) || {};
    const statusLabels = {
      success: t("settings.subscription.status.success"),
      failed: t("settings.subscription.status.failed"),
      running: t("settings.subscription.status.running"),
      idle: t("settings.subscription.status.idle"),
      not_configured: t("settings.subscription.status.not_configured"),
    };
    const parts = [];
    if (subscription.status) parts.push(t("settings.subscription.meta.status", { status: statusLabels[String(subscription.status)] || subscription.status }));
    if (subscription.url_saved) parts.push(t("settings.subscription.meta.url_saved"));
    if (subscription.last_refresh_at) parts.push(t("settings.subscription.meta.updated", { time: formatTs(subscription.last_refresh_at) }));
    if (subscription.last_success_at) parts.push(t("settings.subscription.meta.success", { time: formatTs(subscription.last_success_at) }));
    if (subscription.error_message) parts.push(translateBackendMessage(subscription.error_message));
    meta.textContent = parts.join(" · ");
  }

  function renderVpnAutoExclusiveControls() {
    const root = el("vpnAutoExclusiveControls");
    const body = el("vpnAutoExclusiveBody");
    if (!root || !body) return;
    const selectedRef = String(el("vpnSubscriptionDeleteSource")?.value || vpnSubscriptionSources[0]?.source_ref || "");
    const selectedIndex = vpnSubscriptionSources.findIndex((item) => String(item?.source_ref || "") === selectedRef);
    const activeRef = String(settingsWorkspace?.subscription?.vpn_auto_exclusive?.source_ref || "");
    if (!selectedRef || selectedIndex < 0) {
      root.hidden = true;
      delete root.dataset.sourceRef;
      body.replaceChildren();
      return;
    }
    const activeIndex = vpnSubscriptionSources.findIndex((item) => String(item?.source_ref || "") === activeRef);
    const activeLabel = activeRef
      ? safeSubscriptionSourceLabel(vpnSubscriptionSources[activeIndex] || {}, activeIndex + 1)
      : "";
    const selectedLabel = safeSubscriptionSourceLabel(vpnSubscriptionSources[selectedIndex], selectedIndex + 1);
    const selectedIsActive = activeRef === selectedRef;
    root.hidden = false;
    root.dataset.sourceRef = selectedRef;
    body.innerHTML = `
      <div class="muted">${escapeHtml(selectedLabel)}</div>
      <label class="settings-provider-intent" title="${escapeHtml(t("settings.subscription.exclusive.tooltip"))}">
        <input type="checkbox" data-vpn-auto-exclusive${selectedIsActive ? " checked" : ""} aria-label="${escapeHtml(t("settings.subscription.exclusive.toggle"))}" />
        ${escapeHtml(t("settings.subscription.exclusive.toggle"))}
      </label>
      <div class="muted" data-vpn-auto-exclusive-status>${escapeHtml(activeRef
        ? t("settings.subscription.exclusive.active", { source: activeLabel })
        : t("settings.subscription.exclusive.inactive"))}</div>`;
  }

  async function runVpnAutoExclusiveToggle(toggle) {
    const root = el("vpnAutoExclusiveControls");
    const sourceRef = String(root?.dataset.sourceRef || "");
    if (!sourceRef) return;
    const enabled = Boolean(toggle?.checked);
    const currentRef = String(settingsWorkspace?.subscription?.vpn_auto_exclusive?.source_ref || "");
    if (!enabled && currentRef !== sourceRef) {
      renderVpnAutoExclusiveControls();
      return;
    }
    const status = el("vpnAutoExclusiveState");
    await window.FwrouterUIAction.runAction({
      id: "settings.subscription.vpn_auto_exclusive",
      button: toggle,
      scope: root,
      resultTarget: status,
      messageTarget: status,
      disable: [toggle, el("vpnSubscriptionDeleteSource")],
      pendingMessage: "status.applying",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: () => fetchApiV2(`/subscription/sources/${encodeURIComponent(sourceRef)}/vpn-auto-exclusive`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      }),
      job: (result) => result?.job?.job_id || result?.job_id,
      jobTimeoutMs: 600000,
      onProgress: (state) => state === "queued" ? "status.queued" : "status.applying",
      refresh: async () => {
        invalidateSettingsCaches(["workspace", "servers", "health"]);
        await reloadSubscriptionProjection();
        setText("vpnAutoExclusiveState", t("status.ok"));
      },
    }).catch(async (error) => {
      if (error?.settingsWorkspaceSuperseded !== true) {
        try { await reloadSubscriptionProjection(); } catch (_) { /* Keep the action error visible. */ }
      }
      setText("vpnAutoExclusiveState", t("status.error_prefix", { message: actionMessage(error) }));
    });
  }

  function renderProviderManagedControls() {
    const root = el("providerManagedControls");
    const body = el("providerManagedBody");
    if (!root || !body) return;
    if (body._providerEvidenceTimer !== undefined) {
      window.clearTimeout(body._providerEvidenceTimer);
      delete body._providerEvidenceTimer;
    }
    const provider = settingsWorkspace?.subscription?.provider_managed || {};
    const bindings = Array.isArray(provider.bindings) ? provider.bindings : [];
    const selectedRef = String(el("vpnSubscriptionDeleteSource")?.value || vpnSubscriptionSources[0]?.source_ref || "");
    const selectedIndex = vpnSubscriptionSources.findIndex((item) => String(item.source_ref) === selectedRef);
    const sourceLabel = safeSubscriptionSourceLabel(vpnSubscriptionSources[selectedIndex] || {}, selectedIndex + 1);
   const binding = bindings.find((item) => String(item?.source_ref || "") === selectedRef);
    if (root.dataset.sourceRef !== selectedRef) {
      setText("providerManagedState", "");
      delete root.dataset.resourceId;
      root._providerConfigurations = [];
    }
    if (!selectedRef || !vpnSubscriptionSources.some((item) => String(item.source_ref) === selectedRef)) {
      root.hidden = true;
      delete root.dataset.sourceRef;
      delete root.dataset.revision;
      body.replaceChildren();
      return;
    }
   const intentEnabled = binding?.enabled === true;
    root.hidden = false;
    root.dataset.sourceRef = selectedRef;
    root.dataset.revision = String(Number(binding?.binding_revision) > 0 ? Number(binding.binding_revision) : 0);
    body.innerHTML = `<div class="muted">${escapeHtml(sourceLabel)}</div><label class="settings-provider-intent"><input type="checkbox" data-provider-intent${intentEnabled ? " checked" : ""}/> ${escapeHtml(t("settings.provider.intent"))}</label>`;
   if (!intentEnabled) return;
    const automaticSwitchAllowed = binding?.allow_automatic_member_switch === true;
    body.innerHTML += `<label class="settings-provider-intent" title="${escapeHtml(t("settings.provider.allow_automatic_member_switch_hint"))}"><input type="checkbox" data-provider-auto-switch${automaticSwitchAllowed ? " checked" : ""}/> ${escapeHtml(t("settings.provider.allow_automatic_member_switch"))}</label>`;
    const providers = Array.isArray(provider.providers) ? provider.providers.filter((item) => item?.id) : [];
    const providerId = String(binding?.provider_id || provider.default_provider_id || "");
    if (providerId && !providers.some((item) => item.id === providerId)) {
      providers.unshift({ id: providerId, label: providerId });
    }
    const providerOptions = providers.map((item) =>
      `<option value="${escapeHtml(String(item.id))}"${item.id === providerId ? " selected" : ""}>${escapeHtml(String(item.label || item.id))}</option>`
    ).join("");
    const configured = binding?.configured === true;
    const resourceId = typeof binding?.resource_id === "number" ? binding.resource_id : NaN;
    const hasResource = Number.isInteger(resourceId) && resourceId > 0;
    const protocolList = Array.isArray(binding?.supported_protocols)
      ? binding.supported_protocols.map((value) => String(value || "").trim()).filter(Boolean) : [];
    const currentProtocol = String(binding?.protocol || "");
    const protocolOptions = protocolList.includes(currentProtocol) ? protocolList : [currentProtocol, ...protocolList].filter(Boolean);
    const evidence = binding?.provider_evidence || {};
    const configRows = Array.isArray(binding?.available_configs)
      ? binding.available_configs.filter((item) => Number.isInteger(item?.resource_id) && item.resource_id > 0) : [];
    const configOptions = configRows.map((item) => `<option value="${escapeHtml(String(item.resource_id))}"${String(item.resource_id) === String(binding?.resource_id ?? "") ? " selected" : ""}>${escapeHtml(String(item.label || item.resource_id))}</option>`).join("");
    const selectedConfig = hasResource ? resourceId : "";
    const details = `<div class="settings-provider-config">
        <label>${escapeHtml(t("settings.provider.provider"))}<select class="input" data-provider-id>${providerOptions}</select></label>
        <div class="settings-provider-key-row"><label>${escapeHtml(t("settings.provider.api_key"))}<input class="input" type="password" autocomplete="new-password" value="" data-provider-key placeholder="${escapeHtml(configured ? t("settings.provider.key_saved") : "")}"${configured ? " disabled" : ""} /></label>
        <label class="settings-provider-preference"><input type="checkbox" data-provider-replace-key/> ${escapeHtml(t("settings.provider.replace_key"))}</label></div>
        <label>${escapeHtml(t("settings.provider.resource_id"))}<input class="input" type="number" min="1" step="1" value="${escapeHtml(String(selectedConfig))}" data-provider-resource-id /></label>
        ${configRows.length > 1 ? `<label>${escapeHtml(t("settings.provider.discovered_config"))}<select class="input" data-provider-config-choice><option value="">${escapeHtml(t("settings.provider.choose_config"))}</option>${configOptions}</select></label>` : ""}
        <div class="settings-provider-toolbar"><button class="btn" type="button" data-provider-action="discover"${configured ? "" : " disabled"}>${escapeHtml(t("settings.provider.discover"))}</button><button class="btn" type="button" data-provider-action="save_config">${escapeHtml(t("settings.provider.save_config"))}</button></div>
      </div>`;
    const protocol = configured ? `<div class="settings-provider-protocol"><label>${escapeHtml(t("settings.provider.protocol"))}<select class="input" data-provider-protocol>${protocolOptions.map((value) => `<option value="${escapeHtml(value)}"${value === currentProtocol ? " selected" : ""}>${escapeHtml(t(`settings.provider.protocol_name.${value}`))}</option>`).join("")}</select></label><button class="btn" type="button" data-provider-action="protocol"${protocolOptions.length < 2 ? " disabled" : ""}>${escapeHtml(t("settings.provider.apply_protocol"))}</button></div>` : "";
    const apply = configured ? `<button class="btn" type="button" data-provider-action="enable"${hasResource ? "" : " disabled"}>${escapeHtml(t("settings.provider.apply"))}</button><button class="btn" type="button" data-provider-action="refresh"${hasResource ? "" : " disabled"}>${escapeHtml(t("settings.provider.refresh"))}</button>` : `<div class="muted">${escapeHtml(t("settings.provider.configure_first"))}</div>`;
    const unknownLabel = t("settings.provider.evidence.unknown");
    body.innerHTML += `<div class="settings-provider-toolbar"><span>${escapeHtml(t("settings.provider.configured"))}: ${escapeHtml(t(configured ? "settings.provider.configured_yes" : "settings.provider.configured_no"))}</span><span>${escapeHtml(t("settings.provider.status"))}: <span data-provider-evidence-status>${escapeHtml(unknownLabel)}</span></span></div>${details}${protocol}<div class="settings-provider-toolbar">${apply}</div>`;
    if (evidence.fresh !== true || !["up", "down", "unavailable"].includes(evidence.status)) return;
    const budget = evidence.valid_for_ms;
    if (!Number.isSafeInteger(budget) || budget <= 0 || budget > 0x7fffffff) return;
    // The local budget starts before the server assembled the response, so latency can only shorten it.
    const started = window.FwrouterUI?.settingsProviderEvidenceStart?.(evidence);
    const remaining = started + budget - window.performance?.now?.();
    if (!Number.isFinite(remaining) || remaining <= 0) return;
    const statusNode = body.querySelector("[data-provider-evidence-status]");
    if (!statusNode) return;
    statusNode.textContent = t(`settings.provider.evidence.${evidence.status}`);
    body._providerEvidenceTimer = window.setTimeout(() => {
      if (body.querySelector("[data-provider-evidence-status]") !== statusNode) return;
      delete body._providerEvidenceTimer;
      statusNode.textContent = unknownLabel;
    }, Math.ceil(remaining));
  }

  async function runProviderManagedAction(button) {
    const root = el("providerManagedControls");
    const action = String(button?.dataset.providerAction || "");
    const sourceRef = String(root?.dataset.sourceRef || "");
    if (action === "discover" || action === "save_config") return runProviderConfigurationAction(button, action);
    if (!sourceRef || !["enable", "refresh", "protocol"].includes(action)) return;
   const binding = settingsWorkspace?.subscription?.provider_managed?.bindings?.find((item) => item.source_ref === sourceRef);
    if (!binding?.enabled || !binding?.configured) return;
    const resourceId = typeof binding.resource_id === "number" ? binding.resource_id : NaN;
    if (["enable", "refresh"].includes(action) && (!Number.isInteger(resourceId) || resourceId <= 0)) return;
    const payload = { action };
    const expectedRevision = Number(root?.dataset.revision || 0);
    if (Number.isInteger(expectedRevision) && expectedRevision > 0) payload.expected_revision = expectedRevision;
    if (action === "protocol") payload.protocol = String(root.querySelector("[data-provider-protocol]")?.value || "");
    const status = el("providerManagedState");
    const controls = [...root.querySelectorAll("button, input, select"), el("vpnSubscriptionDeleteSource")].filter(Boolean);
    await window.FwrouterUIAction.runAction({
      id: `settings.provider.${action}`,
      button,
      scope: root,
      resultTarget: status,
      messageTarget: status,
      disable: controls,
      pendingMessage: action === "refresh" ? "status.refreshing" : "status.applying",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: () => fetchApiV2(`/subscription/sources/${encodeURIComponent(sourceRef)}/provider`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }),
      job: (result) => result?.job?.job_id || result?.job_id,
      onProgress: (state) => state === "queued" ? "status.queued" : "status.applying",
      refresh: async () => {
        invalidateSettingsCaches(["workspace", "health", "servers"]);
        await loadSettingsWorkspace();
        setText("providerManagedState", t("status.ok"));
      },
    }).catch(async (error) => {
      try { await reloadSubscriptionProjection(); } catch (_) { /* Keep the action error visible. */ }
      setText("providerManagedState", t("status.error_prefix", { message: actionMessage(error) }));
    });
  }

  async function runProviderConfigurationAction(button, action) {
    const root = el("providerManagedControls");
    const sourceRef = String(root?.dataset.sourceRef || "");
    if (!sourceRef || !settingsWorkspace?.subscription?.provider_managed?.bindings?.find((item) => item.source_ref === sourceRef)?.enabled) return;
    const binding = settingsWorkspace?.subscription?.provider_managed?.bindings?.find((item) => item.source_ref === sourceRef);
    if (action === "discover" && !binding?.configured) return;
    const payload = {};
    if (action === "save_config") {
      payload.provider_id = String(root.querySelector("[data-provider-id]")?.value || binding?.provider_id || "");
      if (!payload.provider_id) return;
      const key = String(root.querySelector("[data-provider-key]")?.value || "");
      const replaceKey = Boolean(root.querySelector("[data-provider-replace-key]")?.checked)
        || Boolean(binding?.provider_id && binding.provider_id !== payload.provider_id);
      if ((!binding?.configured || replaceKey) && !key) { setText("providerManagedState", t("settings.provider.key_required")); return; }
      if (!binding?.configured || replaceKey) payload.api_key = key;
      const chosen = root.querySelector("[data-provider-config-choice]")?.value;
      const resource = String(chosen || root.querySelector("[data-provider-resource-id]")?.value || "").trim();
      if (resource) {
        const id = Number(resource);
        if (!Number.isInteger(id) || id < 1) { setText("providerManagedState", t("settings.provider.invalid_resource_id")); return; }
        payload.resource_id = id;
      }
      if (chosen && !resource) { setText("providerManagedState", t("settings.provider.invalid_resource_id")); return; }
    }
    const status = el("providerManagedState");
    const controls = [...root.querySelectorAll("button, input, select"), el("vpnSubscriptionDeleteSource")].filter(Boolean);
    await window.FwrouterUIAction.runAction({
      id: `settings.provider.${action}`, button, scope: root, resultTarget: status, messageTarget: status, disable: controls,
      pendingMessage: action === "discover" ? "status.refreshing" : "status.applying", successMessage: null, failedMessage: "status.error_prefix",
      action: async () => {
        const response = await fetchApiV2(`/subscription/sources/${encodeURIComponent(sourceRef)}/provider/${action === "discover" ? "configs" : "configuration"}`, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
        });
        return response;
      },
      refresh: async () => {
        invalidateSettingsCaches(["workspace", "health", "servers"]);
        if (["save_config", "discover"].includes(action)) await reloadSubscriptionProjection();
        setText("providerManagedState", t("status.ok"));
      },
    }).catch((error) => setText("providerManagedState", t("status.error_prefix", { message: actionMessage(error) })));
  }

  async function runProviderIntentToggle(toggle) {
    const root = el("providerManagedControls");
    const sourceRef = String(root?.dataset.sourceRef || "");
    if (!sourceRef) return;
    const enabled = Boolean(toggle?.checked);
    const status = el("providerManagedState");
    const controls = [...root.querySelectorAll("button, input, select"), el("vpnSubscriptionDeleteSource")].filter(Boolean);
    await window.FwrouterUIAction.runAction({
      id: "settings.provider.intent", button: toggle, scope: root, resultTarget: status, messageTarget: status, disable: controls,
      pendingMessage: "status.applying", successMessage: null, failedMessage: "status.error_prefix",
      action: () => fetchApiV2(`/subscription/sources/${encodeURIComponent(sourceRef)}/provider/configuration`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled }),
      }),
      refresh: async () => {
        invalidateSettingsCaches(["workspace", "health", "servers"]);
        await reloadSubscriptionProjection();
        setText("providerManagedState", t(enabled ? "settings.provider.intent_enabled_pending" : "settings.provider.intent_disabled"));
      },
    }).catch(async (error) => {
      if (error?.settingsWorkspaceSuperseded !== true) {
        try { await reloadSubscriptionProjection(); } catch (_) { /* Keep the action error visible. */ }
      }
      setText("providerManagedState", t("status.error_prefix", { message: actionMessage(error) }));
    });
  }

  async function runProviderAutoSwitchToggle(toggle) {
    const root = el("providerManagedControls");
    const sourceRef = String(root?.dataset.sourceRef || "");
    if (!sourceRef) return;
    const enabled = Boolean(toggle?.checked);
    const status = el("providerManagedState");
    let saved = false;
    await window.FwrouterUIAction.runAction({
      id: "settings.provider.auto_switch",
      button: toggle,
      scope: root,
      resultTarget: status,
      messageTarget: status,
      disable: [toggle, el("vpnSubscriptionDeleteSource")].filter(Boolean),
      pendingMessage: "status.applying",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: () => fetchApiV2(`/subscription/sources/${encodeURIComponent(sourceRef)}/provider/configuration`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ allow_automatic_member_switch: enabled }),
      }),
      refresh: async () => {
        saved = true;
        settingsWorkspaceRevision += 1;
        await reloadSubscriptionProjection();
        setText("providerManagedState", t("status.ok"));
      },
    }).catch(async (error) => {
      if (!saved) {
        try { await reloadSubscriptionProjection(); } catch (_) { /* Keep the action error visible. */ }
      }
      setText("providerManagedState", t("status.error_prefix", { message: actionMessage(error) }));
    });
  }

  async function reloadSubscriptionProjection() {
    invalidateSettingsCaches(["workspace"]);
    const readWorkspace = () => window.FwrouterUI?.fetchSettingsWorkspace?.()
      ?? fetchApiV2("/ui/settings/workspace", { cache: "no-store" });
    let revision = settingsWorkspaceRevision;
    let response = await readWorkspace();
    if (revision !== settingsWorkspaceRevision) {
      revision = settingsWorkspaceRevision;
      response = await readWorkspace();
      if (revision !== settingsWorkspaceRevision) {
        const error = new Error(t("settings.subscription.outcome.unconfirmed"));
        error.settingsWorkspaceSuperseded = true;
        throw error;
      }
    }
    settingsWorkspace = response.workspace || {};
    const subscription = settingsWorkspace.subscription || {};
    vpnSubscriptionSavedOnServer = Boolean(subscription.url_saved || normalizeSubscriptionPayload(subscription));
    renderVpnSubscriptionDeleteSources(subscription);
    renderVpnAutoExclusiveControls();
    renderProviderManagedControls();
    renderSubscriptionMeta();
    syncVpnSubscriptionHint();
  }

  function subscriptionOperationErrorMessage(error, sourceLabel) {
    const details = error?.payload?.error && typeof error.payload.error === "object"
      ? error.payload.error : error?.payload;
    if (sourceLabel && details?.source?.deleted === true) {
      return t("settings.subscription.delete.partial", { source: sourceLabel });
    }
    const code = String(details?.code || details?.error_code || error?.code || "").trim();
    const localized = code ? t(`api_error.${code}`) : "";
    const reason = String(details?.message || details?.error_message || error?.message || "").trim();
    const message = localized && localized !== `api_error.${code}`
      ? localized : translateBackendMessage(reason) || actionMessage(error);
    return sourceLabel
      ? t("settings.subscription.operation.failure", { source: sourceLabel, reason: message })
      : t("status.error_prefix", { message });
  }

  function normalizeSubscriptionOperationResult(value) {
    const result = value && typeof value === "object" ? value : {};
    const subscription = result.subscription && typeof result.subscription === "object" ? result.subscription : {};
    const refresh = result.refresh && typeof result.refresh === "object"
      ? result.refresh
      : (subscription.refresh && typeof subscription.refresh === "object" ? subscription.refresh : {});
    const nestedBatch = refresh.batch && typeof refresh.batch === "object"
      ? refresh.batch
      : (result.batch && typeof result.batch === "object"
        ? result.batch
        : (subscription.batch && typeof subscription.batch === "object" ? subscription.batch : {}));
    const nestedError = [result.error, refresh.error, nestedBatch.error]
      .find((item) => item && typeof item === "object") || {};
    return {
      ...nestedBatch,
      ...result,
      source_outcomes: Array.isArray(result.source_outcomes)
        ? result.source_outcomes
        : (Array.isArray(refresh.source_outcomes) ? refresh.source_outcomes : []),
      outcome: result.outcome || refresh.outcome || nestedBatch.outcome || "",
      runtime_verified: result.runtime_verified ?? refresh.runtime_verified,
      intent_saved: result.intent_saved ?? refresh.intent_saved,
      last_good_retained: result.last_good_retained ?? refresh.last_good_retained,
      error_code: result.error_code || refresh.error_code || nestedBatch.error_code || nestedError.code,
      error_message: result.error_message || refresh.error_message || nestedBatch.error_message || nestedError.message,
    };
  }

  function subscriptionOutcomeMessage(result, sourceLabel, fallback) {
    const outcome = String(result?.outcome || "").toLowerCase();
    const reason = translateBackendMessage(String(result?.error_message || result?.message || ""))
      || t(`settings.subscription.outcome.${outcome || "failed"}`);
    if ([result?.intent_saved, result?.runtime_verified, result?.last_good_retained].some((value) => value !== undefined)) {
      const fact = (value, yesKey, noKey, unknownKey) => value === true ? t(yesKey) : value === false ? t(noKey) : t(unknownKey);
      return t("settings.subscription.operation.terminal_result", {
        source: sourceLabel,
        intent: fact(result.intent_saved, "settings.subscription.fact.saved", "settings.subscription.fact.not_saved", "settings.subscription.fact.unknown"),
        runtime: fact(result.runtime_verified, "settings.subscription.fact.verified", "settings.subscription.fact.not_verified", "settings.subscription.fact.unknown"),
        last_good: fact(result.last_good_retained, "settings.subscription.fact.retained", "settings.subscription.fact.not_confirmed", "settings.subscription.fact.unknown"),
        reason,
      });
    }
    if (["partial", "failed", "unconfirmed"].includes(outcome)) {
      return t("settings.subscription.operation.partial", { source: sourceLabel, reason });
    }
    return fallback;
  }

  function applyDisplaySettings() {
    const settings = (settingsWorkspace && settingsWorkspace.display_settings) || {};
    settingsHiddenSubjectIds = new Set(
      Array.isArray(settings.hidden_subject_ids)
        ? settings.hidden_subject_ids.map((item) => String(item || "").trim()).filter(Boolean)
        : []
    );
    settingsTrafficPreferences = normalizeTrafficPreferences(settings.subject_traffic_preferences);
    settingsSystemVisibility = systemVisibilityFromSettings(settings);
    if (settingsClientsTab === "connections") renderSettingsConnections();
  }

  function mountClientListSetting() {
    if (clientListSettingController || !window.FwrouterClientListSetting?.mount) return;
    clientListSettingController = window.FwrouterClientListSetting.mount({
      root: "settingsClientListSetting",
      credential: "settingsClientListCapability",
      unlock: "settingsClientListUnlock",
      lock: "settingsClientListLock",
      checkbox: "settingsClientListShowInactive",
      refresh: "settingsClientListRefresh",
      save: "settingsClientListSave",
      useServer: "settingsClientListUseServer",
      status: "settingsClientListStatus",
      current: "settingsClientListCurrent",
    }, {
      t,
      onSaved: async (resource) => {
        settingsWorkspace = settingsWorkspace || {};
        settingsWorkspace.display_settings = {
          ...(settingsWorkspace.display_settings || {}),
          show_inactive: resource.show_inactive,
        };
        document.dispatchEvent(new CustomEvent("fwrouter:display-settings-updated", {
          detail: { display_settings: settingsWorkspace.display_settings },
        }));
        invalidateSettingsCaches(["workspace", "inventory", "display"]);
        await loadSettingsWorkspace();
      },
    });
  }

  function syncSettingsClientTabs() {
    const tabSystems = {
      local_client: "lan",
      external_network_source: "external_network_source",
      external_client: "vless_client",
      service: "service",
      infrastructure: "router_core",
    };
    const counts = settingsWorkspace?.counts || {};
    const countForTab = (value) => {
      if (value === "local_client") return Number(counts.local_client ?? counts.lan_client ?? 0);
      if (value === "external_network_source") return Number(counts.external_network_source ?? 0);
      if (value === "external_client") return Number(counts.external_client ?? counts.vless_client ?? 0);
      if (value === "service") return Number(counts.service ?? Number(counts.docker_runtime ?? counts.docker ?? 0) + Number(counts.host_runtime ?? counts.host ?? 0));
      if (value === "infrastructure") return Number(counts.infrastructure ?? counts.router_core ?? 0);
      return Number(counts?.[value] || 0);
    };
    const optionalHasItems = (value) => countForTab(value) > 0;
    const domainTabVisible = (value) => {
      if (value === "service") {
        return systemVisible("docker", settingsWorkspace?.display_settings) || systemVisible("host", settingsWorkspace?.display_settings);
      }
      if (value === "infrastructure") {
        return systemVisible("router_core", settingsWorkspace?.display_settings) || systemVisible("infrastructure", settingsWorkspace?.display_settings);
      }
      return systemVisible(tabSystems[value] || value, settingsWorkspace?.display_settings);
    };
    const tabAvailable = (value) => (
      value === "local_client" || value === "external_client"
        ? domainTabVisible(value)
        : domainTabVisible(value) && optionalHasItems(value)
    );
    const visibleTabs = ["local_client", "external_client", "external_network_source", "service", "infrastructure"]
      .filter((value) => tabAvailable(value));
    if (!["all", "connections"].includes(settingsClientsTab) && !visibleTabs.includes(settingsClientsTab)) {
      settingsClientsTab = "all";
    }
    [["settingsClientsTabAll", "all"], ["settingsClientsTabLan", "local_client"], ["settingsClientsTabVless", "external_client"], ["settingsClientsTabExternalNetwork", "external_network_source"], ["settingsClientsTabDocker", "service"], ["settingsClientsTabHost", "infrastructure"], ["settingsClientsTabConnections", "connections"]]
      .forEach(([id, value]) => {
        const node = el(id);
        if (!node) return;
        node.hidden = !["all", "connections"].includes(value) && !tabAvailable(value);
        node.classList.toggle("is-active", settingsClientsTab === value);
      });
  }

  function renderSettingsClients() {
    const wrap = el("settingsClientsWrap");
    const meta = el("settingsClientsMeta");
    if (!wrap) return;
    syncSettingsExternalClientCreate();

    if (settingsClientsTab === "connections") {
      renderSettingsConnections();
      return;
    }

    const items = Array.isArray(settingsInventoryItems) ? settingsInventoryItems : [];
    const counts = settingsWorkspace?.counts || {};

    if (meta) {
      meta.textContent = renderSettingsCounts(counts);
    }

    if (!items.length) {
      wrap.innerHTML = `<div class="settings-events__empty muted">${escapeHtml(t("settings.clients.empty"))}</div>`;
      syncSettingsClientTabs();
      return;
    }

    wrap.innerHTML = renderSettingsClientsHtml(items, {
      hiddenSubjectIds: settingsHiddenSubjectIds,
      trafficPreferences: settingsTrafficPreferences,
      trafficDrafts,
    });
    trafficDrafts.forEach((_, id) => markSettingsRowDirty(id));

    syncSettingsClientTabs();
  }

  function getSettingsClientRow(subjectId) {
    return document.querySelector(`[data-settings-client-row="${CSS.escape(String(subjectId || ""))}"]`);
  }

  function closeSettingsModeDropdowns(exceptRoot) {
    document.querySelectorAll("#settings-top [data-settings-mode-root]").forEach((root) => {
      if (exceptRoot && root === exceptRoot) return;
      root.classList.remove("is-open", "is-drop-up");
      root.querySelector(".settings-level-select__trigger")?.setAttribute("aria-expanded", "false");
      const menu = root.querySelector(".settings-level-select__menu");
      if (menu) menu.hidden = true;
    });
  }

  function setSettingsModeValue(subjectId, mode) {
    const normalized = String(subjectId || "").trim();
    const nextMode = String(mode || "").trim().toLowerCase();
    if (!normalized || !nextMode) return;

    const root = document.querySelector(`[data-settings-mode-root="${CSS.escape(normalized)}"]`);
    const select = document.querySelector(`[data-settings-mode-for="${CSS.escape(normalized)}"]`);
    const label = document.querySelector(`[data-settings-mode-label="${CSS.escape(normalized)}"]`);
    if (select) {
      select.value = nextMode;
      if (nextMode === select.dataset.settingsModeOriginal) delete select.dataset.settingsModeDirty;
      else select.dataset.settingsModeDirty = "1";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    }
    if (label) label.textContent = select?.selectedOptions?.[0]?.textContent || modeLabel(nextMode);
    root?.querySelectorAll("[data-settings-mode-value]").forEach((option) => {
      const active = String(option.dataset.mode || "").toLowerCase() === nextMode;
      option.classList.toggle("is-active", active);
      option.setAttribute("aria-selected", active ? "true" : "false");
    });
  }

  function toggleSettingsModeDropdown(trigger) {
    const subjectId = String(trigger?.dataset.settingsModeTrigger || "").trim();
    if (!subjectId) return;
    const root = document.querySelector(`[data-settings-mode-root="${CSS.escape(subjectId)}"]`);
    if (!root) return;
    const menu = root.querySelector(".settings-level-select__menu");
    const open = !root.classList.contains("is-open");
    closeSettingsModeDropdowns(root);
    root.classList.toggle("is-open", open);
    root.classList.remove("is-drop-up");
    trigger.setAttribute("aria-expanded", open ? "true" : "false");
    if (menu) {
      menu.hidden = !open;
      if (open) {
        const rect = trigger.getBoundingClientRect();
        const menuHeight = Math.min(menu.scrollHeight || 240, 260);
        const below = window.innerHeight - rect.bottom;
        const above = rect.top;
        root.classList.toggle("is-drop-up", below < menuHeight + 12 && above > below);
      }
    }
  }

  function closeSettingsProxyTypeDropdown() {
    const root = el("settingsProxyTypeSelect");
    if (!root) return;
    root.classList.remove("is-open", "is-drop-up");
    el("settingsProxyTypeTrigger")?.setAttribute("aria-expanded", "false");
    const menu = el("settingsProxyTypeMenu");
    if (menu) menu.hidden = true;
  }

  function setSettingsProxyType(value) {
    const normalized = String(value || "http").trim().toLowerCase() === "socks5" ? "socks5" : "http";
    const labelText = normalized === "socks5" ? "SOCKS5" : "HTTP CONNECT";
    const input = el("settingsProxyType");
    const label = el("settingsProxyTypeLabel");
    if (input) input.value = normalized;
    if (label) label.textContent = labelText;
    document.querySelectorAll("#settingsProxyTypeMenu [data-proxy-type-value]").forEach((option) => {
      const active = String(option.dataset.proxyTypeValue || "").toLowerCase() === normalized;
      option.classList.toggle("is-active", active);
      option.setAttribute("aria-selected", active ? "true" : "false");
    });
  }

  function toggleSettingsProxyTypeDropdown() {
    const root = el("settingsProxyTypeSelect");
    const trigger = el("settingsProxyTypeTrigger");
    const menu = el("settingsProxyTypeMenu");
    if (!root || !trigger || !menu) return;
    const open = !root.classList.contains("is-open");
    closeSettingsModeDropdowns();
    root.classList.toggle("is-open", open);
    root.classList.remove("is-drop-up");
    trigger.setAttribute("aria-expanded", open ? "true" : "false");
    menu.hidden = !open;
    if (open) {
      const rect = trigger.getBoundingClientRect();
      const menuHeight = Math.min(menu.scrollHeight || 120, 180);
      const below = window.innerHeight - rect.bottom;
      const above = rect.top;
      root.classList.toggle("is-drop-up", below < menuHeight + 12 && above > below);
    }
  }

  function chooseSettingsMode(option) {
    const subjectId = String(option?.dataset.settingsModeValue || "").trim();
    const mode = String(option?.dataset.mode || "").trim().toLowerCase();
    const client = settingsInventoryItems.find(item => item.subject_id === subjectId);
    if (!client || !settingsModeOptions(client).includes(mode)) return;
    setSettingsModeValue(subjectId, mode);
    closeSettingsModeDropdowns();
    markSettingsClientsDirty();
  }

  function inventoryRolesForDomainTab(tab) {
    return ({
      all: ["all"],
      local_client: ["lan_client"],
      external_client: ["vless_client"],
      external_network_source: ["external_network_source"],
      service: ["docker_runtime", "host_runtime"],
      infrastructure: ["router_core"],
    }[tab] || ["all"]);
  }

  // Keep only unsent edits across this repaint. Never rebase an edit onto a
  // different LAN identity or a newer server value for that field.
  function settingsLanDrafts(nextItems) {
    const drafts = [];
    const wrap = el("settingsClientsWrap");
    if (!wrap || !settingsInventoryItems.length) return drafts;

    function uniqueClients(items) {
      const byId = new Map();
      for (const item of items) {
        const id = item.subject_id;
        byId.set(id, byId.has(id) ? null : item);
      }
      return byId;
    }

    const previous = uniqueClients(settingsInventoryItems);
    const incoming = uniqueClients(nextItems);
    for (const row of wrap.querySelectorAll("[data-settings-client-row]")) {
      const id = row.dataset.settingsClientRow;
      const old = previous.get(id);
      const next = incoming.get(id);
      if (!id || row.hidden
          || old?.supports_expected_alias !== true || next?.supports_expected_alias !== true
          || !subjectAliasPayload("", old) || !subjectAliasPayload("", next)
          || old.mac_address !== next.mac_address) continue;
      if (row.getAttribute("aria-busy") === "true") {
        // Visibility marks the whole row busy but submits none of its draft fields.
        const visibility = row.querySelector("button[data-settings-admin-visibility]");
        const save = row.querySelector("button[data-settings-save-item]");
        if (visibility?.dataset.settingsAdminVisibility !== id || visibility.disabled !== true
            || visibility.getAttribute("aria-busy") !== "true" || save?.dataset.settingsSaveItem !== id
            || save.disabled !== false || save.getAttribute("aria-busy") === "true") continue;
      }

      const input = row.querySelector("[data-settings-alias-for]");
      const select = row.querySelector("[data-settings-mode-for]");
      const draft = { id };
      if (input && !input.disabled && old.alias === next.alias
          && input.value.trim() !== (old.alias ?? "").trim()) {
        draft.alias = input.value;
      }
      const committed = old.committed_desired_mode;
      if (select && !select.disabled && select.dataset.settingsModeDirty === "1"
          && typeof committed === "string" && committed && committed === next.committed_desired_mode
          && select.dataset.settingsModeOriginal === committed.toLowerCase()
          && select.value !== select.dataset.settingsModeOriginal
          && settingsModeOptions(old).includes(select.value) && settingsModeOptions(next).includes(select.value)
          && select.selectedOptions[0]?.disabled === false) {
        draft.mode = select.value;
      }
      if (draft.alias !== undefined || draft.mode) drafts.push(draft);
    }
    return drafts;
  }

  function renderSettingsInventoryPayload(payload) {
    const items = Array.isArray(payload?.items) ? payload.items : [];
    const nextItems = items.filter((item) => settingsClientsTab === "all" || subjectDomainCategory(item) === settingsClientsTab);
    const drafts = settingsLanDrafts(nextItems);
    settingsInventoryItems = nextItems;
    renderSettingsClients();
    clearSettingsClientsDirty();
    for (const { id, alias, mode } of drafts) {
      const row = getSettingsClientRow(id);
      if (!row || row.hidden) continue;
      const input = row.querySelector("[data-settings-alias-for]");
      const select = row.querySelector("[data-settings-mode-for]");
      const restoreAlias = alias !== undefined && input && !input.disabled;
      const restoreMode = mode && select && !select.disabled
        && Array.from(select.options).some(option => option.value === mode && !option.disabled);
      if (restoreAlias) input.value = alias;
      if (restoreMode) setSettingsModeValue(id, mode);
      if (restoreAlias || restoreMode) markSettingsRowDirty(id);
    }
  }

  function mergeSettingsInventoryHealth(targetItems, sourceItems) {
    return window.FwrouterSettingsInventory?.mergeHealthItemsBySubjectId?.(targetItems, sourceItems) || false;
  }

  function updateSettingsInventoryHealthRows(items) {
    const renderer = window.FwrouterSettingsInventory;
    if (typeof renderer?.updateSettingsClientHealthRow !== "function") return;
    (Array.isArray(items) ? items : []).forEach((item) => {
      const id = String(item?.subject_id || "");
      if (!id) return;
      const row = document.querySelector(`[data-settings-client-row="${CSS.escape(id)}"]`);
      if (row) renderer.updateSettingsClientHealthRow(row, item);
    });
  }

  async function hydrateSettingsInventoryHealth(tab, roles, requestSeq, cacheEntry, lightPayload) {
    const hydrationKey = `${tab}:${requestSeq}`;
    const existing = settingsInventoryHydrations.get(tab);
    if (existing?.key === hydrationKey) return existing.promise;
    const hydrateSeq = ++settingsInventoryHydrationSeq;
    const task = (async () => {
      try {
        const responses = await Promise.all(roles.map((role) => dataStore
          ? dataStore.getSettingsInventory({ role, limit: 200, include_inactive: true, live_observations: true, force: true })
          : fetchApiV2(`/ui/settings/inventory?role=${encodeURIComponent(role)}&limit=200&include_inactive=true&live_observations=true`, { cache: "no-store" })));
        if (requestSeq !== settingsInventoryRequestSeq || settingsClientsTab !== tab || hydrateSeq !== settingsInventoryHydrationSeq) return;
        const fullItems = responses.flatMap((response) => Array.isArray(response?.items) ? response.items : []);
        mergeSettingsInventoryHealth(lightPayload.items, fullItems);
        let unavailable = false;
        (lightPayload.items || []).forEach((item) => {
          if (item?.health?.reason === "HEALTH_EVIDENCE_NOT_LOADED") {
            item.health = { ...item.health, reason: "HEALTH_EVIDENCE_UNAVAILABLE" };
            unavailable = true;
          }
        });
        if (cacheEntry.payload === lightPayload) {
          cacheEntry.payload = lightPayload;
          cacheEntry.loadedAt = cacheNow();
        }
        updateSettingsInventoryHealthRows(lightPayload.items);
        if (unavailable) setText("settingsClientsState", t("inventory.health.unavailable"));
      } catch (error) {
        if (requestSeq !== settingsInventoryRequestSeq || settingsClientsTab !== tab || hydrateSeq !== settingsInventoryHydrationSeq) return;
        (lightPayload.items || []).forEach((item) => {
          if (item?.health?.reason === "HEALTH_EVIDENCE_NOT_LOADED") {
            item.health = { ...item.health, reason: "HEALTH_EVIDENCE_UNAVAILABLE" };
          }
        });
        updateSettingsInventoryHealthRows(lightPayload.items);
        setText("settingsClientsState", t("inventory.health.unavailable"));
      } finally {
        if (settingsInventoryHydrations.get(tab)?.key === hydrationKey) settingsInventoryHydrations.delete(tab);
      }
    })();
    settingsInventoryHydrations.set(tab, { key: hydrationKey, promise: task });
    return task;
  }

  function syncSettingsExternalClientCreate() {
    const root = el("settingsExternalClientCreate");
    const headerButton = el("settingsExternalClientCreateHeader");
    const connectionButton = el("settingsConnectionsAddHeader");
    if (headerButton) headerButton.hidden = settingsClientsTab !== "external_client";
    if (connectionButton) connectionButton.hidden = settingsClientsTab !== "connections";
    if (!root) return;
    const visible = settingsClientsTab === "external_client";
    if (!visible) {
      const form = el("settingsExternalClientCreateForm");
      root.hidden = true;
      if (form) form.hidden = true;
      clearDynamicStatus("settingsExternalClientCreateState");
    }
  }

  function toggleSettingsExternalClientCreate(open) {
    if (settingsClientsTab !== "external_client") {
      settingsClientsTab = "external_client";
      syncSettingsClientTabs();
      renderSettingsClients();
    }
    const root = el("settingsExternalClientCreate");
    const form = el("settingsExternalClientCreateForm");
    if (!root || !form) return;
    const nextOpen = open === undefined ? (root.hidden || form.hidden) : Boolean(open);
    root.hidden = !nextOpen;
    form.hidden = !nextOpen;
    if (nextOpen) {
      clearDynamicStatus("settingsExternalClientCreateState");
      el("settingsExternalClientAlias")?.focus();
    }
  }

  function normalizeExternalClientLinkPart(value) {
    let text = String(value || "").trim();
    if (!text) return "";
    const hashIndex = text.lastIndexOf("#");
    if (hashIndex >= 0) text = text.slice(hashIndex + 1);
    text = text.replace(/^https?:\/\/[^/]+\/?/i, "");
    text = text.replace(/^s\//i, "");
    text = text.replace(/^\/+|\/+$/g, "");
    text = text.replace(/^s\//i, "");
    if (text.includes("/")) text = text.split("/").filter(Boolean).pop() || "";
    return text.trim();
  }

  function validExternalClientLinkPart(value) {
    return /^[A-Za-z0-9._-]{1,64}$/.test(String(value || ""));
  }

  async function createSettingsExternalClient(form) {
    const aliasInput = el("settingsExternalClientAlias");
    const emailInput = el("settingsExternalClientEmail");
    const submit = el("settingsExternalClientCreateSubmit");
    const toggle = el("settingsExternalClientCreateHeader");
    const alias = String(aliasInput?.value || "").trim();
    const linkPart = normalizeExternalClientLinkPart(emailInput?.value);

    if (!alias) {
      setText("settingsExternalClientCreateState", t("status.error_prefix", { message: t("settings.external_client.display_name_required") }));
      flashValidationTarget(aliasInput || el("settingsExternalClientCreateState"), "error");
      aliasInput?.focus();
      return;
    }
    if (!linkPart) {
      setText("settingsExternalClientCreateState", t("status.error_prefix", { message: t("settings.external_client.link_part_required") }));
      flashValidationTarget(emailInput || el("settingsExternalClientCreateState"), "error");
      emailInput?.focus();
      return;
    }
    if (!validExternalClientLinkPart(linkPart)) {
      setText("settingsExternalClientCreateState", t("status.error_prefix", { message: t("settings.external_client.link_part_invalid") }));
      flashValidationTarget(emailInput || el("settingsExternalClientCreateState"), "error");
      emailInput?.focus();
      return;
    }
    if (emailInput) emailInput.value = linkPart;

    await window.FwrouterUIAction.runAction({
      id: "settings.external_client.create",
      button: submit,
      scope: form,
      resultTarget: el("settingsExternalClientCreateState"),
      messageTarget: el("settingsExternalClientCreateState"),
      disable: [aliasInput, emailInput, submit, toggle],
      pendingMessage: "status.saving",
      successMessage: "settings.external_client.created",
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2("/xray/clients", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          alias,
          email: linkPart,
          requested_by: "ui",
        }),
      }),
      refresh: async () => {
        if (aliasInput) aliasInput.value = "";
        if (emailInput) emailInput.value = "";
        toggleSettingsExternalClientCreate(false);
        settingsClientsTab = "external_client";
        invalidateSettingsCaches(["workspace", "inventory", "display", "rules", "health"]);
        invalidateSettingsCaches(["workspace", "inventory", "rules", "health"]);
        await loadSettingsWorkspace();
        await loadSettingsInventory({ force: true, live_observations: true });
      },
    }).catch(() => {});
  }

  async function loadSettingsInventory(options) {
    const opts = options || {};
    syncSettingsClientTabs();
    const tab = settingsClientsTab;
    const cacheEntry = getInventoryCacheEntry(tab);
    // An aborted tab can still own an unsettled promise in both caches.
    const superseded = cacheEntry.promise && cacheEntry.sequence !== settingsInventoryRequestSeq;
    if (!opts.force && cacheEntry.payload) {
      renderSettingsInventoryPayload(cacheEntry.payload);
      if (cacheEntry.payload.items?.some((item) => item?.health?.reason === "HEALTH_EVIDENCE_NOT_LOADED")) {
        void hydrateSettingsInventoryHealth(tab, inventoryRolesForDomainTab(tab), settingsInventoryRequestSeq, cacheEntry, cacheEntry.payload);
      }
      clearDynamicStatus("settingsClientsState");
      if (cacheFresh(cacheEntry, READ_CACHE_TTL_MS.inventory)) return cacheEntry.payload;
      if (cacheEntry.promise && !superseded) return cacheEntry.promise;
      setText("settingsClientsState", t("status.refreshing"));
    }
    if (tab === "connections") {
      settingsInventoryItems = [];
      renderSettingsConnections();
      clearDynamicStatus("settingsClientsState");
      return;
    }
    if (!opts.force && cacheEntry.promise && !superseded) return cacheEntry.promise;
    const seq = ++settingsInventoryRequestSeq;
    cacheEntry.sequence = seq;
    if (settingsInventoryAbortController) {
      settingsInventoryAbortController.abort();
    }
    settingsInventoryAbortController = new AbortController();
    if (!cacheEntry.payload) setDynamicStatus("settingsClientsState", "status.loading");

    const request = (async () => {
      const roles = inventoryRolesForDomainTab(tab);
      const includeLiveObservations = opts.live_observations !== undefined
        ? Boolean(opts.live_observations)
        : Boolean(opts.force);
      const responses = await Promise.all(roles.map((roleParam) => (
        dataStore
          ? dataStore.getSettingsInventory({
            role: roleParam,
            limit: 200,
            include_inactive: true,
            live_observations: includeLiveObservations,
            force: Boolean(opts.force || superseded),
            signal: settingsInventoryAbortController.signal,
          })
          : fetchApiV2(
            `/ui/settings/inventory?role=${encodeURIComponent(roleParam)}&limit=200&include_inactive=true&live_observations=${includeLiveObservations ? "true" : "false"}`,
            { cache: "no-store", signal: settingsInventoryAbortController.signal }
          )
      )));
      if (seq !== settingsInventoryRequestSeq) return;
      if (responses.some((data) => !Array.isArray(data?.items) || data.complete === false)) {
        throw new Error(t("settings.inventory.invalid_snapshot"));
      }
      const payload = { items: responses.flatMap((data) => data.items) };
      const ids = new Set();
      for (const item of payload.items) {
        const id = item?.subject_id;
        if (typeof id !== "string" || !id.trim() || ids.has(id)) {
          throw new Error(t("settings.inventory.invalid_snapshot"));
        }
        ids.add(id);
      }
      setCachePayload(cacheEntry, payload);
      // Returning to a fresh cached tab does not advance the request sequence.
      if (settingsClientsTab !== tab) return payload;
      renderSettingsInventoryPayload(payload);
      clearDynamicStatus("settingsClientsState");
      if (!includeLiveObservations && payload.items.some((item) => item?.health?.reason === "HEALTH_EVIDENCE_NOT_LOADED")) {
        void hydrateSettingsInventoryHealth(tab, roles, seq, cacheEntry, payload);
      }
      return payload;
    })();
    const pending = request.catch((e) => {
      if (e?.name === "AbortError" || seq !== settingsInventoryRequestSeq) return;
      cacheEntry.payload = null;
      cacheEntry.loadedAt = 0;
      dataStore?.invalidate?.(["settingsInventory"]);
      if (settingsClientsTab !== tab) return;
      settingsInventoryItems = [];
      renderSettingsClients();
      setText("settingsClientsState", t("status.error_prefix", { message: actionMessage(e) }));
    }).finally(() => {
      if (cacheEntry.promise === pending) cacheEntry.promise = null;
      if (seq === settingsInventoryRequestSeq) settingsInventoryAbortController = null;
    });
    cacheEntry.promise = pending;
    return pending;
  }

  async function loadSettingsWorkspace() {
    try {
      const readWorkspace = () => dataStore
        ? dataStore.getSettingsWorkspace()
        : (window.FwrouterUI?.fetchSettingsWorkspace?.()
          ?? fetchApiV2("/ui/settings/workspace", { cache: "no-store" }));
      let revision = settingsWorkspaceRevision;
      let j = await readWorkspace();
      // Invalidating the cache does not cancel a read already in flight.
      if (revision !== settingsWorkspaceRevision) {
        revision = settingsWorkspaceRevision;
        j = await readWorkspace();
        if (revision !== settingsWorkspaceRevision) return;
      }
      settingsWorkspace = j.workspace || {};
      const subscription = settingsWorkspace.subscription || {};
      const backendUrl = normalizeSubscriptionPayload(subscription);
      const backendUrls = subscriptionMetadataUrls(subscription);
      const displayUrls = backendUrls.length
        ? backendUrls
        : [backendUrl || ""];

      vpnSubscriptionSavedOnServer = Boolean(subscription.url_saved || backendUrl);
      renderVpnSubscriptionDeleteSources(subscription);
      renderVpnAutoExclusiveControls();
      renderProviderManagedControls();
      if (el("vpnSubscriptionUrl")) {
        populateVpnSubscriptionFields(displayUrls);
      }

      syncVpnSubscriptionHint();
      renderSubscriptionMeta();
      applyDisplaySettings();
      loadSettingsInventory({ background: true }).catch(() => {});
      if (settingsTab === "controls") {
        await loadSettingsProxyServers();
      }
    } catch (e) {
      setText("settingsClientsState", t("status.error_prefix", { message: actionMessage(e) }));
    }
  }

  async function loadSettingsProxyServers(force) {
    if (settingsServers.length && !force) {
      renderProxyList();
      return;
    }

    try {
      const data = dataStore
        ? await dataStore.getServers({ force: Boolean(force) })
        : await fetchApiV2("/servers?inventory_state=active&limit=1000", { cache: "no-store" });
      settingsServers = Array.isArray(data.servers) ? data.servers : [];
      renderProxyList();
    } catch (_) {
      settingsServers = [];
      renderProxyList();
    }
  }

  function settingsHasPendingUi() {
    return Boolean(document.querySelector("#settings-top .is-pending-scope, #settings-top .is-pending"));
  }

  async function refreshSettingsOnReturn() {
    if (document.hidden || (document.documentElement.dataset.view || "") !== "settings") return;
    if (settingsAutoRefreshBusy || settingsHasPendingUi()) return;
    const now = Date.now();
    if (now - settingsAutoRefreshLastAt < AUTO_REFRESH_MIN_INTERVAL_MS) return;

    settingsAutoRefreshBusy = true;
    settingsAutoRefreshLastAt = now;
    try {
      await loadSettingsWorkspace();
      if (isJournalTab(settingsTab)) {
        await loadSettingsLogs({ source: settingsTab, silent: true });
      } else if (settingsTab === "rules") {
        await loadRules();
      } else if (settingsTab === "diagnostics") {
        await loadDiagnostics();
      } else if (settingsTab === "controls") {
        await loadSettingsProxyServers();
      }
    } finally {
      settingsAutoRefreshBusy = false;
    }
  }

  function bindSettingsRefreshOnReturn() {
    window.addEventListener("focus", refreshSettingsOnReturn);
    window.addEventListener("pageshow", refreshSettingsOnReturn);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) refreshSettingsOnReturn();
    });
  }

  function renderProxyList() {
    const wrap = el("settingsProxyList");
    if (!wrap) return;

    const custom = (settingsServers || []).filter((server) => String(server.kind || "") === "custom_https_proxy");
    if (!custom.length) {
      wrap.innerHTML = `<div class="settings-proxy-list__empty">${escapeHtml(t("settings.proxy.empty"))}</div>`;
      return;
    }

    wrap.innerHTML = custom.map((server) => {
      const proxy = server.custom_proxy || {};
      const meta = [
        proxy.proxy_type ? String(proxy.proxy_type).toUpperCase() : "",
        proxy.host,
        proxy.port,
        server.preferences?.vpn_auto ? t("settings.proxy.in_auto") : "",
      ].filter(Boolean).join(" · ");

      return `
        <div class="settings-proxy-item">
          <div class="settings-proxy-item__top">
            <div class="settings-proxy-item__name">${escapeHtml(server.server_name || server.server_id || t("settings.proxy.default_name"))}</div>
            <button class="btn btn--danger" type="button" data-settings-delete-proxy="${escapeHtml(String(server.server_id || ""))}">${escapeHtml(t("inventory.delete"))}</button>
          </div>
          <div class="settings-proxy-item__meta muted">${escapeHtml(meta || "—")}</div>
        </div>
      `;
    }).join("");
  }

  function syncSettingsTabs() {
    document.querySelectorAll("#settingsSourceTabs [data-log-source]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.logSource === settingsTab);
    });

    const eventsWrap = el("adminEventsList");
    const rulesPane = el("settingsRulesPane");
    const diagnosticsPane = el("settingsDiagnosticsPane");
    const controlsPane = el("settingsControlsPane");
    const logActions = el("settingsLogActions");
    const meta = el("settingsWorkspaceMeta");
    const summaryCard = document.querySelector("#settings-top .settings-summary-card");
    const journal = isJournalTab(settingsTab);

    if (eventsWrap) eventsWrap.hidden = !journal;
    if (rulesPane) rulesPane.hidden = settingsTab !== "rules";
    if (diagnosticsPane) diagnosticsPane.hidden = settingsTab !== "diagnostics";
    if (controlsPane) controlsPane.hidden = settingsTab !== "controls";
    if (logActions) logActions.hidden = !journal;
    if (summaryCard) summaryCard.hidden = settingsTab === "controls" || settingsTab === "diagnostics";

    if (meta) {
      if (journal) meta.textContent = t("settings.meta.journal", { category: categoryLabel(settingsTab) });
      else if (settingsTab === "rules") meta.textContent = t("settings.meta.rules");
      else if (settingsTab === "diagnostics") meta.textContent = t("settings.meta.diagnostics");
      else meta.textContent = t("settings.meta.controls");
    }

    if (settingsTab === "rules") {
      renderRulesContext(null);
      return;
    }

    if (settingsTab === "controls") {
      return;
    }

    if (settingsTab === "diagnostics") {
      return;
    }

    renderSelectedEventContext();

    syncLevelDropdown();
  }

  function applyEventFilters(items) {
    const query = String(searchQuery || "").trim().toLowerCase();
    const level = String(levelFilter || "").trim().toLowerCase();

    return (items || []).filter((item) => {
      if (level && String(item.level || "").toLowerCase() !== level) return false;

      if (!query) return true;

      const haystack = [
        item.ts,
        item.title,
        translateBackendMessage(item.message),
        item.actor,
        item.category,
        item.event_class,
        item.severity,
        item.entity_type,
        item.entity_id,
        item.subject_id,
        item.connection_id,
        item.job_id,
        item.apply_id,
        item.type,
      ].join("\n").toLowerCase();

      return haystack.includes(query);
    });
  }

  function renderEvents(items) {
    const wrap = el("adminEventsList");
    if (!wrap) return;

    const filtered = applyEventFilters(items);

    if (!Array.isArray(filtered) || !filtered.length) {
      const hasFilters = Boolean(String(searchQuery || "").trim() || String(levelFilter || "").trim());

      wrap.innerHTML = `
        <div class="settings-events__empty muted">
          ${escapeHtml(hasFilters ? t("settings.events.empty.filtered") : t("settings.events.empty.recent"))}
        </div>
      `;

      selectedEventIndex = -1;
      renderSelectedEventContext();
      return;
    }

    if (selectedEventIndex >= 0 && !filtered.includes(loadedEvents[selectedEventIndex])) {
      selectedEventIndex = getEventSourceIndex(filtered[0]);
    }

    if (selectedEventIndex < 0) {
      selectedEventIndex = getEventSourceIndex(filtered[0]);
    }

    wrap.innerHTML = renderEventsHtml(filtered, selectedEventIndex, getEventSourceIndex);

    syncSelectedEventRows();
    renderSelectedEventContext();
  }

  function normalizeSettingsEventsPayload(payload) {
    return {
      legacyItems: Boolean(payload?.legacyItems),
      audit: Array.isArray(payload?.audit) ? payload.audit : [],
      operational: Array.isArray(payload?.operational) ? payload.operational : [],
      diagnostic: Array.isArray(payload?.diagnostic) ? payload.diagnostic : [],
    };
  }

  function buildSettingsEventItems(payload, source) {
    const normalized = normalizeSettingsEventsPayload(payload);
    const auditItems = normalized.legacyItems ? normalized.audit : normalized.audit.map((event) => toTypedEvent(event, "audit"));
    const operationalItems = normalized.legacyItems ? normalized.operational : normalized.operational.map((event) => toTypedEvent(event, "operational"));
    const diagnosticItems = normalized.legacyItems ? normalized.diagnostic : normalized.diagnostic.map((event) => toTypedEvent(event, "diagnostic"));
    return [...auditItems, ...operationalItems, ...diagnosticItems]
      .filter((item) => matchesJournalTab(item, source))
      .sort((a, b) => (toUnixSeconds(b.ts) || 0) - (toUnixSeconds(a.ts) || 0))
      .map((item, index) => ({ ...item, source_index: index }));
  }

  function renderSettingsLogsPayload(payload, source) {
    loadedEvents = buildSettingsEventItems(payload, source);
    if (selectedEventIndex >= loadedEvents.length) {
      selectedEventIndex = -1;
    }
    renderEvents(loadedEvents);
    setText(
      "settingsWorkspaceMeta",
      t("settings.logs.meta", { category: categoryLabel(source), days: 30 })
    );
  }

  async function fetchSettingsEventsPayload() {
    try {
      if (!await apiPathSupported("/api/v2/events/recent")) throw new Error("typed events API unavailable");
      const [payload, auditPayload] = await Promise.all([
        fetchJson("/api/v2/events/recent?limit=300&view=summary", { cache: "no-store" }),
        fetchJson("/api/v2/events/recent?type=audit&limit=300&view=summary", { cache: "no-store" })
          .catch(() => ({ audit: [] })),
      ]);
      return mergeAuditEvents(payload, auditPayload);
    } catch (_) {
      const [operationalData, technicalData] = await Promise.all([
        fetchApiV2(`/logs/operational?limit=300&locale=${encodeURIComponent(window.FwrouterI18n?.locale?.() || "ru")}`, { cache: "no-store" }),
        fetchApiV2(`/logs/technical?limit=300&locale=${encodeURIComponent(window.FwrouterI18n?.locale?.() || "ru")}`, { cache: "no-store" }),
      ]);
      return {
        legacyItems: true,
        audit: [],
        operational: (Array.isArray(operationalData.events) ? operationalData.events : []).map(toLegacyEvent),
        diagnostic: (Array.isArray(technicalData.events) ? technicalData.events : []).map(toLegacyTechnicalEvent),
      };
    }
  }

  async function loadSettingsLogs(options) {
    const opts = options || {};
    const source = String(opts.source || settingsTab || "all");

    settingsTab = source;
    syncSettingsTabs();

    if (!isJournalTab(source)) {
      clearDynamicStatus("adminLogsState");
      return;
    }

    const cacheEntry = settingsReadCache.events;
    if (!opts.force && cacheEntry.payload) {
      renderSettingsLogsPayload(cacheEntry.payload, source);
      clearDynamicStatus("adminLogsState");
      if (cacheFresh(cacheEntry, READ_CACHE_TTL_MS.events)) return cacheEntry.payload;
      if (cacheEntry.promise) return cacheEntry.promise;
      setText("adminLogsState", t("status.refreshing"));
    } else if (!opts.silent) {
      setDynamicStatus("adminLogsState", "status.loading");
    }

    if (!opts.force && cacheEntry.promise) return cacheEntry.promise;

    try {
      cacheEntry.promise = fetchSettingsEventsPayload()
        .then((payload) => setCachePayload(cacheEntry, normalizeSettingsEventsPayload(payload)))
        .finally(() => {
          cacheEntry.promise = null;
        });
      const payload = await cacheEntry.promise;
      renderSettingsLogsPayload(payload, source);
      clearDynamicStatus("adminLogsState");
      return payload;
    } catch (e) {
      loadedEvents = [];
      selectedEventIndex = -1;
      renderEvents(loadedEvents);

      const wrap = el("adminEventsList");
      if (wrap) {
        wrap.innerHTML = `<div class="settings-events__empty">${escapeHtml(t("settings.logs.load_error", { message: actionMessage(e) }))}</div>`;
      }

      renderSelectedEventContext();
      setText("adminLogsState", t("status.error"));
    }
  }

  function renderRulesStatus(rules, policyPayload = {}) {
      const state = rules.state || {};
      const manual = rules.manual || {};
      const metadata = Array.isArray(rules.metadata) ? rules.metadata : [];
      const sources = rules.sources || {};
      const configured = sources.configured || {};
      const lastEffective = sources.last_effective || {};
      const effectiveMeta = metadata.find((item) => String(item.ruleset_type || item.ruleset_id || "") === "effective") || {};
      const bigVpnMeta = metadata.find((item) => String(item.ruleset_type || item.ruleset_id || "") === "big_vpn") || {};
      const effectiveCounts = effectiveMeta.metadata_json?.effective_counts || {};
      const sourceCounts = effectiveMeta.metadata_json?.source_counts || {};
      const configuredVpn = Array.isArray(configured.big_vpn) ? configured.big_vpn : [];
      const sourceLabel = configuredVpn.length ? t("settings.rules.source.vpn_list") : t("settings.rules.source.not_set");
      const apply = {
        pending: ["running", "pending", "applying"].includes(String(state.status || "").toLowerCase()),
        done: Boolean(state.last_apply_job_id || state.last_update_job_id),
        outcome: String(state.status || "").toLowerCase(),
        done_at: toUnixSeconds(state.last_success_at || state.updated_at),
      };

      const statusLabel = {
        success: t("settings.rules.status.success"),
        clean: t("settings.rules.status.clean"),
        idle: t("settings.rules.status.idle"),
        running: t("settings.rules.status.running"),
        pending: t("settings.rules.status.pending"),
        applying: t("settings.rules.status.applying"),
        failed: t("settings.rules.status.failed"),
        not_configured: t("settings.rules.status.not_configured"),
      }[String(state.status || "").toLowerCase()] || String(state.status || t("settings.rules.status.unknown"));
      const effectiveState = String(effectiveMeta.status || "").toLowerCase();
      const hasLastGood = Boolean(effectiveMeta.last_success_at)
        && effectiveState !== "not_configured";
      const runtimeRules = policyPayload?.rules?.rules || {};
      const runtimeReconcile = String(runtimeRules.reconcile?.state || "").toLowerCase();
      const activeStatus = hasLastGood
        ? (runtimeReconcile === "in_sync"
          ? t("settings.rules.active.applied")
          : t("settings.rules.active.unconfirmed"))
        : (Number(effectiveCounts.total || 0) > 0
          ? t("settings.rules.active.not_applied")
          : t("settings.rules.active.empty"));
      const latestAttemptStatus = statusLabel;
      const rulesErrorCode = String(state.error_code || "");
      const rulesErrorKey = `settings.rules.error.${rulesErrorCode}`;
      const safeApplyProblem = rulesErrorCode && t(rulesErrorKey) !== rulesErrorKey
        ? t(rulesErrorKey)
        : t("settings.rules.problem.apply_failed");
      const totalCount = Number(effectiveCounts.total || 0);
      const vpnCount = Number(effectiveCounts.vpn || sourceCounts.big_vpn || 0);
      const detailParts = [];
      const draftValidationMessage = rulesValidationMessage({ data: { rules: { manual } } });
      lastRulesValidationMessage = draftValidationMessage;

      if (totalCount) detailParts.push(t("settings.rules.detail.rule_count", { count: formatLocaleNumber(totalCount) }));
      else if (vpnCount) detailParts.push(t("settings.rules.detail.vpn_rule_count", { count: formatLocaleNumber(vpnCount) }));
      if (draftValidationMessage) detailParts.push(t("settings.rules.detail.validation_error", { message: draftValidationMessage }));
      else if (bigVpnMeta.last_error_message || state.error_message) detailParts.push(safeApplyProblem);
      if (!detailParts.length && lastEffective.fetch_summary && Object.keys(lastEffective.fetch_summary).length) {
        detailParts.push(t("settings.rules.detail.has_metadata"));
      }

      const detail = detailParts.join(" · ");

      const status = {
        state: {
          tag: sourceLabel,
          detail: detail || activeStatus,
          active_status: activeStatus,
          latest_attempt_status: latestAttemptStatus,
          problem: String(state.status || "").toLowerCase() === "failed"
            ? safeApplyProblem
            : (hasLastGood && runtimeReconcile !== "in_sync" ? t("settings.rules.problem.runtime_unconfirmed") : ""),
          action: String(state.status || "").toLowerCase() === "failed"
            ? t("settings.rules.action.review_and_apply")
            : (hasLastGood && runtimeReconcile !== "in_sync" ? t("settings.rules.action.verify_runtime") : ""),
          last_success_at: toUnixSeconds(state.last_success_at),
          last_good_at: toUnixSeconds(effectiveMeta.last_success_at),
        },
        apply,
      };

      if (settingsTab === "rules") {
        renderRulesContext(status);
      }

      lastRulesStatusPayload = status;
      return status;
  }

  function renderRulesPolicy(payload) {
    const wrap = el("rulesPolicyView");
    if (!wrap) return;
    const wasOpen = wrap.querySelector(".settings-policy-decisions")?.open;
    lastRulesPolicyPayload = payload || {};
    wrap.innerHTML = renderRoutingPolicyHtml(payload || {});
    if (wasOpen) restoreDisclosureOpen(wrap.querySelector(".settings-policy-decisions"));
  }

  async function loadRoutingPolicyProjection(rulesSummary) {
    let rulesState = {};
    let subjectsState = {};
    let routingState = {};
    let reconcileState = {};
    let deferredReconcile = null;
    try {
      const hasStateRules = await apiPathSupported("/api/v2/state/rules");
      const hasStateSubjects = await apiPathSupported("/api/v2/state/subjects");
      const hasStateRouting = await apiPathSupported("/api/v2/state/routing");
      const hasReconcile = await apiPathSupported("/api/v2/reconcile");
      if (!hasStateRules || !hasStateSubjects || !hasStateRouting || !hasReconcile) {
        throw new Error("typed state API unavailable");
      }
      [rulesState, subjectsState, routingState] = await Promise.all([
        fetchApiV2("/state/rules", { cache: "no-store" }),
        fetchApiV2("/state/subjects?limit=500", { cache: "no-store" }),
        fetchApiV2("/state/routing", { cache: "no-store" }),
      ]);
      deferredReconcile = fetchJson("/api/v2/reconcile", { cache: "no-store" });
      reconcileState = await Promise.race([
        deferredReconcile,
        new Promise((resolve) => window.setTimeout(() => resolve({}), 1200)),
      ]);
    } catch (_) {
      rulesState = {};
    }
    const payload = {
      rules: rulesState || {},
      rulesSummary: rulesSummary || {},
      subjects: subjectsState?.subjects || {},
      routing: routingState || {},
      reconcile: reconcileState || {},
    };
    if (deferredReconcile && !Object.keys(payload.reconcile || {}).length) {
      deferredReconcile.then((freshReconcile) => {
        if (!freshReconcile || settingsTab !== "rules") return;
        const nextPayload = { ...payload, reconcile: freshReconcile };
        const rulesCache = settingsReadCache.rules;
        if (rulesCache.payload?.policyPayload === payload) {
          rulesCache.payload = { ...rulesCache.payload, policyPayload: nextPayload };
          renderRulesPolicy(nextPayload);
        }
      }).catch(() => {});
    }
    return payload;
  }

  async function fetchDiagnosticsReport() {
    try {
      if (!await apiPathSupported("/api/v2/diagnose")) throw new Error("diagnose API unavailable");
      return await fetchJson("/api/v2/diagnose?view=summary", { cache: "no-store" });
    } catch (_) {
      return {
        status: "unknown",
        generated_at: null,
        sections: {},
        problems: [],
        unconfirmed: true,
      };
    }
  }

  async function loadDiagnostics(options) {
    const opts = options || {};
    const wrap = el("settingsDiagnosticsView");
    if (!wrap) return;
    const cacheEntry = settingsReadCache.diagnostics;
    if (!opts.force && cacheEntry.payload) {
      renderDiagnosticsView(wrap, cacheEntry.payload || {});
      clearDynamicStatus("adminLogsState");
      if (cacheFresh(cacheEntry, READ_CACHE_TTL_MS.diagnostics)) return cacheEntry.payload;
      if (cacheEntry.promise) return cacheEntry.promise;
      setText("adminLogsState", t("status.refreshing"));
    } else {
      setDynamicStatus("adminLogsState", "status.loading");
    }

    if (!opts.force && cacheEntry.promise) return cacheEntry.promise;

    cacheEntry.promise = fetchDiagnosticsReport()
      .then((report) => {
        setCachePayload(cacheEntry, report || {});
        renderDiagnosticsView(wrap, report || {});
        clearDynamicStatus("adminLogsState");
        return report;
      })
      .catch((e) => {
        wrap.innerHTML = `<div class="settings-events__empty muted">${escapeHtml(t("settings.logs.load_error", { message: actionMessage(e) }))}</div>`;
        setText("adminLogsState", t("status.error"));
        throw e;
      })
      .finally(() => {
        cacheEntry.promise = null;
      });
    try {
      return await cacheEntry.promise;
    } catch (e) {
      return null;
    }
  }

  async function loadFullDiagnostics() {
    const cache = fullDiagnosticsCache;
    if (cache.payload && Date.now() - cache.loadedAt < READ_CACHE_TTL_MS.diagnostics) return cache.payload;
    if (cache.promise) return cache.promise;
    cache.error = false;
    cache.promise = fetchJson("/api/v2/diagnose?view=full", { cache: "no-store" })
      .then((payload) => { cache.payload = payload || {}; cache.loadedAt = Date.now(); return cache.payload; })
      .catch(() => { cache.error = true; return null; })
      .finally(() => {
        cache.promise = null;
        const wrap = el("settingsDiagnosticsView");
        if (wrap && settingsReadCache.diagnostics.payload) {
          renderDiagnosticsView(wrap, settingsReadCache.diagnostics.payload, cache.payload, cache.error);
        }
      });
    return cache.promise;
  }

  function firstRulesValidationError(source) {
    const payload = source?.payload || source || {};
    const candidates = [
      payload?.error?.errors,
      payload?.data?.validation?.errors,
      payload?.data?.rules?.manual?.draft_validation?.errors,
      payload?.data?.job?.result?.validation?.errors,
      payload?.data?.job?.result?.mutation?.details?.validation?.errors,
      payload?.validation?.errors,
      payload?.rules?.manual?.draft_validation?.errors,
      payload?.manual?.draft_validation?.errors,
    ];

    for (const candidate of candidates) {
      if (Array.isArray(candidate) && candidate.length) return candidate[0];
    }

    return null;
  }

  function rulesValidationMessage(source) {
    const error = firstRulesValidationError(source);
    if (!error) return "";

    const line = Number(error.line || 0);
    const text = String(error.text || error.value || "").trim();
    const code = String(error.code || "").trim();
    const codeKey = `settings.rules.validation.code.${code}`;
    const codedMessage = code ? t(codeKey) : "";
    const message = codedMessage && codedMessage !== codeKey
      ? codedMessage
      : code
        ? t("settings.rules.validation.generic")
        : translateBackendMessage(error.message || "");

    if (line && text) return t("settings.rules.validation.line_text", { line, message, text });
    if (line) return t("settings.rules.validation.line", { line, message });
    if (text) return t("settings.rules.validation.text", { message, text });
    return message;
  }

  function rulesActionMessage(error) {
    return rulesValidationMessage(error) || lastRulesValidationMessage || actionMessage(error);
  }

  // Only fresh summaries and confirmed saves own the editor. Cached and
  // policy-only renders can update status but never write into the textarea.
  const rulesEditor = { base: null, issue: "", revision: 0, busy: "", reading: null };

  function manualSnapshot(rules) {
    const manual = rules?.manual;
    const validation = manual?.draft_validation;
    const status = rules?.state?.status;
    if (!["not_configured", "pending", "success", "failed", "idle", "clean", "active",
        "running", "queued", "applying"].includes(status) ||
        typeof manual?.draft_present !== "boolean" ||
        typeof manual.draft_version !== "string" || !/^[0-9a-f]{64}$/.test(manual.draft_version) ||
        (manual.draft_present ? typeof manual.draft_text !== "string" : manual.draft_text !== null) ||
        (manual.active_text !== null && typeof manual.active_text !== "string") ||
        typeof validation?.valid !== "boolean" || typeof validation.normalized_text !== "string" ||
        !Array.isArray(validation.errors) || validation.valid !== (validation.errors.length === 0) ||
        !Array.isArray(validation.rules) || Boolean(validation.rules.length) !== Boolean(validation.normalized_text) ||
        (!manual.draft_text && (!validation.valid || validation.normalized_text))) return null;
    return {
      version: manual.draft_version,
      present: manual.draft_present,
      text: manual.draft_present ? manual.draft_text : (manual.active_text ?? ""),
      active: manual.active_text ?? "",
      valid: validation.valid,
      normalized: validation.normalized_text,
      running: ["running", "queued", "applying"].includes(status),
    };
  }

  function sameManualSource(a, b) {
    return Boolean(a && b && a.version === b.version && a.present === b.present && a.text === b.text &&
      a.valid === b.valid && a.normalized === b.normalized);
  }

  function manualEdited() {
    rulesEditor.revision += 1;
    syncRulesEditor();
  }

  function manualDirty() {
    return rulesEditor.base
      ? el("rulesText").value !== rulesEditor.base.text
      : rulesEditor.revision > 0;
  }

  function syncRulesEditor() {
    if (!el("rulesText")) return;
    const { base, issue, busy, reading } = rulesEditor;
    const pending = Boolean(busy) || reading === settingsReadCache.rules;
    const blocked = pending || !base || Boolean(issue) || base.running;
    const dirty = manualDirty();
    el("rulesSave").disabled = blocked || (base.present && !dirty);
    el("rulesRefresh").disabled = blocked || !base.present || dirty || !base.valid;
    el("rulesReload").disabled = pending;
    el("rulesRefreshAll").disabled = pending || Boolean(base?.running) || issue === "running";
    const label = issue || (!base ? "unknown" : base.running ? "running" : dirty ? "dirty"
      : !base.present ? "absent" : !base.valid ? "invalid" : !base.text ? "empty"
      : !base.normalized ? "clear" : "draft");
    setText("rulesDraftInfo", t("settings.rules.editor." + label));
  }

  function observeManualRules(rules) {
    const next = manualSnapshot(rules);
    const input = el("rulesText");
    if (!next) rulesEditor.issue = "unknown";
    else if (!rulesEditor.issue || rulesEditor.issue === "running") {
      if (sameManualSource(rulesEditor.base, next)) {
        rulesEditor.base = next;
        // A fresh snapshot of the same draft clears the block when no job is running.
        if (rulesEditor.issue === "running" && !next.running) rulesEditor.issue = "";
      } else if (rulesEditor.base || manualDirty() || document.activeElement === input) {
        rulesEditor.issue = "conflict";
      } else {
        rulesEditor.base = next;
        input.value = next.text;
      }
    }
    syncRulesEditor();
  }

  function beginRulesAction(kind, button) {
    syncRulesEditor();
    if (el(button).disabled) return null;
    rulesEditor.busy = kind;
    syncRulesEditor();
    return { base: rulesEditor.base, revision: rulesEditor.revision, text: el("rulesText").value,
      cache: settingsReadCache.rules };
  }

  function finishRulesAction() {
    rulesEditor.busy = "";
    syncRulesEditor();
  }

  function editorUnchanged(start) {
    return start.cache === settingsReadCache.rules && start.revision === rulesEditor.revision &&
      start.text === el("rulesText").value;
  }

  async function reloadManualRules() {
    const start = beginRulesAction("reload", "rulesReload");
    if (!start) return;
    try {
      const result = await fetchApiV2("/rules/summary", { cache: "no-store" });
      const next = manualSnapshot(result.rules);
      if (!next) {
        rulesEditor.issue = "unknown";
        return;
      }
      if (!editorUnchanged(start)) return;
      if (manualDirty() && !window.confirm(t("settings.rules.editor.discard"))) return;
      if (!editorUnchanged(start)) return;
      invalidateSettingsCaches(["rules"]);
      const payload = rulesSummaryPayload(result.rules);
      setCachePayload(settingsReadCache.rules, payload);
      rulesEditor.base = next;
      rulesEditor.issue = "";
      el("rulesText").value = next.text;
      renderRulesPayload(payload);
      clearDynamicStatus("rulesState");
    } catch (_) {
      rulesEditor.issue = "unknown";
    } finally {
      finishRulesAction();
    }
  }

  async function checkManualSource(start) {
    let next;
    try {
      next = manualSnapshot((await fetchApiV2("/rules/summary", { cache: "no-store" })).rules);
    } catch (_) {
      next = null;
    }
    // Never rebase a reviewed edit onto the version returned by this preflight.
    if (!next) rulesEditor.issue = "unknown";
    else if (next.running) rulesEditor.issue = "running";
    else if (!sameManualSource(start.base, next)) rulesEditor.issue = "conflict";
    else if (editorUnchanged(start)) return;
    throw new Error(t("settings.rules.editor." + (rulesEditor.issue || "dirty")));
  }

  function requireRulesReadback(ok) {
    if (ok) return;
    rulesEditor.issue = "unverified";
    throw new Error(t("settings.rules.editor.unverified"));
  }

  function renderRulesPayload(payload) {
    const rules = payload?.rules || {};
    if (payload?.policyPayload) renderRulesPolicy(payload.policyPayload);
    renderRulesStatus(rules, payload?.policyPayload || {});
  }

  async function refreshRulesPolicyPayload(rules, cacheEntry) {
    try {
      const policyPayload = await loadRoutingPolicyProjection(rules || {});
      if (cacheEntry !== settingsReadCache.rules || rulesEditor.busy) return null;
      const payload = { rules: rules || {}, policyPayload };
      setCachePayload(cacheEntry, payload);
      if (settingsTab === "rules") {
        renderRulesPayload(payload);
        clearDynamicStatus("rulesState");
      }
      return payload;
    } catch (e) {
      if (cacheEntry === settingsReadCache.rules && settingsTab === "rules" && !rulesEditor.busy) {
        setText("rulesState", t("status.error_prefix", { message: rulesActionMessage(e) }));
      }
      return null;
    }
  }

  function scheduleRulesPolicyRefresh(rules, cacheEntry) {
    if (rulesPolicyRefreshTimer) {
      window.clearTimeout(rulesPolicyRefreshTimer);
      rulesPolicyRefreshTimer = null;
    }
    rulesPolicyRefreshTimer = window.setTimeout(() => {
      rulesPolicyRefreshTimer = null;
      if (settingsTab !== "rules") return;
      if (cacheEntry !== settingsReadCache.rules || rulesEditor.busy) return;
      if (cacheEntry.promise) return;
      cacheEntry.promise = refreshRulesPolicyPayload(rules, cacheEntry).finally(() => {
        cacheEntry.promise = null;
      });
    }, 4000);
  }

  function rulesPolicyDetailsLoaded() {
    const items = settingsReadCache.rules.payload?.policyPayload?.subjects?.items;
    return Array.isArray(items) && items.length > 0;
  }

  function ensureRulesPolicyDetailsLoaded() {
    if (settingsTab !== "rules" || rulesEditor.busy || rulesPolicyDetailsLoaded()) return;
    const cacheEntry = settingsReadCache.rules;
    if (cacheEntry.promise) return cacheEntry.promise;
    const rules = cacheEntry.payload?.rules;
    if (!rules) return loadRules({ force: true });
    setText("rulesState", t("status.refreshing"));
    cacheEntry.promise = refreshRulesPolicyPayload(rules, cacheEntry).finally(() => {
      cacheEntry.promise = null;
    });
    return cacheEntry.promise;
  }

  function rulesSummaryPayload(rules) {
    return {
      rules,
      policyPayload: { rulesSummary: rules, subjects: { items: [] }, routing: {}, reconcile: {} },
    };
  }

  async function fetchRulesPayload({ summaryOnly }) {
    const j = await fetchApiV2("/rules/summary", { cache: "no-store" });
    const rules = j.rules || {};
    if (summaryOnly) return rulesSummaryPayload(rules);
    const policyPayload = await loadRoutingPolicyProjection(rules);
    return { rules, policyPayload };
  }

  async function loadRules(options) {
    const opts = options || {};
    if (rulesEditor.busy && !opts.force) return null;
    // A forced read supersedes both pending summary and policy-only requests.
    if (opts.force) settingsReadCache.rules = { payload: null, loadedAt: 0, promise: null };
    const cacheEntry = settingsReadCache.rules;
    clearDynamicStatus("rulesState");

    if (cacheEntry.payload) {
      renderRulesPayload(cacheEntry.payload);
      if (cacheFresh(cacheEntry, READ_CACHE_TTL_MS.rules)) return cacheEntry.payload;
      setText("rulesState", t("status.refreshing"));
    }
    if (cacheEntry.promise) return cacheEntry.promise;

    const summaryOnly = !opts.force && !cacheEntry.payload;
    rulesEditor.reading = cacheEntry;
    syncRulesEditor();
    cacheEntry.promise = fetchRulesPayload({ summaryOnly })
      .then((payload) => {
        if (cacheEntry !== settingsReadCache.rules) return null;
        setCachePayload(cacheEntry, payload);
        if (!rulesEditor.busy || rulesEditor.busy === "full") observeManualRules(payload.rules);
        renderRulesPayload(payload);
        clearDynamicStatus("rulesState");
        return payload;
      })
      .catch((e) => {
        if (cacheEntry !== settingsReadCache.rules) return null;
        rulesEditor.issue = "unknown";
        setText("rulesState", t("status.error_prefix", { message: rulesActionMessage(e) }));
        return null;
      })
      .finally(() => {
        cacheEntry.promise = null;
        if (rulesEditor.reading === cacheEntry) {
          rulesEditor.reading = null;
          syncRulesEditor();
        }
      });
    return cacheEntry.promise;
  }

  async function loadRulesUpstreamStatus() {
    return loadRules({ force: true });
  }

  async function refreshRules() {
    const start = beginRulesAction("apply", "rulesRefresh");
    if (!start) return;
    if (!start.base.normalized && !window.confirm(t("settings.rules.editor.confirm"))) {
      finishRulesAction();
      return;
    }
    await window.FwrouterUIAction.runAction({
      id: "settings.rules.apply",
      button: el("rulesRefresh"),
      scope: el("settingsRulesActions"),
      resultTarget: el("rulesState"),
      messageTarget: el("rulesState"),
      disable: [el("rulesText"), el("rulesRefresh"), el("rulesSave")],
      pendingMessage: "status.applying",
      successMessage: "status.ok",
      failedMessage: "status.error_prefix",
      action: async () => {
        try {
          await checkManualSource(start);
          return await fetchApiV2("/rules/manual/apply", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              expected_draft_version: start.base.version,
              requested_by: "ui",
              run_now: true,
            }),
          });
        } catch (e) {
          e.message = rulesActionMessage(e);
          throw e;
        }
      },
      refresh: async (response) => {
        invalidateSettingsCaches(["rules", "health"]);
        const payload = await loadRules({ force: true });
        const next = manualSnapshot(payload?.rules);
        const state = payload?.rules?.state;
        requireRulesReadback(sameManualSource(start.base, next) && next.active === start.base.normalized &&
          state.status === "success" && response.job?.job_id && state.last_apply_job_id === response.job.job_id);
        rulesEditor.base = next;
      },
    }).catch(async (e) => {
      if (e.code === "RULES_DRAFT_CONFLICT") rulesEditor.issue = "conflict";
      if (!rulesEditor.issue) {
        const payload = await loadRulesUpstreamStatus();
        if (payload) observeManualRules(payload.rules);
        renderRulesStatus(e?.payload?.data?.rules || payload?.rules || {});
      }
      setText("rulesState", t("status.error_prefix", { message: rulesActionMessage(e) }));
    }).finally(finishRulesAction);
  }

  async function updateAllRules() {
    if (!beginRulesAction("full", "rulesRefreshAll")) return;
    await window.FwrouterUIAction.runAction({
      id: "settings.rules.full_update",
      button: el("rulesRefreshAll"),
      scope: el("settingsRulesActions"),
      resultTarget: el("rulesState"),
      messageTarget: el("rulesState"),
      disable: [el("rulesText"), el("rulesRefresh"), el("rulesRefreshAll"), el("rulesSave")],
      pendingMessage: "status.refreshing",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: async () => {
        try {
          return await fetchApiV2("/rules/full-update", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              requested_by: "ui",
              run_now: true,
            }),
          });
        } catch (e) {
          e.message = rulesActionMessage(e);
          throw e;
        }
      },
      refresh: async (j) => {
        const job = j?.job;
        const result = job?.result;
        invalidateSettingsCaches(["rules", "health", "inventory"]);
        const snapshot = await loadRules({ force: true });
        await loadSettingsWorkspace();

        const state = snapshot?.rules?.state;
        const verified = job?.status === "success" && typeof job.job_id === "string" && job.job_id.trim() &&
          result?.job_id === job.job_id && result.job_status === "success" && result.status === "success" &&
          !result.__truncated__ && state?.status === "success" && state.last_update_job_id === job.job_id;
        if (verified && result.changed === false && ["noop", "version_noop"].includes(result.stage)) {
          setText("rulesState", t("settings.rules.result.already_current"));
        } else if (verified && result.changed === true && result.stage === "commit") {
          setText("rulesState", t(result.reconcile_complete === true
            ? "settings.rules.result.updated" : "settings.rules.result.saved_unconfirmed"));
        } else {
          setText("rulesState", t("settings.rules.editor.unverified"));
        }
      },
    }).catch(async (e) => {
      await loadRulesUpstreamStatus();
      setText("rulesState", t("status.error_prefix", { message: rulesActionMessage(e) }));
    }).finally(finishRulesAction);
  }

  async function saveRules() {
    const start = beginRulesAction("save", "rulesSave");
    if (!start) return;

    async function confirmSave(response, valid) {
      clearDynamicStatus("rulesState");
      invalidateSettingsCaches(["rules", "health"]);
      const saved = manualSnapshot(response?.rules);
      const payload = await loadRulesUpstreamStatus();
      const next = manualSnapshot(payload?.rules);
      requireRulesReadback(saved?.present && saved.text === start.text && saved.valid === valid &&
        sameManualSource(saved, next));
      // Leave any newer input alone. Dirtiness is relative to what was saved.
      rulesEditor.base = next;
    }

    await window.FwrouterUIAction.runAction({
      id: "settings.rules.save",
      button: el("rulesSave"),
      scope: el("settingsRulesActions"),
      resultTarget: el("rulesState"),
      messageTarget: el("rulesState"),
      disable: [el("rulesText"), el("rulesSave")],
      pendingMessage: "status.saving",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: async () => {
        try {
          await checkManualSource(start);
          return await fetchApiV2("/rules/manual", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ text: start.text, expected_draft_version: start.base.version, requested_by: "ui" }),
          });
        } catch (e) {
          e.message = rulesActionMessage(e);
          throw e;
        }
      },
      refresh: async (response) => confirmSave(response, true),
    }).catch(async (e) => {
      if (e.code === "RULES_DRAFT_CONFLICT") rulesEditor.issue = "conflict";
      else if (e.code === "RULES_VALIDATION_FAILED") {
        // This API reports a saved, invalid draft as ok:false.
        try {
          await confirmSave(e.payload?.data, false);
        } catch (error) {
          setText("rulesState", t("status.error_prefix", { message: error.message }));
        }
      } else if (!rulesEditor.issue && editorUnchanged(start)) {
        // Only a confirmed lock refusal can clear on a fresh read of the same draft.
        const job = e.payload?.data?.active_job;
        const locked = e.payload?.ok === false && e.payload.error?.code === "JOB_CONFLICT" &&
          typeof job?.job_id === "string" && job.job_id.trim() !== "" && ["queued", "running"].includes(job.status);
        rulesEditor.issue = locked ? "running" : "unknown";
      }
    }).finally(finishRulesAction);
  }

  async function saveVpnSubscriptionUrl() {
    const input = el("vpnSubscriptionUrl");
    if (!input) return;

    const urls = collectVpnSubscriptionUrls();
    const url = urls[0] || "";

    if (!urls.length) {
      lastVpnSubscriptionBatchResult = null;
      setText("vpnSubscriptionState", t("settings.subscription.batch.empty"));
      syncVpnSubscriptionHint();
      return;
    }

    lastVpnSubscriptionBatchResult = null;
    renderVpnSubscriptionBatchResult();

    await window.FwrouterUIAction.runAction({
      id: "settings.subscription.save",
      button: el("vpnSubscriptionSave"),
      scope: el("vpnSubscriptionActions"),
      resultTarget: el("vpnSubscriptionState"),
      messageTarget: el("vpnSubscriptionState"),
      disable: [
        ...vpnSubscriptionUrlInputs(),
        ...Array.from(document.querySelectorAll("[data-vpn-subscription-remove]")),
        el("vpnSubscriptionAddUrl"),
        el("vpnSubscriptionDelete"),
        el("vpnSubscriptionDeleteSource"),
        el("vpnSubscriptionRefresh"),
        el("vpnSubscriptionSave"),
      ],
      pendingMessage: "status.saving",
      successMessage: null,
      failedMessage: { key: "status.error_prefix", params: { message: t("settings.subscription.batch.failed") } },
      action: async () => fetchApiV2("/subscription", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          urls,
        }),
      }),
      refresh: async (data) => {
        vpnSubscriptionSavedOnServer = Boolean(data?.subscription?.url_saved || url);
        lastVpnSubscriptionBatchResult = normalizeSubscriptionOperationResult(data);
        if (lastVpnSubscriptionBatchResult && Array.isArray(lastVpnSubscriptionBatchResult.items)) {
          lastVpnSubscriptionBatchResult.items = lastVpnSubscriptionBatchResult.items.map((item) => ({
            ...item,
            url_label: t("settings.subscription.batch.url_index", { index: item.url_index || "-" }),
          }));
        }
        const errorCount = Number(lastVpnSubscriptionBatchResult?.errors
          || (Array.isArray(lastVpnSubscriptionBatchResult?.items) ? lastVpnSubscriptionBatchResult.items.filter((item) => !item.ok).length : 0));
        const failedSource = lastVpnSubscriptionBatchResult?.source_outcomes?.find((item) => ["partial", "failed", "unconfirmed", "error"].includes(String(item?.outcome || "").toLowerCase()));
        setText("vpnSubscriptionState", failedSource
          ? subscriptionOutcomeMessage(lastVpnSubscriptionBatchResult, t("settings.subscription.all_sources"), t("settings.subscription.batch.partial", { count: 1 }))
          : errorCount > 0
            ? t("settings.subscription.batch.partial", { count: errorCount })
            : t("status.ready"));
        syncVpnSubscriptionHint();
        invalidateSettingsCaches(["workspace", "health", "servers"]);
        await loadSettingsWorkspace();
      },
    }).catch(async (error) => {
      const failureData = error?.payload?.data || error?.payload || {};
      const failedBatch = failureData?.batch;
      const failedPipeline = failureData?.refresh || failureData?.result;
      const normalizedFailure = normalizeSubscriptionOperationResult(failureData);
      const hasTypedOutcome = Boolean(normalizedFailure.outcome || normalizedFailure.source_outcomes.length
        || normalizedFailure.intent_saved !== undefined || normalizedFailure.runtime_verified !== undefined);
      if ((failedBatch && typeof failedBatch === "object") || (failedPipeline && typeof failedPipeline === "object") || hasTypedOutcome) {
        const base = normalizedFailure;
        const payloadBatch = failedBatch && typeof failedBatch === "object" ? failedBatch : {};
        const failedItems = Array.isArray(payloadBatch.items) ? payloadBatch.items : [];
        lastVpnSubscriptionBatchResult = {
          ...base,
          ...payloadBatch,
          ...(Array.isArray(payloadBatch.items) ? {
            items: failedItems.map((item, index) => ({
              ...item,
              url_label: t("settings.subscription.batch.url_index", {
                index: item?.url_index || index + 1,
              }),
            })),
          } : {}),
        };
        renderVpnSubscriptionBatchResult();
      }
      try { await reloadSubscriptionProjection(); } catch (_) { /* Keep the operation error visible. */ }
      const failedOutcome = normalizedFailure;
      setText("vpnSubscriptionState", subscriptionOutcomeMessage(failedOutcome, t("settings.subscription.all_sources"), subscriptionOperationErrorMessage(error)));
    });
  }

  async function refreshVpnSubscription() {
    const sourceRef = String(el("vpnSubscriptionDeleteSource")?.value || "").trim();
    const source = vpnSubscriptionSources.find((item) => String(item?.source_ref || "") === sourceRef);
    if (!sourceRef || !source) {
      setText("vpnSubscriptionState", t("settings.subscription.source_required"));
      return;
    }
    const safeLabel = safeSubscriptionSourceLabel(source, vpnSubscriptionSources.indexOf(source) + 1);
    const actionResult = await window.FwrouterUIAction.runAction({
      id: "settings.subscription.refresh",
      button: el("vpnSubscriptionRefresh"),
      scope: el("vpnSubscriptionActions"),
      resultTarget: el("vpnSubscriptionState"),
      messageTarget: el("vpnSubscriptionState"),
      disable: [el("vpnSubscriptionRefresh"), el("vpnSubscriptionDelete"), el("vpnSubscriptionDeleteSource"), el("vpnSubscriptionSave")],
      pendingMessage: "status.updating",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2(`/subscription/sources/${encodeURIComponent(sourceRef)}/refresh`, { method: "POST" }),
      job: (result) => result?.job?.job_id || result?.job_id,
      refresh: async (_response, job) => {
        lastVpnSubscriptionBatchResult = normalizeSubscriptionOperationResult(job?.result);
        renderVpnSubscriptionBatchResult();
        invalidateSettingsCaches(["workspace", "rules", "health", "servers"]);
        await loadSettingsWorkspace();
        const outcome = String(lastVpnSubscriptionBatchResult?.outcome || "").toLowerCase();
        const successFallback = outcome === "no_op"
          ? t("settings.subscription.outcome.no_op", { source: safeLabel })
          : t("settings.subscription.operation.refreshed", { source: safeLabel });
        setText("vpnSubscriptionState", subscriptionOutcomeMessage(lastVpnSubscriptionBatchResult, safeLabel, successFallback));
      },
    }).catch(async (error) => {
      if (error?.result && typeof error.result === "object") {
        lastVpnSubscriptionBatchResult = normalizeSubscriptionOperationResult(error.result);
        renderVpnSubscriptionBatchResult();
      }
      try { await reloadSubscriptionProjection(); } catch (_) { /* Keep the operation error visible. */ }
      const failed = error?.result?.source_outcomes?.find((item) => ["partial", "failed", "unconfirmed", "error"].includes(String(item?.outcome || "").toLowerCase()));
      setText("vpnSubscriptionState", subscriptionOutcomeMessage(
        failed ? { ...normalizeSubscriptionOperationResult(error?.result), error_message: failed.error_message || error?.result?.error_message } : normalizeSubscriptionOperationResult(error?.result),
        safeLabel,
        subscriptionOperationErrorMessage(error, safeLabel),
      ));
      return null;
    });
    return actionResult;
  }

  async function deleteVpnSubscriptionSource() {
    const sourceRef = String(el("vpnSubscriptionDeleteSource")?.value
      || vpnSubscriptionSources[0]?.source_ref || "").trim();
    if (!sourceRef) return;
    const source = vpnSubscriptionSources.find((item) => String(item?.source_ref || "") === sourceRef);
    const safeLabel = source
      ? safeSubscriptionSourceLabel(source, vpnSubscriptionSources.indexOf(source) + 1)
      : t("html.settings.saved_subscription_source");
    if (typeof window.confirm === "function" && !window.confirm(t("settings.subscription.delete.confirm", { source: safeLabel }))) return;
    const button = el("vpnSubscriptionDelete");
    await window.FwrouterUIAction.runAction({
      id: "settings.subscription.source.delete",
      button,
      scope: el("vpnSubscriptionActions"),
      resultTarget: el("vpnSubscriptionState"),
      messageTarget: el("vpnSubscriptionState"),
      disable: [button, el("vpnSubscriptionDeleteSource"), el("vpnSubscriptionSave"), el("vpnSubscriptionRefresh")],
      pendingMessage: "status.deleting",
      successMessage: "settings.subscription.delete.success",
      failedMessage: "status.error_prefix",
      action: async () => {
        const result = await fetchApiV2(`/subscription/sources/${encodeURIComponent(sourceRef)}`, { method: "DELETE" });
        if (result?.ok === false || result?.accepted === false) {
          const failure = result.error && typeof result.error === "object" ? result.error : result;
          const error = new Error(String(failure.error_message || failure.message || t("settings.subscription.batch.failed")));
          error.payload = failure;
          error.code = failure.error_code || failure.code;
          throw error;
        }
        return result;
      },
      job: (result) => result?.job?.job_id || result?.job_id,
      refresh: async () => {
        invalidateSettingsCaches(["workspace", "rules", "health", "servers"]);
        await loadSettingsWorkspace();
      },
    }).catch(async (error) => {
      try { await reloadSubscriptionProjection(); } catch (_) { /* Keep the operation error visible. */ }
      setText("vpnSubscriptionState", subscriptionOperationErrorMessage(error, safeLabel));
    });
  }

  function settingsProxyControls() {
    return [
      el("settingsProxyName"),
      el("settingsProxyTypeTrigger"),
      el("settingsProxyHost"),
      el("settingsProxyPort"),
      el("settingsProxyUsername"),
      el("settingsProxyPassword"),
      el("settingsProxyCreate"),
    ];
  }

  function settingsProxyScope() {
    return el("settingsProxyForm") || el("settingsProxyActions");
  }

  function settingsProxyRowFromButton(button) {
    const top = button?.parentElement || null;
    const row = top?.parentElement || null;
    return row?.classList?.contains("settings-proxy-item") ? row : null;
  }

  async function createSettingsProxy() {
    const proxyType = String(el("settingsProxyType")?.value || "http").trim();
    const payload = {
      server_name: String(el("settingsProxyName")?.value || "").trim(),
      proxy_type: proxyType,
      host: String(el("settingsProxyHost")?.value || "").trim(),
      port: Number(el("settingsProxyPort")?.value || 0),
      username: String(el("settingsProxyUsername")?.value || "").trim() || null,
      password: String(el("settingsProxyPassword")?.value || "").trim() || null,
      requested_by: "ui",
      tls: proxyType === "http",
      global_list: true,
      vpn_auto: true,
    };

    await window.FwrouterUIAction.runAction({
      id: "settings.proxy.create",
      button: el("settingsProxyCreate"),
      scope: settingsProxyScope(),
      resultTarget: el("settingsProxyState"),
      messageTarget: el("settingsProxyState"),
      disable: settingsProxyControls(),
      pendingMessage: "status.saving",
      successMessage: "status.ready",
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2("/servers/custom/proxy", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }),
      refresh: async () => {
        ["settingsProxyName", "settingsProxyHost", "settingsProxyPort", "settingsProxyUsername", "settingsProxyPassword"]
          .forEach((id) => {
            const node = el(id);
            if (node) node.value = "";
          });
        setSettingsProxyType("http");
        invalidateSettingsCaches(["workspace", "servers"]);
        await loadSettingsProxyServers(true);
      },
    }).catch(() => {});
  }

  async function deleteSettingsProxy(serverId, triggerNode) {
    const normalized = String(serverId || "").trim();
    if (!normalized) return;

    await window.FwrouterUIAction.runAction({
      id: "settings.proxy.delete",
      button: triggerNode,
      scope: settingsProxyRowFromButton(triggerNode) || el("settingsProxyList"),
      resultTarget: el("settingsProxyState"),
      messageTarget: el("settingsProxyState"),
      disable: [triggerNode],
      pendingMessage: "status.deleting",
      successMessage: "status.ready",
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2(`/servers/custom/proxy/${encodeURIComponent(normalized)}?requested_by=ui`, {
        method: "DELETE",
      }),
      refresh: async () => {
        invalidateSettingsCaches(["workspace", "servers"]);
        await loadSettingsProxyServers(true);
      },
    }).catch(() => {});
  }

  async function saveSettingsItem(subjectId, forcedMode, triggerNode) {
    const normalized = String(subjectId || "").trim();
    if (!normalized) return;

    const items = Array.isArray(settingsInventoryItems) ? settingsInventoryItems : [];
    const matches = items.filter((item) => String(item.subject_id || "") === normalized);
    const [client] = matches;
    if (!client) return;
    if (matches.length > 1 && matches.some(item => item.supports_expected_alias === true)) {
      setText("settingsClientsState", t("api_error.SUBJECT_ALIAS_UNSUPPORTED"));
      return;
    }

    const aliasInput = document.querySelector(`[data-settings-alias-for="${CSS.escape(normalized)}"]`);
    const modeSelect = document.querySelector(`[data-settings-mode-for="${CSS.escape(normalized)}"]`);
    const powerToggle = document.querySelector(`[data-settings-power-toggle="${CSS.escape(normalized)}"]`);
    const trafficChoiceButtons = Array.from(document.querySelectorAll(`[data-settings-traffic-choice="${CSS.escape(normalized)}"]`));
    const saveButton = document.querySelector(`[data-settings-save-item="${CSS.escape(normalized)}"]`);
    const quickButtons = Array.from(document.querySelectorAll(`[data-settings-quick-mode="${CSS.escape(normalized)}"]`));
    const alias = aliasInput ? String(aliasInput.value || "").trim() : "";
    const aliasDirty = aliasInput && alias !== String(client.alias ?? "").trim();
    const submittedValue = modeSelect?.value;
    const mode = String(forcedMode ?? submittedValue ?? "").trim().toLowerCase();
    const original = modeSelect?.dataset.settingsModeOriginal;
    const shouldWriteMode = (forcedMode !== undefined || modeSelect?.dataset.settingsModeDirty === "1") && mode !== original;
    if (shouldWriteMode && (!original || !settingsModeOptions(client).includes(mode))) return;
    const selectedTraffic = trafficDrafts.get(normalized);
    if (!aliasDirty && !shouldWriteMode && !selectedTraffic) return;
    if (selectedTraffic && selectedTraffic.selected.length !== 2) {
      setText("settingsClientsState", t("status.error_prefix", { message: t("settings.traffic.pick_two") }));
      return;
    }

    clearSettingsClientsDirty();
    const actionButton = triggerNode || saveButton || powerToggle || modeSelect || aliasInput;
    const row = getSettingsClientRow(normalized);
    const controls = [
      aliasInput,
      modeSelect,
      powerToggle,
      ...trafficChoiceButtons,
      saveButton,
      triggerNode,
      ...quickButtons,
    ];

    let modePending = false;
    await window.FwrouterUIAction.runAction({
      id: "settings.client.save",
      button: actionButton,
      scope: row || actionButton,
      resultTarget: el("settingsClientsState"),
      messageTarget: el("settingsClientsState"),
      disable: controls,
      pendingMessage: "status.saving",
      successMessage: "status.ok",
      failedMessage: "status.error_prefix",
      action: async () => {
        const actionAdapter = settingsClientActionAdapter(client);
        const guard = client.supports_expected_alias === true ? client : null;
        if (aliasDirty && !guard && actionAdapter?.action === "xray_client") {
          const clientId = String(client.client_id || client.client_uuid || "").trim();
          if (clientId) {
            await fetchApiV2(`/xray/clients/${encodeURIComponent(clientId)}`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                alias: alias || null,
                requested_by: "ui",
              }),
            });
          }
        } else if (aliasDirty) {
          const payload = subjectAliasPayload(alias, guard);
          if (!payload) throw new Error(t("api_error.SUBJECT_ALIAS_UNSUPPORTED"));
          const saved = await fetchApiV2(`/subjects/${encodeURIComponent(normalized)}/alias`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          if (guard) invalidateSettingsCaches(["inventory"]);
          if (guard ? !subjectAliasConfirmed(saved.subject, normalized, payload, guard)
              : saved.subject?.subject_id !== normalized || saved.subject.alias === undefined || (saved.subject.alias ?? "") !== alias) {
            throw new Error(t("state.apply_unconfirmed"));
          }
          client.alias = saved.subject.alias;
        }

        if (!shouldWriteMode) return { alias_only: true };
        modePending = true;
        return fetchApiV2(`/subjects/${encodeURIComponent(normalized)}/mode`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            mode,
            actor_scope: "admin",
            requested_by: "ui",
            run_now: false,
          }),
        });
      },
      job: (modeAction) => modeAction?.job?.job_id,
      onProgress: (status) => status === "queued" ? "status.queued" : "status.applying",
      refresh: async (action, job) => {
        modePending = false;
        const modeSaved = job?.job_id && job.status === "success" && job.job_id === action?.job?.job_id;
        if (modeSaved && modeSelect) {
          modeSelect.dataset.settingsModeOriginal = mode;
          if (modeSelect.value !== submittedValue && modeSelect.value !== mode) modeSelect.dataset.settingsModeDirty = "1";
          else delete modeSelect.dataset.settingsModeDirty;
        }
        let trafficError;
        if (selectedTraffic) {
          const displayRevision = settingsWorkspaceRevision;
          const displayWorkspace = settingsWorkspace;
          const displaySnapshot = displayWorkspace?.display_settings;
          const display = await saveTrafficPreference(normalized, selectedTraffic).catch((error) => {
            trafficError = error;
          });
          // A locale repaint rebuilds the hidden-ID set without replacing the accepted snapshot.
          if (display && displayRevision === settingsWorkspaceRevision
              && displayWorkspace === settingsWorkspace && displaySnapshot === settingsWorkspace?.display_settings) {
            settingsWorkspaceRevision += 1;
            settingsWorkspace = { ...settingsWorkspace, display_settings: display };
            applyDisplaySettings();
            document.dispatchEvent(new CustomEvent("fwrouter:display-settings-updated", {
              detail: { display_settings: display },
            }));
          }
        }
        // Keep the confirmed display while the replacement workspace is pending or unavailable.
        const workspace = settingsWorkspace;
        invalidateSettingsCaches(["workspace", "inventory", "display", "rules", "health"]);
        settingsWorkspace = workspace;
        const currentMode = document.querySelector(`[data-settings-mode-for="${CSS.escape(normalized)}"]`);
        if (!currentMode?.dataset.settingsModeDirty && (!trafficError || modeSaved)) {
          await loadSettingsWorkspace();
          clearSettingsClientsDirty();
        }
        if (trafficError) throw trafficError;

        const freshRow = getSettingsClientRow(normalized);
        const freshModeSelect = document.querySelector(`[data-settings-mode-for="${CSS.escape(normalized)}"]`);
        const freshSaveButton = document.querySelector(`[data-settings-save-item="${CSS.escape(normalized)}"]`);
        return { resultTarget: freshRow || freshSaveButton || freshModeSelect || actionButton };
      },
    }).catch((error) => {
      if (modePending && subjectModeRejected(error) && submittedValue === mode && modeSelect.value === mode
          && document.querySelector(`[data-settings-mode-for="${CSS.escape(normalized)}"]`) === modeSelect) {
        setSettingsModeValue(normalized, original);
      }
    });
  }

  async function deleteSettingsExternalClient(clientId, triggerNode) {
    const normalized = String(clientId || "").trim();
    if (!normalized) return;

    await window.FwrouterUIAction.runAction({
      id: "settings.external_client.delete",
      button: triggerNode,
      scope: getSettingsClientRow(normalized),
      resultTarget: el("settingsClientsState"),
      messageTarget: el("settingsClientsState"),
      disable: [triggerNode],
      pendingMessage: "status.deleting",
      successMessage: "status.ok",
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2(`/xray/clients/${encodeURIComponent(normalized)}`, {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ requested_by: "ui" }),
      }),
      refresh: async () => {
        invalidateSettingsCaches(["workspace", "inventory", "rules", "health"]);
        await loadSettingsWorkspace();
      },
    }).catch(() => {});
  }

  async function deleteSettingsExternalClientGroup(groupId, triggerNode) {
    const normalized = String(groupId || "").trim();
    if (!normalized) return;
    const group = (Array.isArray(settingsInventoryItems) ? settingsInventoryItems : [])
      .find((item) => String(item?.subject_id || "") === normalized);
    const deleteRef = String(group?.delete_ref || "").trim();
    if (!deleteRef.startsWith("subscription-account:")) {
      setText("settingsClientsState", t("status.error_prefix", { message: t("settings.external_client.delete_group_empty") }));
      return;
    }

    await window.FwrouterUIAction.runAction({
      id: "settings.external_client_group.delete",
      button: triggerNode,
      scope: getSettingsClientRow(normalized),
      resultTarget: el("settingsClientsState"),
      messageTarget: el("settingsClientsState"),
      disable: [triggerNode],
      pendingMessage: "status.deleting",
      successMessage: "status.ok",
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2(`/xray/subscription-profiles/${encodeURIComponent(deleteRef)}`, {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ requested_by: "ui" }),
      }),
      refresh: async () => {
        invalidateSettingsCaches(["workspace", "inventory", "rules", "health"]);
        await loadSettingsWorkspace();
      },
    }).catch(() => {});
  }

  async function deleteSettingsSystemSubject(subjectId, triggerNode) {
    const normalized = String(subjectId || "").trim();
    if (!normalized) return;

    await window.FwrouterUIAction.runAction({
      id: "settings.system_subject.delete",
      button: triggerNode,
      scope: getSettingsClientRow(normalized),
      resultTarget: el("settingsClientsState"),
      messageTarget: el("settingsClientsState"),
      disable: [triggerNode],
      pendingMessage: "status.deleting",
      successMessage: "status.ok",
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2(`/system-subjects/${encodeURIComponent(normalized)}?requested_by=ui`, {
        method: "DELETE",
      }),
      refresh: async () => {
        invalidateSettingsCaches(["workspace", "inventory", "health"]);
        await loadSettingsWorkspace();
      },
    }).catch(() => {});
  }

  function toggleSettingsTrafficChoice(button) {
    if (!button) return;
    const subjectId = String(button.dataset.settingsTrafficChoice || "").trim();
    if (!subjectId) return;

    const row = getSettingsClientRow(subjectId);
    const buttons = Array.from(row?.querySelectorAll(`[data-settings-traffic-choice="${CSS.escape(subjectId)}"]`) || []);
    const selected = buttons.filter((item) => item.classList.contains("is-selected"));
    const isSelected = button.classList.contains("is-selected");

    if (!isSelected && selected.length >= 2) {
      button.classList.add("is-rejected");
      window.setTimeout(() => button.classList.remove("is-rejected"), 220);
      setText("settingsClientsState", t("settings.traffic.max_two"));
      return;
    }

    button.classList.toggle("is-selected", !isSelected);
    button.setAttribute("aria-pressed", !isSelected ? "true" : "false");

    const nextSelected = buttons
      .filter((item) => item.classList.contains("is-selected"))
      .map((item) => String(item.dataset.metric || "").trim())
      .filter((metric) => TRAFFIC_METRIC_KEYS.includes(metric));
    const base = trafficDrafts.get(subjectId)?.base || selected.map(item => item.dataset.metric);
    trafficDrafts.set(subjectId, { base, selected: nextSelected });
    markSettingsRowDirty(subjectId);
    setText("settingsClientsState", nextSelected.length === 2 ? "" : t("settings.traffic.pick_two"));
  }

  function markSettingsClientsDirty() {
    const state = el("settingsClientsState");
    if (!state) return;
    state.textContent = t("settings.unsaved");
    state.classList.add("is-unsaved");
  }

  function markSettingsRowDirty(subjectId) {
    const normalized = String(subjectId || "").trim();
    if (!normalized) return;
    const row = getSettingsClientRow(normalized);
    row?.classList.add("is-local-dirty");
    row?.querySelector(`[data-settings-save-item="${CSS.escape(normalized)}"]`)?.classList.add("is-attention");
  }

  function clearSettingsClientsDirty() {
    el("settingsClientsState")?.classList.remove("is-unsaved");
  }

  function toggleSettingsPower(button) {
    const subjectId = button.dataset.settingsPowerToggle;
    const mode = button.dataset.enabled === "0" ? button.dataset.restoreMode : "disabled";
    // Keep power and ARIA at the last confirmed state until the normal inventory refresh.
    return saveSettingsItem(subjectId, mode, button);
  }

  async function toggleSettingsVisibility(button) {
    const subjectId = String(button.dataset.settingsAdminVisibility || "").trim();
    const systemId = slugifySystemId(button.dataset.settingsSystemToggle);
    if (!subjectId && !systemId) return;
    const visible = button.getAttribute("aria-pressed") === "false";
    const row = systemId ? getSettingsSystemRow(systemId) : getSettingsClientRow(subjectId);
    const selector = systemId
      ? `[data-settings-system-toggle="${CSS.escape(systemId)}"]`
      : `[data-settings-admin-visibility="${CSS.escape(subjectId)}"]`;
    const payload = systemId
      ? { system_visibility: [{ system_id: systemId, visible }] }
      : { hidden_subject_ids: [{ subject_id: subjectId, hidden: !visible }] };

    await window.FwrouterUIAction.runAction({
      id: systemId ? "settings.display.system_visibility" : "settings.display.subject_visibility",
      button,
      scope: row || button,
      resultTarget: el("settingsClientsState"),
      messageTarget: el("settingsClientsState"),
      disable: Array.from(document.querySelectorAll(selector)),
      pendingMessage: "status.saving",
      successMessage: systemId ? "status.ok" : null,
      failedMessage: "status.error_prefix",
      action: () => queueDisplayWrite(() => fetchApiV2("/ui/settings/display", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      })),
      refresh: (result) => {
        const display = result?.display_settings;
        if (systemId) {
          const systems = display?.system_visibility;
          if (Array.isArray(systems) || systems?.[systemId] !== visible) throw new Error(t("settings.unsaved"));
          settingsSystemVisibility[systemId] = visible;
          const currentRow = getSettingsSystemRow(systemId);
          currentRow?.classList.toggle("is-visible", visible);
          currentRow?.classList.toggle("is-hidden", !visible);
          syncSettingsClientTabs();
        } else {
          const hidden = display?.hidden_subject_ids;
          if (!Array.isArray(hidden) || !hidden.every(id => typeof id === "string") || hidden.includes(subjectId) === visible) {
            throw new Error(t("settings.unsaved"));
          }
          if (visible) settingsHiddenSubjectIds.delete(subjectId);
          else settingsHiddenSubjectIds.add(subjectId);
        }
        for (const control of document.querySelectorAll(selector)) {
          control.setAttribute("aria-pressed", String(visible));
          control.classList.toggle("is-shown", visible);
          control.classList.toggle("is-hidden", !visible);
          if (!systemId) control.textContent = t(visible ? "inventory.in_admin" : "inventory.hidden");
          else if (control.closest(".settings-connection-detail")) {
            control.textContent = t(visible ? "settings.connections.disable_display" : "settings.connections.enable_display");
          } else control.textContent = t(visible ? "settings.connections.show" : "settings.connections.hidden");
        }
        settingsWorkspaceRevision += 1;
        const workspace = settingsWorkspace;
        invalidateSettingsCaches(systemId ? ["workspace", "inventory", "display"] : ["workspace", "display"]);
        settingsWorkspace = { ...workspace, display_settings: display };
        document.dispatchEvent(new CustomEvent("fwrouter:display-settings-updated", {
          detail: { display_settings: display },
        }));
      },
    }).catch(() => {});
  }

  function getSettingsSystemRow(systemId) {
    const normalized = slugifySystemId(systemId);
    return normalized ? document.querySelector(`[data-settings-system-row="${CSS.escape(normalized)}"]`) : null;
  }

  function addSettingsExternalSystem() {
    openSettingsExternalSystemDialog();
  }

  function openSettingsExternalSystemDialog() {
    closeSettingsExternalSystemDialog();
    const dialog = document.createElement("div");
    dialog.className = "settings-connection-dialog";
    dialog.innerHTML = `
      <div class="settings-connection-dialog__backdrop" data-settings-connection-close></div>
      <form class="settings-connection-dialog__panel" data-settings-connection-form>
        <div class="settings-connection-dialog__head">
          <div>
            <h3>${escapeHtml(t("settings.connections.add"))}</h3>
          </div>
          <button class="settings-connection-dialog__close" type="button" data-settings-connection-close aria-label="${escapeHtml(t("settings.connections.close"))}">×</button>
        </div>
        <div class="settings-connection-dialog__grid">
          <label class="field settings-connection-dialog__wide">
            <span>${escapeHtml(t("html.settings.type"))}</span>
            <select
              class="input settings-connection-type-select"
              name="connection_type"
              data-settings-connection-type
              title="${escapeHtml(t("settings.connections.type_title"))}"
            >
              <option value="external_management">${escapeHtml(t("settings.connections.type_option.external_management"))}</option>
              <option value="external_vpn_module" selected>${escapeHtml(t("settings.connections.type_option.external_vpn_module"))}</option>
              <option value="display_only">${escapeHtml(t("settings.connections.type.display_only"))}</option>
              <option value="external_network_source">${escapeHtml(t("settings.connections.type_option.external_network_source"))}</option>
            </select>
            <small class="settings-connection-type-hint" data-settings-connection-type-hint></small>
          </label>
          <label class="field">
            <span>${escapeHtml(t("html.settings.name"))}</span>
            <input class="input" name="label" autocomplete="off" placeholder="${escapeHtml(t("settings.connections.name_placeholder"))}" required />
          </label>
          <label class="field">
            <span>${escapeHtml(t("settings.connections.location"))}</span>
            <select class="input" name="location">
              <option value="docker">Docker</option>
              <option value="host">Host</option>
              <option value="ip">IP / hostname</option>
              <option value="manual">Manual</option>
            </select>
          </label>
          <label class="field">
            <span>${escapeHtml(t("html.settings.address"))}</span>
            <input class="input" name="address" autocomplete="off" placeholder="${escapeHtml(t("settings.connections.address_placeholder"))}" />
          </label>
          <label class="field" data-settings-runtime-field>
            <span>${escapeHtml(t("settings.connections.runtime_type"))}</span>
            <input class="input" name="runtime_type" autocomplete="off" value="generic" placeholder="${escapeHtml(t("settings.connections.runtime_type_placeholder"))}" />
          </label>
          <label class="field" data-settings-replacement-field>
            <span>${escapeHtml(t("settings.connections.info.replaces"))}</span>
            <select class="input" name="replacement_target" title="${escapeHtml(t("settings.connections.replacement_title"))}">
              ${runtimeReplacementTargets().map((item) => `
                <option value="${escapeHtml(item.target)}" ${item.default ? "selected" : ""}>${escapeHtml(replacementTargetLabel(item.target))}</option>
              `).join("")}
            </select>
          </label>
          <label class="field settings-connection-dialog__wide" data-settings-endpoints-field>
            <span>${escapeHtml(t("settings.connections.endpoints"))}</span>
            <textarea class="input" name="endpoints" rows="4" spellcheck="false"></textarea>
          </label>
          <label class="field">
            <span>${escapeHtml(t("settings.connections.integration_mode"))}</span>
            <select class="input" name="integration_mode" data-settings-integration-mode title="${escapeHtml(t("settings.connections.integration_title"))}">
              <option value="api_push" selected>${escapeHtml(t("settings.connections.integration.api_push"))}</option>
              <option value="http_poll">${escapeHtml(t("settings.connections.integration.http_poll"))}</option>
              <option value="command_probe">${escapeHtml(t("settings.connections.integration.command_probe"))}</option>
              <option value="file_read">${escapeHtml(t("settings.connections.integration.file_read"))}</option>
            </select>
          </label>
          <label class="field">
            <span>${escapeHtml(t("settings.connections.refresh_mode"))}</span>
            <select class="input" name="refresh_mode" data-settings-refresh-mode title="${escapeHtml(t("settings.connections.refresh_title"))}">
              <option value="on_change" selected>${escapeHtml(t("settings.connections.refresh.on_change"))}</option>
              <option value="manual">${escapeHtml(t("settings.connections.refresh.manual"))}</option>
              <option value="interval">${escapeHtml(t("settings.connections.refresh.interval"))}</option>
            </select>
          </label>
          <label class="field settings-connection-dialog__wide" data-settings-collector-field>
            <span>${escapeHtml(t("settings.connections.collector_config"))}</span>
            <textarea class="input" name="collector_config" rows="7" spellcheck="false"></textarea>
            <small class="settings-connection-type-hint" data-settings-collector-hint></small>
          </label>
        </div>
        <div class="settings-connection-dialog__actions">
          <button class="btn btn--secondary" type="button" data-settings-connection-close>${escapeHtml(t("settings.connections.cancel"))}</button>
          <button class="btn btn--primary" type="submit">${escapeHtml(t("settings.connections.add"))}</button>
        </div>
      </form>
    `;
    document.body.appendChild(dialog);
    syncSettingsConnectionDialog(dialog);
    dialog.querySelector("[name='label']")?.focus();
  }

  function closeSettingsExternalSystemDialog() {
    document.querySelector(".settings-connection-dialog")?.remove();
  }

  function syncSettingsConnectionDialog(dialog) {
    const root = dialog || document.querySelector(".settings-connection-dialog");
    if (!root) return;
    const connectionType = String(root.querySelector("[name='connection_type']")?.value || "external_vpn_module");
    const hint = root.querySelector("[data-settings-connection-type-hint]");
    const target = root.querySelector("[name='replacement_target']")?.value;
    const role = runtimeReplacementTargets().find((item) => item.target === target)?.role;
    if (hint) hint.textContent = externalConnectionTypeHint(connectionType, role);
    const runtimeField = root.querySelector("[data-settings-runtime-field]");
    const replacementField = root.querySelector("[data-settings-replacement-field]");
    const endpointsField = root.querySelector("[data-settings-endpoints-field]");
    const endpointsInput = root.querySelector("[name='endpoints']");
    const integrationMode = String(root.querySelector("[name='integration_mode']")?.value || "api_push");
    const refreshModeInput = root.querySelector("[name='refresh_mode']");
    const collectorInput = root.querySelector("[name='collector_config']");
    const collectorHint = root.querySelector("[data-settings-collector-hint]");
    const displayOnly = connectionType === "display_only";
    const showRuntime = !displayOnly && connectionType !== "external_management";
    for (const control of [root.querySelector("[name='integration_mode']"), refreshModeInput, collectorInput]) {
      if (!control) continue;
      control.disabled = displayOnly;
      const field = control.closest("label");
      if (field) field.hidden = displayOnly;
    }
    if (runtimeField) runtimeField.hidden = !showRuntime;
    if (replacementField) replacementField.hidden = connectionType !== "external_vpn_module";
    if (endpointsField) endpointsField.hidden = !showRuntime;
    if (endpointsInput && !endpointsInput.dataset.userEdited) {
      endpointsInput.value = externalConnectionEndpointPlaceholder(connectionType, role);
    }
    if (refreshModeInput && integrationMode === "api_push") {
      refreshModeInput.value = "on_change";
    } else if (refreshModeInput && refreshModeInput.value === "on_change") {
      refreshModeInput.value = "manual";
    }
    if (collectorInput && !collectorInput.dataset.userEdited) {
      collectorInput.value = externalCollectorPlaceholder(integrationMode, refreshModeInput?.value || "manual");
    }
    if (collectorHint) {
      collectorHint.textContent = externalCollectorHint(integrationMode);
    }
  }

  function buildSettingsExternalConnectionPayload(form) {
    const formData = new FormData(form);
    const connectionType = String(formData.get("connection_type") || "external_vpn_module");
    const label = String(formData.get("label") || "").trim();
    if (!label) return null;
    const rawLocation = String(formData.get("location") || "manual").trim().toLowerCase();
    const location = ["docker", "host", "ip", "manual"].includes(rawLocation) ? rawLocation : "manual";
    const address = String(formData.get("address") || "").trim();
    if (connectionType === "display_only") {
      return { label, connection_type: connectionType, location, address };
    }
    const runtimeType = connectionType === "external_management"
      ? ""
      : String(formData.get("runtime_type") || "generic").trim();
    const rawReplacementTarget = String(formData.get("replacement_target") || "").trim().toLowerCase();
    const replacementTarget = connectionType === "external_vpn_module" ? rawReplacementTarget : "";
    const replacement = runtimeReplacementTargets().find((item) => item.target === replacementTarget);
    if (connectionType === "external_vpn_module" && !replacement) {
      throw new Error(t("settings.connections.target_unavailable"));
    }
    const endpoints = connectionType === "external_management"
      ? {}
      : parseKeyValueList(String(formData.get("endpoints") || ""));
    const integrationMode = normalizeIntegrationMode(formData.get("integration_mode"));
    const refreshMode = normalizeRefreshMode(formData.get("refresh_mode"), integrationMode);
    const collectorConfig = parseCollectorConfig(String(formData.get("collector_config") || ""), integrationMode, refreshMode);
    const capabilities = inferExternalConnectionCapabilities(connectionType, endpoints);
    return {
      label,
      connection_type: connectionType,
      location,
      address,
      runtime_type: runtimeType,
      replacement_target: replacementTarget,
      endpoints,
      capabilities,
      integration_mode: integrationMode,
      refresh_mode: refreshMode,
      collector_config: collectorConfig,
      description: externalConnectionRoleDescription(connectionType, replacement?.role),
    };
  }

  function settingsFormControls(form) {
    return Array.from(form?.querySelectorAll("input, select, textarea, button") || []);
  }

  async function submitSettingsExternalSystem(form) {
    let payload;
    try {
      payload = buildSettingsExternalConnectionPayload(form);
    } catch (e) {
      setText("settingsClientsState", t("status.error_prefix", { message: actionMessage(e) }));
      flashValidationTarget(el("settingsClientsState"), "error");
      return;
    }
    if (!payload) return;
    const submit = form.querySelector("[type='submit']");
    await window.FwrouterUIAction.runAction({
      id: "settings.external_connection.create",
      button: submit,
      scope: form,
      resultTarget: el("settingsClientsState"),
      messageTarget: el("settingsClientsState"),
      disable: settingsFormControls(form),
      pendingMessage: "status.saving",
      successMessage: "status.ok",
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2("/ui/external-connections", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }),
      refresh: async (response) => {
        settingsWorkspace = settingsWorkspace || {};
        settingsWorkspace.display_settings = response.display_settings || settingsWorkspace.display_settings || {};
        settingsSystemVisibility = { ...(settingsWorkspace.display_settings.system_visibility || {}) };
        renderSettingsConnections();
        closeSettingsExternalSystemDialog();
        invalidateSettingsCaches(["workspace", "inventory", "display", "health"]);
        await loadSettingsWorkspace();
        settingsClientsTab = "connections";
        renderSettingsConnections();
      },
    }).catch(() => {});
  }

  function buildSettingsConnectionPatchPayload(form) {
    const formData = new FormData(form);
    const connectionType = String(form.dataset.settingsConnectionEditType || "external_management");
    if (connectionType === "display_only") {
      return {
        label: String(formData.get("label") || "").trim(),
        location: String(formData.get("location") || "manual").trim().toLowerCase(),
        address: String(formData.get("address") || "").trim(),
      };
    }
    const integrationMode = normalizeIntegrationMode(formData.get("integration_mode"));
    const refreshMode = normalizeRefreshMode(formData.get("refresh_mode"), integrationMode);
    const endpoints = connectionType === "external_management"
      ? {}
      : parseKeyValueList(String(formData.get("endpoints") || ""));
    const assignment = {};
    if (connectionType === "external_vpn_module" && formData.has("replacement_target")) {
      const target = String(formData.get("replacement_target") || "").trim().toLowerCase();
      if (!runtimeReplacementTargets().some((item) => item.target === target)) {
        throw new Error(t("settings.connections.target_unavailable"));
      }
      assignment.replacement_target = target;
    }
    return {
      ...assignment,
      label: String(formData.get("label") || "").trim(),
      location: String(formData.get("location") || "manual").trim().toLowerCase(),
      address: String(formData.get("address") || "").trim(),
      runtime_type: connectionType === "external_management"
        ? ""
        : String(formData.get("runtime_type") || "").trim(),
      endpoints,
      capabilities: inferExternalConnectionCapabilities(connectionType, endpoints),
      integration_mode: integrationMode,
      refresh_mode: refreshMode,
      collector_config: parseCollectorConfig(String(formData.get("collector_config") || ""), integrationMode, refreshMode),
    };
  }

  async function saveSettingsConnectionDetails(form) {
    const connectionId = slugifySystemId(form?.dataset.settingsConnectionEdit);
    if (!connectionId) return;
    let payload;
    try {
      payload = buildSettingsConnectionPatchPayload(form);
    } catch (e) {
      setText("settingsClientsState", t("status.error_prefix", { message: actionMessage(e) }));
      flashValidationTarget(el("settingsClientsState"), "error");
      return;
    }
    const submit = form.querySelector("[type='submit']");
    await window.FwrouterUIAction.runAction({
      id: "settings.external_connection.update",
      button: submit,
      scope: form,
      resultTarget: el("settingsClientsState"),
      messageTarget: el("settingsClientsState"),
      disable: settingsFormControls(form),
      pendingMessage: "status.saving",
      successMessage: "status.ok",
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2(`/ui/external-connections/${encodeURIComponent(connectionId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }),
      refresh: async (response) => {
        settingsWorkspace = settingsWorkspace || {};
        settingsWorkspace.display_settings = response.display_settings || settingsWorkspace.display_settings || {};
        settingsSystemVisibility = { ...(settingsWorkspace.display_settings.system_visibility || {}) };
        invalidateSettingsCaches(["workspace", "inventory", "display", "health"]);
        await loadSettingsWorkspace();
        settingsClientsTab = "connections";
        renderSettingsConnections();
        openSettingsConnectionDetails(connectionId);
      },
    }).catch(() => {});
  }

  function syncSettingsConnectionEditForm(root) {
    const form = root?.closest?.("[data-settings-connection-edit]") || root;
    if (!form) return;
    const integrationInput = form.querySelector("[data-settings-connection-edit-integration]");
    const refreshInput = form.querySelector("[data-settings-connection-edit-refresh]");
    const integrationMode = normalizeIntegrationMode(integrationInput?.value || "api_push");
    if (!refreshInput) return;
    refreshInput.disabled = integrationMode === "api_push";
    Array.from(refreshInput.options || []).forEach((option) => {
      option.disabled = integrationMode !== "api_push" && option.value === "on_change";
    });
    if (integrationMode === "api_push") {
      refreshInput.value = "on_change";
    } else if (refreshInput.value === "on_change") {
      refreshInput.value = "manual";
    }
  }

  function externalConnectionTypeHint(connectionType, role) {
    if (connectionType === "display_only") return t("settings.connections.hint.display_only");
    if (connectionType === "external_vpn_module" && role === "explicit_client_runtime") {
      return t("settings.connections.hint.explicit_client_runtime");
    }
    if (connectionType === "external_management") {
      return t("settings.connections.hint.external_management");
    }
    if (connectionType === "external_network_source") {
      return t("settings.connections.hint.external_network_source");
    }
    return t("settings.connections.hint.external_vpn_module");
  }

  function externalConnectionEndpointPlaceholder(connectionType, role) {
    if (connectionType === "external_vpn_module" && role === "explicit_client_runtime") {
      return "controller_url=http://127.0.0.1:8080, client_inventory_url=http://127.0.0.1:8080/clients";
    }
    if (connectionType === "external_vpn_module") {
      return "http_proxy_url=http://127.0.0.1:7890, socks_proxy_url=socks5://127.0.0.1:7891, tcp_redir_port=7892, udp_tproxy_port=7893, controller_url=http://127.0.0.1:9090, healthcheck_url=http://127.0.0.1:9090/version";
    }
    if (connectionType === "external_network_source") {
      return "client_inventory_url=http://127.0.0.1:8080/clients, interface_name=wg0, client_cidr=192.0.2.0/24, healthcheck_url=http://127.0.0.1:8080/health";
    }
    return "";
  }

  function externalCollectorPlaceholder(integrationMode, refreshMode) {
    const base = {
      timeout_seconds: 5,
      apply_traffic: false,
    };
    if (refreshMode === "interval") {
      base.interval_seconds = 300;
      base.trigger = "poll_interval";
    } else if (refreshMode === "manual") {
      base.trigger = "manual_refresh";
    }
    if (integrationMode === "http_poll") {
      return JSON.stringify({ ...base, url: "http://127.0.0.1:8080/status" }, null, 2);
    }
    if (integrationMode === "command_probe") {
      return JSON.stringify({ ...base, script_id: "", extra_args: [] }, null, 2);
    }
    if (integrationMode === "file_read") {
      return JSON.stringify({ ...base, path: "/var/lib/fwrouter-v2/external-collectors/status.json" }, null, 2);
    }
    return JSON.stringify({
      interval_seconds: 300,
      timeout_seconds: 5,
      apply_traffic: false,
      trigger: "external_system_pushes_on_change",
    }, null, 2);
  }

  function externalCollectorHint(integrationMode) {
    if (integrationMode === "http_poll") return t("settings.connections.collector_hint.http_poll");
    if (integrationMode === "command_probe") return t("settings.connections.collector_hint.command_probe");
    if (integrationMode === "file_read") return t("settings.connections.collector_hint.file_read");
    return t("settings.connections.collector_hint.api_push");
  }

  function normalizeIntegrationMode(value) {
    const raw = String(value || "").trim().toLowerCase();
    return ["api_push", "http_poll", "command_probe", "file_read"].includes(raw) ? raw : "api_push";
  }

  function normalizeRefreshMode(value, integrationMode) {
    const raw = String(value || "").trim().toLowerCase();
    if (integrationMode === "api_push") return "on_change";
    return ["manual", "interval"].includes(raw) ? raw : "manual";
  }

  function parseCollectorConfig(value, integrationMode, refreshMode) {
    const fallback = JSON.parse(externalCollectorPlaceholder(integrationMode, refreshMode));
    const raw = String(value || "").trim();
    if (!raw) return fallback;
    try {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
    } catch (e) {
      throw new Error(t("settings.connections.invalid_collector_json"));
    }
    throw new Error(t("settings.connections.invalid_collector_json"));
  }

  function externalConnectionDescription(connectionType) {
    const raw = String(connectionType || "").trim().toLowerCase();
    const key = raw === "external_vpn_module"
      ? "settings.connections.description.external_vpn_module"
      : raw === "external_network_source"
        ? "settings.connections.description.external_network_source"
        : "settings.connections.description.external_management";
    return t(key);
  }

  function externalConnectionRoleDescription(connectionType, role) {
    if (String(connectionType || "").trim().toLowerCase() === "external_vpn_module"
        && role === "explicit_client_runtime") {
      return t("settings.connections.description.explicit_client_runtime");
    }
    return externalConnectionDescription(connectionType);
  }

  function parseKeyValueList(value) {
    const result = {};
    String(value || "")
      .split(",")
      .map((part) => part.trim())
      .filter(Boolean)
      .forEach((part) => {
        const index = part.indexOf("=");
        if (index <= 0) return;
        const key = part.slice(0, index).trim();
        const val = part.slice(index + 1).trim();
        if (key && val) result[key] = val;
      });
    return result;
  }

  function inferExternalConnectionCapabilities(connectionType, endpoints) {
    const data = endpoints && typeof endpoints === "object" ? endpoints : {};
    if (connectionType === "external_vpn_module") {
      return {
        supports_tcp: Boolean(data.http_proxy_url || data.socks_proxy_url || data.tcp_redir_port),
        supports_udp: Boolean(data.udp_tproxy_port),
        supports_http_proxy: Boolean(data.http_proxy_url),
        supports_socks_proxy: Boolean(data.socks_proxy_url),
        supports_transparent_proxy: Boolean(data.tcp_redir_port || data.udp_tproxy_port),
        supports_selector_api: Boolean(data.controller_url),
        supports_client_api: Boolean(data.client_api_url || data.client_inventory_url),
        supports_subscription_api: Boolean(data.subscription_base_url),
        supports_traffic_stats: Boolean(data.traffic_stats_url),
        supports_reload: Boolean(data.reload_url),
      };
    }
    if (connectionType === "external_network_source") {
      return {
        supports_client_inventory: Boolean(data.client_inventory_url || data.interface_name || data.client_cidr),
      };
    }
    return {};
  }

  function guideJsonForSystemId(systemId) {
    const normalized = slugifySystemId(systemId);
    const systems = Array.isArray(settingsWorkspace?.display_systems)
      ? settingsWorkspace.display_systems
      : [];
    const system = systems.find((item) => settingsConnectionKey(item) === normalized);
    return system ? connectionGuideJson(system) : "";
  }

  async function copySettingsConnectionGuide(button) {
    const systemId = slugifySystemId(button?.dataset.settingsCopyGuide);
    const text = guideJsonForSystemId(systemId);
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      const previous = button.textContent;
      button.textContent = t("settings.connections.copied");
      window.setTimeout(() => {
        button.textContent = previous || t("settings.connections.copy");
      }, 1200);
    } catch (_) {
      const area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.left = "-9999px";
      document.body.appendChild(area);
      area.select();
      document.execCommand("copy");
      area.remove();
    }
  }

  async function deleteSettingsExternalSystem(button) {
    const connectionId = slugifySystemId(button?.dataset.settingsSystemDelete);
    if (!connectionId) return;
    const openDetailKey = slugifySystemId(document.querySelector(".settings-connection-detail")?.dataset.settingsConnectionDetailSystem);
    await window.FwrouterUIAction.runAction({
      id: "settings.external_connection.delete",
      button,
      scope: getSettingsSystemRow(connectionId) || button,
      resultTarget: el("settingsClientsState"),
      messageTarget: el("settingsClientsState"),
      disable: [button],
      pendingMessage: "status.deleting",
      successMessage: "status.ok",
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2(`/ui/external-connections/${encodeURIComponent(connectionId)}`, {
        method: "DELETE",
      }),
      refresh: async (response) => {
        settingsWorkspace = settingsWorkspace || {};
        settingsWorkspace.display_settings = response.display_settings || settingsWorkspace.display_settings || {};
        settingsSystemVisibility = { ...(settingsWorkspace.display_settings.system_visibility || {}) };
        if (openDetailKey === connectionId) {
          closeSettingsConnectionDetails();
        }
        invalidateSettingsCaches(["workspace", "inventory", "display", "health"]);
        await loadSettingsWorkspace();
        settingsClientsTab = "connections";
        renderSettingsConnections();
      },
    }).catch(() => {});
  }

  function wire() {
    if (settingsBootstrapped) return;
    settingsBootstrapped = true;
    mountClientListSetting();

    el("adminLogsRefresh")?.addEventListener("click", () => {
      if (settingsTab === "rules") {
        if (!rulesEditor.busy) loadRules({ force: true });
        return;
      }
      if (settingsTab === "diagnostics") {
        loadDiagnostics({ force: true });
        return;
      }
      loadSettingsLogs({ source: settingsTab, force: true });
    });

    el("adminEventsSearch")?.addEventListener("input", (ev) => {
      searchQuery = ev.target.value || "";
      clearTimeout(settingsLogSearchTimer);
      settingsLogSearchTimer = window.setTimeout(() => {
        renderEvents(loadedEvents);
      }, 120);
    });

    el("adminEventsLevelTrigger")?.addEventListener("click", () => {
      const root = el("adminEventsLevel");
      if (!root) return;

      root.classList.toggle("is-open");
      syncLevelDropdown();
    });

    el("adminEventsLevelMenu")?.addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-level-value]");
      if (!btn) return;

      levelFilter = btn.dataset.levelValue || "";

      const root = el("adminEventsLevel");
      if (root) root.classList.remove("is-open");

      syncLevelDropdown();
      renderEvents(loadedEvents);
    });

    document.addEventListener("click", (ev) => {
      const disclosureSummary = ev.target.closest?.("#settings-top [data-diagnostics-full] > summary, #settings-top [data-event-full-disclosure] > summary");
      if (disclosureSummary) {
        const details = disclosureSummary.parentElement;
        window.setTimeout(() => {
          if (!details?.open) return;
          if (details.matches("[data-diagnostics-full]")) loadFullDiagnostics();
          else {
            const item = loadedEvents[selectedEventIndex];
            if (item?.event_id) loadFullEvent(item.event_id);
          }
        }, 0);
      }
      const fullDiagnostics = ev.target.closest?.("[data-load-full-diagnostics]");
      if (fullDiagnostics) {
        loadFullDiagnostics();
        return;
      }
      if (ev.target.closest?.("[data-retry-full-event]")) {
        const item = loadedEvents[selectedEventIndex];
        if (item?.event_id) loadFullEvent(item.event_id, true);
        return;
      }
      const root = el("adminEventsLevel");
      if (root && !ev.target.closest("#adminEventsLevel")) {
        root.classList.remove("is-open");
        syncLevelDropdown();
      }
      const toggle = ev.target.closest("#settings-top [data-event-toggle]");
      if (!toggle) return;

      const row = toggle.closest("[data-event-row]");
      if (!row) return;

      const idx = Number(row.dataset.eventRow);
      if (!Number.isFinite(idx)) return;

      selectSettingsEvent(idx);
    });

    document.addEventListener("toggle", (ev) => {
      const target = ev.target;
      if (!target || typeof target.matches !== "function") return;
      if (target.matches("[data-event-full-disclosure]")) selectedEventAdvancedOpen = Boolean(target.open);
    }, true);

    document.addEventListener("keydown", (ev) => {
      const toggle = ev.target.closest?.("#settings-top [data-event-toggle]");
      if (!toggle) return;

      if (ev.key !== "Enter" && ev.key !== " ") return;

      ev.preventDefault();

      const row = toggle.closest("[data-event-row]");
      if (!row) return;

      const idx = Number(row.dataset.eventRow);
      if (!Number.isFinite(idx)) return;

      selectSettingsEvent(idx);
    });

    document.querySelectorAll("#settingsSourceTabs [data-log-source]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const source = btn.dataset.logSource || "all";
        if (source === "rules") {
          setSettingsTab(source);
          syncSettingsTabs();
          loadRules();
          return;
        }

        if (source === "controls") {
          setSettingsTab(source);
          syncSettingsTabs();
          loadSettingsProxyServers(true);
          return;
        }

        if (source === "diagnostics") {
          setSettingsTab(source);
          syncSettingsTabs();
          loadDiagnostics();
          return;
        }

        setSettingsTab(source);
        loadSettingsLogs({ source });
      });
    });

    el("rulesText")?.addEventListener("input", manualEdited);
    el("rulesReload")?.addEventListener("click", reloadManualRules);
    el("rulesRefresh")?.addEventListener("click", refreshRules);
    el("rulesRefreshAll")?.addEventListener("click", updateAllRules);
    el("rulesSave")?.addEventListener("click", saveRules);

    el("vpnSubscriptionSave")?.addEventListener("click", saveVpnSubscriptionUrl);
    el("vpnSubscriptionDelete")?.addEventListener("click", deleteVpnSubscriptionSource);
    el("vpnSubscriptionAddUrl")?.addEventListener("click", (ev) => {
      ev.preventDefault();
      const input = addVpnSubscriptionField();
      input?.focus();
    });
    el("vpnSubscriptionRefresh")?.addEventListener("click", refreshVpnSubscription);
    el("vpnSubscriptionDeleteSource")?.addEventListener("change", () => {
      renderVpnAutoExclusiveControls();
      renderProviderManagedControls();
    });
    el("vpnAutoExclusiveControls")?.addEventListener("change", (event) => {
      const toggle = event.target.closest?.("[data-vpn-auto-exclusive]");
      if (toggle) runVpnAutoExclusiveToggle(toggle);
    });
    el("providerManagedControls")?.addEventListener("click", (event) => {
      const button = event.target.closest?.("[data-provider-action]");
      if (!button || button.disabled) return;
      runProviderManagedAction(button);
    });
    el("providerManagedControls")?.addEventListener("change", (event) => {
      const providerChoice = event.target.closest?.("[data-provider-id]");
      if (providerChoice) {
        const root = el("providerManagedControls");
        const binding = settingsWorkspace?.subscription?.provider_managed?.bindings?.find(
          (item) => item.source_ref === root.dataset.sourceRef
        );
        if (binding?.provider_id === providerChoice.value) {
          renderProviderManagedControls();
          return;
        }
        // A different provider must never inherit the previous account or discovery results.
        const key = root.querySelector("[data-provider-key]");
        const replace = root.querySelector("[data-provider-replace-key]");
        if (key) { key.disabled = false; key.value = ""; key.placeholder = ""; }
        if (replace) { replace.checked = true; replace.disabled = true; }
        const resource = root.querySelector("[data-provider-resource-id]");
        if (resource) resource.value = "";
        const configs = root.querySelector("[data-provider-config-choice]");
        if (configs) { configs.value = ""; configs.disabled = true; }
        root.querySelectorAll("[data-provider-action]").forEach((button) => {
          button.disabled = button.dataset.providerAction !== "save_config";
        });
        return;
      }
      const toggle = event.target.closest?.("[data-provider-intent]");
      if (toggle) runProviderIntentToggle(toggle);
      const autoSwitchToggle = event.target.closest?.("[data-provider-auto-switch]");
      if (autoSwitchToggle) runProviderAutoSwitchToggle(autoSwitchToggle);
      const configChoice = event.target.closest?.("[data-provider-config-choice]");
      if (configChoice) {
        const resource = el("providerManagedControls")?.querySelector("[data-provider-resource-id]");
        if (resource) resource.value = configChoice.value;
      }
      const replaceKey = event.target.closest?.("[data-provider-replace-key]");
      if (replaceKey) {
        const key = el("providerManagedControls")?.querySelector("[data-provider-key]");
        if (key) key.disabled = !replaceKey.checked;
        if (key && !replaceKey.checked) key.value = "";
      }
    });
    el("providerManagedControls")?.addEventListener("input", (event) => {
      if (!event.target.matches?.("[data-provider-resource-id]")) return;
      const configChoice = el("providerManagedControls")?.querySelector("[data-provider-config-choice]");
      if (configChoice) configChoice.value = "";
    });
    el("settingsProxyCreate")?.addEventListener("click", createSettingsProxy);
    el("settingsClientsRefresh")?.addEventListener("click", () => {
      invalidateSettingsCaches(["workspace", "inventory", "display"]);
      loadSettingsWorkspace();
    });
    el("settingsExternalClientCreateHeader")?.addEventListener("click", () => toggleSettingsExternalClientCreate(true));
    el("settingsExternalClientCreateCancel")?.addEventListener("click", () => toggleSettingsExternalClientCreate(false));
    [["settingsClientsTabAll", "all"], ["settingsClientsTabLan", "local_client"], ["settingsClientsTabVless", "external_client"], ["settingsClientsTabExternalNetwork", "external_network_source"], ["settingsClientsTabDocker", "service"], ["settingsClientsTabHost", "infrastructure"], ["settingsClientsTabConnections", "connections"]]
      .forEach(([id, value]) => {
        el(id)?.addEventListener("click", () => {
          if (settingsClientsTab === value) return;
          settingsClientsTab = value;
          syncSettingsClientTabs();
          loadSettingsInventory();
        });
      });

    el("vpnSubscriptionUrlList")?.addEventListener("keydown", (ev) => {
      if (ev.key !== "Enter") return;

      ev.preventDefault();
      const target = ev.target;
      if (target && String(target.value || "").trim()) {
        const input = addVpnSubscriptionField();
        input?.focus();
      }
    });

    el("vpnSubscriptionUrlList")?.addEventListener("input", syncVpnSubscriptionHint);

    el("vpnSubscriptionUrlList")?.addEventListener("click", (ev) => {
      const button = ev.target.closest("[data-vpn-subscription-remove]");
      if (!button) return;
      ev.preventDefault();
      button.closest(".settings-subscription-url-row--extra")?.remove();
      syncVpnSubscriptionHint();
    });

    document.addEventListener("click", (ev) => {
      const trafficChoice = ev.target.closest("[data-settings-traffic-choice]");
      if (trafficChoice) {
        toggleSettingsTrafficChoice(trafficChoice);
        return;
      }

      const powerToggle = ev.target.closest("[data-settings-power-toggle]");
      if (powerToggle) {
        toggleSettingsPower(powerToggle);
        return;
      }

      const visibilityToggle = ev.target.closest("[data-settings-admin-visibility], [data-settings-system-toggle]");
      if (visibilityToggle) {
        toggleSettingsVisibility(visibilityToggle);
        return;
      }

      const systemDelete = ev.target.closest("[data-settings-system-delete]");
      if (systemDelete) {
        deleteSettingsExternalSystem(systemDelete);
        return;
      }

      const addExternalSystem = ev.target.closest("[data-settings-add-external]");
      if (addExternalSystem) {
        addSettingsExternalSystem();
        return;
      }

      const copyGuide = ev.target.closest("[data-settings-copy-guide]");
      if (copyGuide) {
        ev.preventDefault();
        ev.stopPropagation();
        copySettingsConnectionGuide(copyGuide);
        return;
      }

      const closeConnectionDetail = ev.target.closest("[data-settings-connection-detail-close]");
      if (closeConnectionDetail) {
        closeSettingsConnectionDetails();
        return;
      }

      const closeConnectionDialog = ev.target.closest("[data-settings-connection-close]");
      if (closeConnectionDialog) {
        closeSettingsExternalSystemDialog();
        return;
      }

      const connectionRow = ev.target.closest("[data-settings-system-open]");
      if (connectionRow && !ev.target.closest("button, a, input, select, textarea, summary, details")) {
        openSettingsConnectionDetails(connectionRow.dataset.settingsSystemOpen);
        return;
      }

      const connectionsTab = ev.target.closest("#settingsClientsTabConnections");
      if (connectionsTab) {
        settingsClientsTab = "connections";
        syncSettingsClientTabs();
        loadSettingsInventory();
        return;
      }

      const modeTrigger = ev.target.closest("[data-settings-mode-trigger]");
      if (modeTrigger) {
        toggleSettingsModeDropdown(modeTrigger);
        return;
      }

      const modeOption = ev.target.closest("[data-settings-mode-value]");
      if (modeOption) {
        chooseSettingsMode(modeOption);
        return;
      }

      const saveBtn = ev.target.closest("[data-settings-save-item]");
      if (saveBtn) {
        const subjectId = saveBtn.dataset.settingsSaveItem || "";
        if (subjectId) saveSettingsItem(subjectId, undefined, saveBtn);
        return;
      }

      const quickModeBtn = ev.target.closest("[data-settings-quick-mode]");
      if (quickModeBtn) {
        const subjectId = quickModeBtn.dataset.settingsQuickMode || "";
        const mode = quickModeBtn.dataset.mode || "";
        if (subjectId && mode) saveSettingsItem(subjectId, mode, quickModeBtn);
        return;
      }

      const deleteBtn = ev.target.closest("[data-settings-delete-kind]");
      if (deleteBtn) {
        const kind = deleteBtn.dataset.settingsDeleteKind || "";
        const id = deleteBtn.dataset.settingsDeleteId || "";
        if (kind === "xray_client" && id) deleteSettingsExternalClient(id, deleteBtn);
        if (kind === "xray_client_group" && id) deleteSettingsExternalClientGroup(id, deleteBtn);
        if (kind === "system_subject" && id) deleteSettingsSystemSubject(id, deleteBtn);
        return;
      }

      const deleteProxyBtn = ev.target.closest("[data-settings-delete-proxy]");
      if (deleteProxyBtn) {
        const serverId = deleteProxyBtn.dataset.settingsDeleteProxy || "";
        if (serverId) deleteSettingsProxy(serverId, deleteProxyBtn);
        return;
      }

      if (ev.target.closest("#settingsProxyTypeTrigger")) {
        toggleSettingsProxyTypeDropdown();
        return;
      }

      const proxyTypeOption = ev.target.closest("[data-proxy-type-value]");
      if (proxyTypeOption) {
        setSettingsProxyType(proxyTypeOption.dataset.proxyTypeValue || "http");
        closeSettingsProxyTypeDropdown();
        return;
      }

      if (!ev.target.closest("#settings-top [data-settings-mode-root]")) {
        closeSettingsModeDropdowns();
      }
      if (!ev.target.closest("#settingsProxyTypeSelect")) {
        closeSettingsProxyTypeDropdown();
      }
    });

    document.addEventListener("submit", (ev) => {
      const externalClientForm = ev.target.closest?.("[data-settings-external-client-form]");
      if (externalClientForm) {
        ev.preventDefault();
        createSettingsExternalClient(externalClientForm);
        return;
      }
      const editForm = ev.target.closest?.("[data-settings-connection-edit]");
      if (editForm) {
        ev.preventDefault();
        saveSettingsConnectionDetails(editForm);
        return;
      }
      const form = ev.target.closest?.("[data-settings-connection-form]");
      if (!form) return;
      ev.preventDefault();
      submitSettingsExternalSystem(form);
    });

    document.addEventListener("change", (ev) => {
      if (ev.target.closest?.("[data-settings-connection-edit-integration], [data-settings-connection-edit-refresh]")) {
        syncSettingsConnectionEditForm(ev.target);
        return;
      }
      if (!ev.target.closest?.("[data-settings-connection-type], [name='replacement_target'], [data-settings-integration-mode], [data-settings-refresh-mode]")) return;
      const dialog = ev.target.closest(".settings-connection-dialog");
      const endpointsInput = dialog?.querySelector("[name='endpoints']");
      const collectorInput = dialog?.querySelector("[name='collector_config']");
      if (ev.target.closest?.("[data-settings-connection-type]") && endpointsInput) delete endpointsInput.dataset.userEdited;
      if (ev.target.closest?.("[data-settings-integration-mode], [data-settings-refresh-mode]") && collectorInput) {
        delete collectorInput.dataset.userEdited;
      }
      syncSettingsConnectionDialog(dialog);
    });

    document.addEventListener("input", (ev) => {
      const endpointsInput = ev.target.closest?.(".settings-connection-dialog [name='endpoints']");
      if (endpointsInput) endpointsInput.dataset.userEdited = "1";
      const collectorInput = ev.target.closest?.(".settings-connection-dialog [name='collector_config']");
      if (collectorInput) collectorInput.dataset.userEdited = "1";
    });

    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && document.querySelector(".settings-connection-detail")) {
        closeSettingsConnectionDetails();
        return;
      }
      if (ev.key === "Escape" && document.querySelector(".settings-connection-dialog")) {
        closeSettingsExternalSystemDialog();
        return;
      }
      if ((ev.key === "Enter" || ev.key === " ") && ev.target?.closest?.("[data-settings-system-open]")) {
        if (ev.target.closest("button, a, input, select, textarea, summary, details")) return;
        ev.preventDefault();
        openSettingsConnectionDetails(ev.target.closest("[data-settings-system-open]").dataset.settingsSystemOpen);
      }
      if ((ev.key === "Enter" || ev.key === " ") && ev.target?.matches?.(".settings-policy-decisions > summary")) {
        window.setTimeout(ensureRulesPolicyDetailsLoaded, 0);
      }
    });

    document.addEventListener("click", (ev) => {
      if (!ev.target?.matches?.(".settings-policy-decisions > summary")) return;
      window.setTimeout(ensureRulesPolicyDetailsLoaded, 0);
    });

    renderSelectedEventContext();
    syncSettingsTabs();
    loadSettingsWorkspace();
    if (isJournalTab(settingsTab)) {
      loadSettingsLogs({ source: settingsTab });
    } else if (settingsTab === "controls") {
      loadSettingsProxyServers(true);
    } else if (settingsTab === "rules") {
      loadRules();
    } else if (settingsTab === "diagnostics") {
      loadDiagnostics();
    }
    bindSettingsRefreshOnReturn();
  }

  document.addEventListener("fwrouter:view", (event) => {
    const view = event && event.detail ? event.detail.view : "";
    if (view === "settings") wire();
  });

  document.addEventListener("fwrouter:locale", () => {
    if ((document.documentElement.dataset.view || "") !== "settings") return;
    applyDisplaySettings();
    renderVpnSubscriptionDeleteSources(settingsWorkspace?.subscription);
    renderVpnAutoExclusiveControls();
    renderProviderManagedControls();
    renderSubscriptionMeta();
    renderProxyList();
    if (settingsClientsTab !== "connections") renderSettingsInventoryPayload({ items: settingsInventoryItems });
    if (isJournalTab(settingsTab)) {
      if (settingsReadCache.events.payload) {
        renderSettingsLogsPayload(settingsReadCache.events.payload, settingsTab);
      } else {
        loadSettingsLogs({ source: settingsTab, silent: true });
      }
    } else if (settingsTab === "diagnostics") {
      if (settingsReadCache.diagnostics.payload) {
        const wrap = el("settingsDiagnosticsView");
        if (wrap) renderDiagnosticsView(wrap, settingsReadCache.diagnostics.payload || {});
      } else {
        loadDiagnostics();
      }
    } else if (settingsTab === "rules") {
      syncRulesEditor();
      if (lastRulesPolicyPayload) renderRulesPolicy(lastRulesPolicyPayload);
      if (lastRulesStatusPayload) renderRulesContext(lastRulesStatusPayload);
    } else {
      renderSelectedEventContext();
    }
    syncVpnSubscriptionDynamicLabels();
    syncVpnSubscriptionHint();
  });
})();
