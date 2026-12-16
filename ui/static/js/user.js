(function () {
  const el = (id) => document.getElementById(id);
  const t = (key, params) => window.FwrouterI18n?.t(key, params) || key;
  const RUNTIME_REFRESH_MIN_INTERVAL_MS = 2000;

  const {
    fetchJson,
    fetchApiV2,
    actionMessage,
    waitForAppliedState,
    escapeHtml,
    setDynamicStatus,
    clearDynamicStatus,
  } = window.FwrouterUI;
  const dataStore = window.FwrouterDataStore || null;
  const {
    parseCurrentServerName,
    renderServerListName,
    renderCurrentServerTitle,
    preloadCurrentServerFlag,
    getServerCleanLabel,
    isCustomProxyServer,
  } = window.FwrouterUserServers;
  const { loadClientExternalIpPair } = window.FwrouterIpCheck;

  function setText(id, txt) {
    const node = el(id);
    if (!node) return;
    delete node.dataset.dynamicStatusKey;
    delete node.dataset.dynamicStatusParams;
    const value = txt || "";
    node.textContent = value;
    if (node.classList.contains("pill")) node.hidden = !value;
  }

  function setSelectValue(id, value, fallback) {
    const node = el(id);
    if (!node) return;
    const next = String(value || fallback || "").toUpperCase();
    node.value = next || (fallback || "");
    if (node.value !== next && fallback) node.value = fallback;
    node.dispatchEvent(new Event("change", { bubbles: true }));
  }

  let serverPicker = null;
  let allServersPicker = null;

  let userPingConfig = {
    group: "PROXY",
    url: "https://cp.cloudflare.com/generate_204",
    ip_check_direct_url: "https://api.ipify.org?format=json",
    ip_check_vpn_url: "https://api.ipify.org?format=json",
    timeout_ms: 2500,
  };

  let currentClientIp = "";
  let currentSubjectId = "";
  let currentSubject = null;
  let whoamiReadId = 0;
  let acceptedWhoamiReadId = 0;
  let failedAuthoritativeWhoamiReadId = 0;
  let pendingForcedWhoami = null;
  let currentSubjectServerId = null;
  let currentServerName = "DIRECT";
  let currentUserMode = "SELECTIVE";
  let currentUserModeSource = "GLOBAL";
  let currentAdminMode = "GLOBAL";
  let userServerOverride = "VPN-AUTO";
  let preferredServer = "";
  let lastAutoPreferred = "";
  let powerInView = true;
  let powerApplyInFlight = false;

  let autoNames = [];
  let allRows = [];
  let activeSource = "auto";
  let activeAutoValue = "";
  let activeAllValue = "";
  let proxyAllNames = [];
  let pingLoading = false;
  let manualCheckScope = "";
  let runtimePollBusy = false;
  let runtimeRefreshLastAt = 0;
  let userBootstrapped = false;
  let knownServers = [];

  const UI_AUTOLIST_CONFIG_KEY = "fwrouter.ui.autolistConfig.v1";

  function getUserPingConfig() {
    const fallback = {
      group: "PROXY",
      url: "https://cp.cloudflare.com/generate_204",
      ip_check_direct_url: "https://api.ipify.org?format=json",
      ip_check_vpn_url: "https://api.ipify.org?format=json",
      timeout_ms: 2500,
    };

    try {
      const raw = window.localStorage.getItem(UI_AUTOLIST_CONFIG_KEY);
      const parsed = raw ? JSON.parse(raw) : {};
      return {
        ...fallback,
        ...(parsed && typeof parsed === "object" ? parsed : {}),
      };
    } catch (_) {
      return fallback;
    }
  }

  function isAutoOverride(value) {
    return String(value || "").startsWith("VPN-AUTO");
  }

  function isManualPowerActive() {
    const isAuto = isAutoOverride(userServerOverride || "VPN-AUTO");
    const hasServer = Boolean(currentServerName && currentServerName !== "DIRECT");
    return Boolean(!isAuto && hasServer);
  }

  function setStatusChip(id, text, tone) {
    const node = el(id);
    if (!node) return;

    node.textContent = text || "—";
    node.classList.remove("is-neutral", "is-blue", "is-green", "is-violet", "is-amber");

    if (tone) node.classList.add(`is-${tone}`);
  }

  function rememberAutoTarget(name) {
    const safe = String(name || "").trim();
    if (!safe || safe === "VPN-AUTO" || safe === "__empty__") return;
    if (proxyAllNames.length && !proxyAllNames.includes(safe)) return;
    lastAutoPreferred = safe;
  }

  function getRememberedAutoTarget() {
    const candidates = [
      activeAutoValue,
      preferredServer,
      lastAutoPreferred,
      (isAutoOverride(userServerOverride) ? currentServerName : ""),
    ].map((x) => String(x || "").trim());

    for (const value of candidates) {
      if (!value || value === "VPN-AUTO" || value === "__empty__") continue;
      if (proxyAllNames.length && !proxyAllNames.includes(value)) continue;
      return value;
    }

    return "";
  }

  function resolveUserMode(mode) {
    const up = String(mode || "SELECTIVE").toUpperCase();
    if (up === "DIRECT" || up === "SELECTIVE" || up === "VPN") return up;
    return "SELECTIVE";
  }

  function adminModeOf(subject) {
    const effectiveState = effectiveStateOf(subject);
    return String(
      subject?.committed_desired_mode
      || effectiveState.committed_desired_mode
      || subject?.desired_mode
      || "global"
    ).toUpperCase();
  }

  function isUserModeLockedByAdmin() {
    return Boolean(currentAdminMode && currentAdminMode !== "GLOBAL");
  }

  function isUserPowerLockedByAdmin() {
    return currentAdminMode === "DIRECT" || currentAdminMode === "DISABLED";
  }

  function modeLabel(mode) {
    const safe = resolveUserMode(mode);
    if (safe === "DIRECT") return "Direct";
    if (safe === "VPN") return "VPN";
    return "Selective";
  }

  function modeSourceLabel(source) {
    const value = String(source || "").trim().toUpperCase();
    if (value === "GLOBAL") return "Global";
    if (value === "ADMIN_LOCKED" || value === "ADMIN_OVERRIDE") return t("user.source.admin");
    if (value === "USER_OVERRIDE") return t("user.source.user");
    if (value === "VLESS_FORCED_VPN") return t("source.vless_forced_vpn");
    if (value === "EMERGENCY_DIRECT") return t("source.emergency_direct");
    return value ? value : "Global";
  }

  function modeStatusLabel() {
    const source = modeSourceLabel(currentUserModeSource);
    const mode = modeLabel(currentUserMode);
    return source === "Global" ? `Global (${mode})` : mode;
  }

  function modeSourceTone() {
    const value = String(currentUserModeSource || "").trim().toUpperCase();
    if (value === "GLOBAL") return "blue";
    if (value === "ADMIN_LOCKED" || value === "ADMIN_OVERRIDE") return "amber";
    if (value === "USER_OVERRIDE") return "violet";
    return "neutral";
  }

  function pingCell(delay) {
    return window.FwrouterPingSelect?.formatPingValue
      ? window.FwrouterPingSelect.formatPingValue(delay)
      : ((typeof delay === "number" && delay > 0) ? `${delay} ms` : "—");
  }

  function pingCellHtml(delay, status, pending) {
    const normalized = String(status || "unknown").toLowerCase();
    if (pending || normalized === "checking") return `<span class="ping-status ping-status--value" title="${escapeHtml(t("manual_check.loading"))}">${escapeHtml(t("manual_check.loading"))}</span>`;
    if (normalized === "healthy" || normalized === "usable") {
      return `<span class="ping-status ping-status--value">${escapeHtml(typeof delay === "number" && delay >= 0 ? `${delay} ms` : t("health.status.healthy"))}</span>`;
    }
    const key = normalized === "error" || normalized === "unavailable" || normalized === "failed"
      ? "health.status.error"
      : normalized === "no_data" ? "health.latency.no_data" : "health.status.unknown";
    const stale = normalized === "stale" ? t("health.evidence.stale") : "";
    return `<span class="ping-status ping-status--value"${stale ? ` title="${escapeHtml(stale)}"` : ""}>${escapeHtml(t(key))}</span>`;
  }

  function healthStatusLabel(status) {
    const normalized = String(status || "unknown").toLowerCase();
    const key = normalized === "usable" || normalized === "healthy" ? "health.status.healthy"
      : normalized === "unavailable" || normalized === "failed" || normalized === "error" ? "health.status.error"
        : normalized === "no_data" ? "health.latency.no_data" : "health.status.unknown";
    const tone = normalized === "usable" || normalized === "healthy" ? "available"
      : normalized === "unavailable" || normalized === "failed" || normalized === "error" ? "unavailable"
        : "unknown";
    const label = escapeHtml(t(key));
    const freshness = normalized === "stale" ? t("health.evidence.stale") : "";
    return `<span class="user-server-health user-server-health--${tone}" role="img" aria-label="${label}" title="${escapeHtml(freshness ? `${t(key)} · ${freshness}` : t(key))}"><span aria-hidden="true"></span></span>`;
  }

  function serverRowCells(row, delay, status, pending) {
    const health = pending
      ? `<span class="ping-spinner" role="status" aria-label="${escapeHtml(t("manual_check.loading"))}"></span>`
      : healthStatusLabel(status);
    return [renderServerListName(row), health, pingCellHtml(delay, status, pending), ""];
  }

  function syncSelectionStateFromOverride() {
    const current = String(userServerOverride || "VPN-AUTO");

    if (current === "VPN-AUTO") {
      activeSource = "auto";
      activeAutoValue = lastAutoPreferred || preferredServer || currentServerName || "";
      activeAllValue = "";
      return;
    }

    if (current.startsWith("VPN-AUTO:")) {
      const preferred = current.split(":", 2)[1] || "";
      activeSource = "auto";
      activeAutoValue = preferred;
      activeAllValue = "";
      rememberAutoTarget(preferred);
      return;
    }

    activeSource = "all";
    activeAutoValue = lastAutoPreferred || preferredServer || currentServerName || "";
    activeAllValue = current;
  }

  function syncCurrentHighlights() {
    const current = String(currentServerName || "");

    if (serverPicker) {
      const autoCurrent = autoNames.includes(current)
        ? current
        : "";
      serverPicker.setCurrentValue(autoCurrent);
    }

    if (allServersPicker) {
      const manualCurrent = allRows.some((row) => row.name === current)
        ? current
        : "";
      allServersPicker.setCurrentValue(manualCurrent);
    }
  }

  function repaintLists() {
    if (!serverPicker && !allServersPicker) return;
    fillAutoPicker(autoNames, allRows);
    fillAllPicker(allRows);
    syncCurrentHighlights();
  }

  function userServerColumns() {
    return [
      { key: "name", label: t("user.table.server"), className: "picklist__cell--name", sortable: true },
      { key: "status", label: t("user.table.status"), className: "picklist__cell--health" },
      { key: "ping", label: t("user.table.ping"), className: "picklist__cell--ping", sortable: true },
      { key: "current", label: t("pick.current"), className: "picklist__cell--current" },
    ];
  }

  function updatePowerWorkingState() {
    const power = el("powerConnect");
    if (!power) return;

    const isWorking = isManualPowerActive();
    const watching = Boolean(isWorking && !document.hidden && powerInView);

    power.classList.toggle("is-working", isWorking);
    power.classList.toggle("is-watching", watching);
  }

  function updatePowerModeTone() {
    const power = el("powerConnect");
    if (!power) return;

    const isAuto = isAutoOverride(userServerOverride || "VPN-AUTO");
    const hasServer = Boolean(currentServerName && currentServerName !== "DIRECT");
    const isManual = Boolean(!isAuto && hasServer);
    const powerLocked = isUserPowerLockedByAdmin();

    power.classList.toggle("is-auto-mode", false);
    power.classList.toggle("is-manual-mode", isManual);
    power.disabled = powerLocked;

    power.setAttribute(
      "title",
      powerLocked
        ? t("user.power.admin_locked")
        : isManual
        ? t("user.power.manual")
        : hasServer
          ? t("user.power.auto")
          : t("user.power.waiting")
    );

    updatePowerWorkingState();
  }

  function updateUserStatus() {
    const node = el("userStatus");
    if (!node) return;

    const isAuto = isAutoOverride(userServerOverride || "VPN-AUTO");
    const hasServer = Boolean(currentServerName && currentServerName !== "DIRECT");
    const scopedRuntime = effectiveStateOf(currentSubject)?.scoped_runtime;
    const pendingScopedVpn =
      (currentUserMode === "VPN" || currentUserMode === "SELECTIVE")
      && currentUserModeSource !== "EMERGENCY_DIRECT"
      && !!currentSubjectId && scopedRuntime?.subject_id === currentSubjectId
      && [
        "pending_missing_vpn_runtime",
        "pending_unresolved_subject_match",
        "pending_core_bypass",
      ].includes(scopedRuntime.status);
    const statusActive = hasServer && !pendingScopedVpn;
    const parsed = parseCurrentServerName(currentServerName);
    const mode = modeStatusLabel();
    const serverSource = isAuto ? "VPN-auto" : "Manual";

    let statusText = t("user.status.off");

    if (statusActive) {
      statusText = t("user.status.connected", { server: parsed.full, source: serverSource, mode });
    } else if (hasServer) {
      statusText = mode;
    } else {
      statusText = t("user.status.disconnected", { source: serverSource, mode });
    }

    node.textContent = statusText;

    setStatusChip("userStatusState", statusActive ? t("user.status.active") : t("user.status.inactive"), statusActive ? "green" : "neutral");
    setStatusChip("userStatusSource", modeSourceLabel(currentUserModeSource), modeSourceTone());

    if (currentUserMode === "DIRECT") {
      setStatusChip("userStatusMode", t("mode.direct"), "amber");
    } else if (currentUserMode === "VPN") {
      setStatusChip("userStatusMode", "VPN", "violet");
    } else {
      setStatusChip("userStatusMode", t("mode.selective"), "green");
    }
  }

  function setServerCurrentLabel(name) {
    const legacyNode = el("serverCurrent");
    const titleNode = el("serverCurrentName");
    const protoNode = el("serverCurrentProto");

    const text = name === null ? "" : String(name || "DIRECT");
    const displayText = text === "DIRECT" ? text : window.FwrouterLabels.safeHumanServerLabel(text);
    currentServerName = text;

    if (text && text !== "DIRECT") {
      rememberAutoTarget(text);
    }

    const parsed = parseCurrentServerName(displayText);

    if (legacyNode) {
      legacyNode.textContent = displayText;
    }

    if (titleNode) {
      titleNode.innerHTML = renderCurrentServerTitle(parsed);
      preloadCurrentServerFlag(parsed);
    }

    if (protoNode) {
      protoNode.textContent = parsed.protocol;
    }

    updatePowerModeTone();
    updateUserStatus();
    syncCurrentHighlights();
  }

  function syncModeSegment() {
    const mode = resolveUserMode(el("globalMode")?.value || currentUserMode);
    const modeLocked = isUserModeLockedByAdmin();
    const source = String(currentUserModeSource || "").trim().toUpperCase();
    const inheritedGlobal = source === "GLOBAL";
    const modeButtons = [
      el("modeDirectBtn"),
      el("modeSelectiveBtn"),
      el("modeTunnelBtn"),
    ];

    modeButtons.forEach((button) => {
      if (!button) return;
      const buttonMode = String(button.dataset.mode || "").toUpperCase();
      button.classList.toggle("is-active", !inheritedGlobal && buttonMode === mode);
      button.disabled = modeLocked;
      button.setAttribute(
        "title",
        modeLocked ? t("user.mode.admin_locked") : t("user.mode.manual_title")
      );
    });
    const globalButton = el("modeGlobalBtn");
    if (globalButton) {
      globalButton.classList.toggle("is-active", inheritedGlobal);
      globalButton.disabled = modeLocked || inheritedGlobal;
      globalButton.setAttribute(
        "title",
        modeLocked ? t("user.mode.admin_locked") : t("user.mode.global_title")
      );
    }
    const select = el("globalMode");
    if (select) select.disabled = modeLocked;
    currentUserMode = mode;
    updatePowerModeTone();
    updateUserStatus();
  }

  function fillAutoPicker(names, delays) {
    if (!serverPicker) return;

    autoNames = Array.isArray(names) ? names.slice() : [];
    const delayMap = {};
    const statusMap = {};
    (delays || []).forEach((d) => {
      delayMap[d.name] = d.delay;
      statusMap[d.name] = d.status || "";
    });

    if (currentServerName && autoNames.includes(currentServerName)) {
      rememberAutoTarget(currentServerName);
    }

    const preferredTop = String(
      serverPicker?.getValue()
      || activeAutoValue
      || preferredServer
      || currentServerName
      || ""
    ).trim();

    if (preferredTop && autoNames.includes(preferredTop)) {
      autoNames = [preferredTop].concat(autoNames.filter((name) => name !== preferredTop));
    }

    window.FwrouterPingSelect?.preloadFlagsFromNames?.(autoNames);

    const rowByName = new Map(allRows.map((row) => [row.name, row]));
    const items = autoNames.map((name) => {
      const row = rowByName.get(name) || { name };
      const cleanName = getServerCleanLabel(row);

      return {
        value: name,
        primary: cleanName,
        secondary: pingCell(delayMap[name]),
        triggerLabel: cleanName,
        sort: {
          name: cleanName,
          ping: (typeof delayMap[name] === "number" && delayMap[name] > 0) ? delayMap[name] : 999999,
        },
        cells: serverRowCells(row, delayMap[name], row.status || statusMap[name], manualCheckScope === "user_vpn_auto"),
      };
    });

    if (!items.length) {
      serverPicker.setItems([{
        value: "__empty__",
        primary: t("user.empty.no_servers"),
        secondary: "—",
        triggerLabel: t("user.empty.no_servers"),
        sort: { name: t("user.empty.no_servers"), ping: 999999 },
        cells: [t("user.empty.no_servers"), "", "—", ""],
      }]);
      serverPicker.setValue("__empty__");
      activeAutoValue = "";
      return;
    }

    serverPicker.setItems(items);

    const preferred = preferredServer || lastAutoPreferred || currentServerName || activeAutoValue;
    const next = items.some((item) => item.value === preferred)
      ? preferred
      : items[0].value;

    serverPicker.setValue(next);
    activeAutoValue = next;
  }

  function fillAllPicker(rows) {
    if (!allServersPicker) return;

    allRows = Array.isArray(rows) ? rows.slice() : [];

    if (!allRows.length) {
      allServersPicker.setItems([{
        value: "__empty__",
        primary: t("user.empty.no_servers"),
        secondary: "—",
        triggerLabel: t("user.empty.no_servers"),
        sort: { name: t("user.empty.no_servers"), ping: 999999 },
        cells: [t("user.empty.no_servers"), "—"],
      }]);
      allServersPicker.setValue("__empty__");
      allServersPicker.setCurrentValue("");
      activeAllValue = "";
      return;
    }

    const items = allRows.map((row) => {
      const ping = pingCell(row.delay);
      const cleanName = getServerCleanLabel(row);

      return {
        value: row.name,
        primary: cleanName,
        secondary: ping,
        triggerLabel: cleanName,
        sort: {
          name: cleanName,
          ping: (typeof row.delay === "number" && row.delay > 0) ? row.delay : 999999,
        },
        cells: serverRowCells(row, row.delay, row.status, manualCheckScope === "user_global"),
      };
    });

    allServersPicker.setItems(items);

    const next = items.some((item) => item.value === activeAllValue) ? activeAllValue : "";
    allServersPicker.setValue(next);
    activeAllValue = next;
  }

  function getUserPingCacheKey() {
    const optionCount = Math.max(
      1,
      allRows.length || proxyAllNames.length || (serverPicker?.getCount() ? serverPicker.getCount() : 1)
    );
    const group = userPingConfig.group || "PROXY";
    const url = userPingConfig.url || "https://cp.cloudflare.com/generate_204";
    const timeoutMs = Number(userPingConfig.timeout_ms || 2500);

    return ["mihomo-servers", group, url, timeoutMs, optionCount].join("|");
  }

  function filterHidden(names, hiddenUser) {
    const hidden = new Set((hiddenUser || []).map((n) => String(n)));
    return (names || []).filter((name) => !hidden.has(name));
  }

  function getKnownServerByName(name) {
    const normalized = String(name || "").trim();
    if (!normalized) return null;
    return knownServers.find((server) => {
      const serverName = String(server?.server_name || server?.name || "").trim();
      const serverId = String(server?.server_id || "").trim();
      return serverName === normalized || serverId === normalized;
    }) || null;
  }

  function getKnownServerName(serverId) {
    const normalized = String(serverId || "").trim();
    if (!normalized) return "";
    const match = knownServers.find((server) => String(server?.server_id || "").trim() === normalized);
    return String(match?.server_name || normalized).trim();
  }

  function observedServerOverrideId(override, subjectId) {
    if (!subjectId) return null;
    if (override === null) return "";
    return override?.subject_id === subjectId && typeof override.selected_server_id === "string"
      ? override.selected_server_id.trim() || null : null;
  }

  function subjectServerControlOverride(subject, overrideId) {
    if (overrideId === "") return "VPN-AUTO";
    return overrideId && effectiveStateOf(subject)?.server_override?.apply_state === "clean"
      ? getKnownServerName(overrideId) : "";
  }

  function identityIsUnconfirmed() {
    return failedAuthoritativeWhoamiReadId > acceptedWhoamiReadId;
  }

  function canUseGlobalServerLabel() {
    const effective = effectiveStateOf(currentSubject);
    const source = currentSubject?.mode_source || effective?.mode_source;
    return currentSubjectServerId === "" && !identityIsUnconfirmed()
      && String(source || "").toUpperCase() !== "EMERGENCY_DIRECT";
  }

  function recordedSubjectServerLabel(subject, overrideId) {
    const effective = effectiveStateOf(subject) || {};
    const source = String(subject?.mode_source || effective.mode_source || "").toUpperCase();
    const applied = String(subject?.applied_mode || "").toUpperCase();
    const effectiveMode = String(subject?.effective_mode || effective.effective_mode || "").toUpperCase();
    const mode = applied === "GLOBAL" ? effectiveMode : applied;
    if (mode === "DIRECT" || mode === "DISABLED" || (source === "EMERGENCY_DIRECT" && effectiveMode === "DIRECT")) {
      return "DIRECT";
    }
    return overrideId && ["VPN", "SELECTIVE"].includes(mode) && effective.server_override?.apply_state === "clean"
      && effective.selected_server_source === "subject_override" && effective.selected_server_id === overrideId
      ? getKnownServerName(overrideId) : null;
  }

  async function loadCurrentWhoami(options) {
    if (pendingForcedWhoami) return pendingForcedWhoami;
    const force = Boolean(options?.force);
    const read = readCurrentWhoami(force);
    if (!force) return read;
    pendingForcedWhoami = read;
    try {
      return await read;
    } finally {
      pendingForcedWhoami = null;
    }
  }

  async function readCurrentWhoami(force) {
    const readId = ++whoamiReadId;
    const authoritative = force || !dataStore;
    let whoami, subject, subjectId;
    try {
      const data = dataStore
        ? await dataStore.getWhoami({ force })
        : await fetchApiV2("/ui/whoami", { cache: "no-store" });
      if (!force && pendingForcedWhoami) return pendingForcedWhoami;
      whoami = data?.whoami;
      subject = whoami?.subject;
      subjectId = typeof subject?.subject_id === "string" ? subject.subject_id.trim() : "";
      if ((subject !== null && !subjectId)
          || readId < Math.max(acceptedWhoamiReadId, failedAuthoritativeWhoamiReadId)
          || (!authoritative && identityIsUnconfirmed())) {
        throw new Error(t("state.apply_unconfirmed"));
      }
    } catch (error) {
      if (authoritative && readId > Math.max(acceptedWhoamiReadId, failedAuthoritativeWhoamiReadId)) {
        failedAuthoritativeWhoamiReadId = readId;
        setServerCurrentLabel(null);
        syncModeSegment();
      }
      throw error;
    }

    const subjectChanged = subjectId !== currentSubjectId;
    const overrideId = observedServerOverrideId(effectiveStateOf(subject)?.server_override, subjectId);
    const selectionChanged = subjectChanged || overrideId !== currentSubjectServerId;
    const controlOverride = subjectServerControlOverride(subject, overrideId);
    const controlsChanged = selectionChanged || controlOverride !== userServerOverride;
    acceptedWhoamiReadId = readId;
    currentSubject = subject;
    currentClientIp = String(subject?.detail?.ip_address || whoami.client_ip || (subjectChanged ? "" : currentClientIp)).trim();
    currentSubjectId = subjectId;
    currentSubjectServerId = overrideId;
    currentAdminMode = subject ? adminModeOf(subject) : "GLOBAL";
    userServerOverride = controlOverride;
    if (subjectChanged) {
      preferredServer = "";
      lastAutoPreferred = "";
    }
    const label = recordedSubjectServerLabel(subject, overrideId);
    if (label !== null || selectionChanged || overrideId !== "") setServerCurrentLabel(label);
    if (controlsChanged) syncSelectionStateFromOverride();
    syncModeSegment();

    return { whoami, subject, subjectId, readId };
  }

  async function loadCurrentUiClient() {
    if (currentSubject) return currentSubject;
    const { subject } = await loadCurrentWhoami();
    return subject || null;
  }

  function effectiveStateOf(subject) {
    return subject && typeof subject.effective_state === "object" ? subject.effective_state : {};
  }

  async function loadUserServerOverride(options) {
    const opts = options || {};
    let readId = 0;
    try {
      const { subject, subjectId, readId: observationId } = await loadCurrentWhoami({ force: Boolean(opts.force) });
      readId = observationId;
      if (!subjectId || readId !== acceptedWhoamiReadId || identityIsUnconfirmed()) return null;
      const uiClient = subject;
      const [routerData, overrideData] = await Promise.all([
        dataStore ? dataStore.getRouterSummary({ force: Boolean(opts.force) }) : fetchApiV2("/ui/router-summary", { cache: "no-store" }),
        fetchApiV2(`/subjects/${encodeURIComponent(subjectId)}/server-override`, { cache: "no-store" }),
      ]);
      if (readId !== acceptedWhoamiReadId || subjectId !== currentSubjectId || identityIsUnconfirmed()) return null;
      const overrideId = observedServerOverrideId(overrideData?.server_override, subjectId);
      if (overrideId === null || overrideId !== currentSubjectServerId) return null;
      const controlOverride = subjectServerControlOverride(uiClient, overrideId);
      const effectiveState = effectiveStateOf(uiClient);
      const appliedMode = String(uiClient?.applied_mode || subject?.applied_mode || uiClient?.desired_mode || subject?.desired_mode || "GLOBAL").toUpperCase();
      const effectiveMode = String(uiClient?.effective_mode || effectiveState.effective_mode || subject?.effective_mode || "").toUpperCase();
      currentUserModeSource = String(uiClient?.mode_source || effectiveState.mode_source || subject?.mode_source || (appliedMode === "GLOBAL" ? "GLOBAL" : "USER_OVERRIDE")).toUpperCase();
      currentUserMode = resolveUserMode(appliedMode === "GLOBAL" ? (effectiveMode || "SELECTIVE") : (appliedMode === "DISABLED" ? "DIRECT" : appliedMode));
      const router = routerData.router || {};
      const routerTarget = String(router.current_server_name || "").trim();
      const effectiveTarget = recordedSubjectServerLabel(uiClient, overrideId)
        || (overrideId || !canUseGlobalServerLabel() ? null : routerTarget || null);

      userServerOverride = controlOverride;

      const nextPreferred = effectiveTarget && effectiveTarget !== "DIRECT" ? String(effectiveTarget).trim() : "";
      if (nextPreferred) {
        preferredServer = nextPreferred;
        rememberAutoTarget(nextPreferred);
      } else if (isAutoOverride(userServerOverride)) {
        preferredServer = lastAutoPreferred || "";
      } else {
        preferredServer = "";
      }

      syncSelectionStateFromOverride();

      setServerCurrentLabel(effectiveTarget);

      updatePowerModeTone();
      updateUserStatus();
      repaintLists();

      return {
        ip: currentClientIp,
        subject_id: currentSubjectId,
        override: userServerOverride,
        preferred: preferredServer,
        effective: {
          target: effectiveTarget,
        },
      };
    } catch (e) {
      if (readId && (readId !== acceptedWhoamiReadId || identityIsUnconfirmed())) return null;
      setText("serversState", t("status.error_prefix", { message: actionMessage(e) }));
      return null;
    }
  }

  function applyServerPingData(data, options) {
    const opts = options || {};
    const srv = (data && data.srv) ? data.srv : {};
    const auto = (data && data.auto) ? data.auto : {};

    const rawRows = (srv.servers || []).map((s) => ({
      name: s.name,
      delay: s.delay,
      status: String(s.status || "unknown"),
      kind: String(s.kind || ""),
    }));
    const allNames = rawRows.map((r) => r.name);
    proxyAllNames = allNames.slice();

    const hiddenUser = (auto.config && auto.config.hidden_user) || [];
    const candidates = (auto.config && auto.config.candidates) || [];

    const visibleAll = filterHidden(allNames, hiddenUser);
    const visibleAllRows = visibleAll.map((name) => rawRows.find((r) => r.name === name)).filter(Boolean);

    const visibleAuto = filterHidden(candidates, hiddenUser).filter((name) => allNames.includes(name));
    const autoRows = visibleAuto.map((name) => rawRows.find((r) => r.name === name)).filter(Boolean);

    fillAutoPicker(autoRows.map((r) => r.name), visibleAllRows);
    fillAllPicker(visibleAllRows);

    if (canUseGlobalServerLabel() && (!currentServerName || currentServerName === "DIRECT")) {
      setServerCurrentLabel(srv.now || "DIRECT");
    } else {
      syncCurrentHighlights();
    }

    if (!opts.skipIpRefresh) {
      loadClientExternalIpPair(userPingConfig, {
        useBackendFallback: true,
        preferBackend: true,
      });
    }
    clearDynamicStatus("serversState");
  }

  function isVpnAutoMember(server) {
    return server?.auto_eligible !== false && Boolean(server?.preferences?.vpn_auto);
  }

  function isSelectableServer(server) {
    return window.FwrouterUserServers?.isSelectableTargetServer?.(server) !== false;
  }

  function buildServerPingDataFromServers(servers) {
    const visibleServers = (Array.isArray(servers) ? servers : [])
      .filter((server) => server && String(server.server_id || "").trim())
      .filter(isSelectableServer)
      .filter((server) => !String(server.server_id || "").startsWith("virtual:"))
      .filter((server) => Boolean(server?.preferences?.global_list) !== false);

    return {
      srv: {
        now: currentServerName,
        servers: visibleServers.map((server) => ({
          name: String(server.server_name || server.server_id || ""),
          delay: typeof server?.topology?.effective_latency_ms === "number"
            ? server.topology.effective_latency_ms
            : null,
          status: window.FwrouterUserServers?.projectCanonicalHealth(server?.topology) || "unknown",
          server_id: String(server.server_id || ""),
          kind: String(server.kind || ""),
        })),
      },
      auto: {
        config: {
          candidates: visibleServers
            .filter((server) => isVpnAutoMember(server))
            .map((server) => String(server.server_name || server.server_id || "")),
          hidden_user: [],
        },
      },
    };
  }

  async function loadServersWithPingData(liveMeasure = false) {
    clearDynamicStatus("serversState");
    pingLoading = true;
    repaintLists();

    try {
      clearDynamicStatus("serversState");

      const serversData = dataStore
        ? await dataStore.getServers()
        : await fetchApiV2("/servers?inventory_state=active&limit=1000", { cache: "no-store" });

      const servers = Array.isArray(serversData.servers) ? serversData.servers : [];
      knownServers = servers.slice();

      const visibleServers = servers
        .filter((server) => server && String(server.server_id || "").trim())
        .filter(isSelectableServer)
        .filter((server) => !String(server.server_id || "").startsWith("virtual:"))
        .filter((server) => Boolean(server?.preferences?.global_list) !== false);

      const srv = {
        now: currentServerName,
        servers: visibleServers.map((server) => {
          const delay = typeof server?.topology?.effective_latency_ms === "number"
            ? server.topology.effective_latency_ms
            : null;
          return {
            name: String(server.server_name || server.server_id || ""),
            delay,
            status: window.FwrouterUserServers?.projectCanonicalHealth(server?.topology) || "unknown",
            server_id: String(server.server_id || ""),
            kind: String(server.kind || ""),
          };
        }),
      };

      const auto = {
        config: {
          candidates: visibleServers
            .filter((server) => isVpnAutoMember(server))
            .map((server) => String(server.server_name || server.server_id || "")),
          hidden_user: [],
        },
      };

      return { srv, auto };
    } catch (e) {
      setText("serversState", t("status.error_prefix", { message: actionMessage(e) }));
      throw e;
    } finally {
      pingLoading = false;
      repaintLists();
    }
  }

  async function runUserManualCheck(scope, button) {
    manualCheckScope = scope;
    repaintLists();
    await window.FwrouterUIAction.runAction({
      id: `user.global.manual_check.${scope}`,
      button,
      scope: button,
      resultTarget: button,
      messageTarget: el("userManualCheckState"),
      disable: [button],
      pendingMessage: "manual_check.loading",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: () => fetchApiV2("/servers/manual-check", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope, checked_by: "user_ui", timeout_ms: Number(userPingConfig.timeout_ms || 2500) }),
      }),
      refresh: async (response) => {
        const result = response?.manual_check || {};
        const aggregate = result.members || {};
        const groups = result.groups || {};
        dataStore?.invalidate?.(["servers"]);
        await loadServersBasic({ skipIpRefresh: true });
        setDynamicStatus("userManualCheckState", "manual_check.global_summary", {
          groups: Number(groups.total || 0), members: Number(aggregate.total || 0),
          failed: Number(aggregate.failed || 0),
        });
        return { resultTarget: button };
      },
    }).finally(() => {
      manualCheckScope = "";
      repaintLists();
    });
  }

  async function loadServersBasic(opts) {
    const options = opts || {};

    try {
      const serversData = dataStore
        ? await dataStore.getServers()
        : await fetchApiV2("/servers?inventory_state=active&limit=1000", { cache: "no-store" });
      const servers = Array.isArray(serversData.servers) ? serversData.servers : [];
      knownServers = servers.slice();

      const visibleServers = servers
        .filter((server) => server && String(server.server_id || "").trim())
        .filter(isSelectableServer)
        .filter((server) => !String(server.server_id || "").startsWith("virtual:"))
        .filter((server) => Boolean(server?.preferences?.global_list) !== false);
      const rawAll = visibleServers.map((server) => String(server.server_name || server.server_id || ""));
      proxyAllNames = rawAll.slice();

      const hiddenUser = [];
      const candidates = visibleServers
        .filter((server) => isVpnAutoMember(server))
        .map((server) => String(server.server_name || server.server_id || ""));

      const allNames = filterHidden(rawAll, hiddenUser);
      const autoNamesLocal = filterHidden(candidates, hiddenUser).filter((name) => rawAll.includes(name));

      fillAutoPicker(autoNamesLocal, visibleServers.map((server) => ({
        name: String(server.server_name || server.server_id || ""),
        delay: null,
        status: "unknown",
        kind: String(server.kind || ""),
      })));
      fillAllPicker(visibleServers.map((server) => ({
        name: String(server.server_name || server.server_id || ""),
        delay: null,
        status: "unknown",
        kind: String(server.kind || ""),
      })));

      await loadUserServerOverride();

      applyServerPingData(buildServerPingDataFromServers(servers), {
        skipIpRefresh: Boolean(options.skipIpRefresh),
      });

      repaintLists();
    } catch (e) {
      setText("serversState", t("status.error_prefix", { message: actionMessage(e) }));
    }
  }

  async function loadServersWithPing(liveMeasure = true) {
    const data = await loadServersWithPingData(liveMeasure);
    applyServerPingData(data);
    await loadUserServerOverride();
    return data;
  }

  function bindServerPingSync() {
    if (!window.FwrouterPingSelect?.onServerPingUpdated) return;
    window.FwrouterPingSelect.onServerPingUpdated((detail) => {
      if ((document.documentElement.dataset.view || "user") !== "user") return;
      if (!userBootstrapped || pingLoading) return;
      if (String(detail?.source || "") === "user") return;
      loadServersWithPing(false).catch(() => {});
    });
  }

  function currentSelectionToTarget() {
    const autoSelectedNow = String(serverPicker?.getValue() || activeAutoValue || "");
    const allSelectedNow = String(allServersPicker?.getValue() || activeAllValue || "");

    activeAutoValue = autoSelectedNow;
    activeAllValue = allSelectedNow;

    if (activeSource === "all") {
      const selected = String(allSelectedNow || "");
      if (!selected || selected === "__empty__") return "";
      return selected;
    }

    const selected = String(autoSelectedNow || "");
    if (!selected || selected === "__empty__") return "";
    if (!proxyAllNames.includes(selected)) return "";

    rememberAutoTarget(selected);

    return selected;
  }

  async function applyTarget(target) {
    await loadCurrentWhoami();

    if (!currentSubjectId) {
      throw new Error(t("user.error.device_not_detected"));
    }
    if (isUserPowerLockedByAdmin()) {
      updatePowerModeTone();
      throw new Error(t("user.power.admin_locked"));
    }

    const normalizedTarget = String(target || "").trim();

    if (normalizedTarget === "VPN-AUTO") {
      const response = await fetchApiV2(`/subjects/${encodeURIComponent(currentSubjectId)}/server-override`, {
        method: "DELETE",
      });
      return { response, normalizedTarget, serverName: "VPN-AUTO" };
    } else {
      const server = getKnownServerByName(target);
      if (!server || !server.server_id) {
        throw new Error(t("user.error.server_not_found"));
      }

      const response = await fetchApiV2(`/subjects/${encodeURIComponent(currentSubjectId)}/server-override`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          server_id: String(server.server_id),
          requested_by: "ui",
          actor_scope: "user",
          run_now: false,
        }),
      });
      return { response, normalizedTarget, serverName: String(server.server_name || target || "") };
    }
  }

  async function forceRefreshIpsAfterSwitch() {
    const maxAttempts = 4;
    const sleepMs = 1000;
    let last = { directIp: "", vpnIp: "" };

    setText("serverCurrentIpDirect", "");
    setText("serverCurrentIpVpn", "");

    for (let i = 0; i < maxAttempts; i += 1) {
      const lastTry = i === maxAttempts - 1;

      setDynamicStatus("serversState", "status.updating_ip");

      last = await loadClientExternalIpPair(userPingConfig, {
        cacheBust: true,
        keepCurrentOnFail: false,
        useBackendFallback: false,
      });

      const hasDirect = Boolean(last.directIp);
      const hasVpn = Boolean(last.vpnIp);

      if (hasDirect && hasVpn) {
        clearDynamicStatus("serversState");
        return true;
      }

      if (!lastTry) {
        await new Promise((resolve) => window.setTimeout(resolve, sleepMs));
      }
    }

    setText("serversState", t("status.warning_prefix", { message: t("user.warning.ip_pair_failed") }));
    return false;
  }

  function currentPowerSelectionTarget() {
    if (!currentSubjectId || identityIsUnconfirmed() || currentSubjectServerId === null) return "";
    if (currentSubjectServerId !== "") {
      return effectiveStateOf(currentSubject)?.server_override?.apply_state === "clean" ? "VPN-AUTO" : "";
    }
    return currentSelectionToTarget() || getRememberedAutoTarget() || currentServerName || activeAllValue || activeAutoValue;
  }

  async function onPowerClick() {
    if (powerApplyInFlight) return;
    if (isUserPowerLockedByAdmin()) {
      setText("serversState", t("status.warning_prefix", { message: t("user.power.admin_locked") }));
      updatePowerModeTone();
      return;
    }

    powerApplyInFlight = true;
    clearDynamicStatus("serversState");

    const power = el("powerConnect");

    const target = currentPowerSelectionTarget();

    if (!target || target === "__empty__" || (target !== "VPN-AUTO" && !proxyAllNames.includes(target))) {
      setText("serversState", t("status.error_prefix", { message: t("user.error.no_available_server") }));
      powerApplyInFlight = false;
      return;
    }

    await window.FwrouterUIAction.runAction({
      id: "user.power.apply_target",
      button: power,
      scope: power,
      resultTarget: power || el("serversState"),
      messageTarget: el("serversState"),
      disable: [power],
      pendingMessage: "status.applying",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: async () => applyTarget(target),
      job: (result) => result?.response?.job?.job_id,
      onProgress: (status) => status === "queued" ? "status.queued" : "status.applying",
      confirm: async (result) => {
        if (result?.normalizedTarget === "VPN-AUTO") {
          await waitForAppliedState(() => loadUserServerOverride({ force: true }), () => isAutoOverride(userServerOverride || "VPN-AUTO"));
          return;
        }
        await waitForAppliedState(
          () => loadUserServerOverride({ force: true }),
          () => !isAutoOverride(userServerOverride || "") && String(userServerOverride || "") === String(result?.serverName || target || "")
        );
        rememberAutoTarget(String(result?.serverName || target || ""));
      },
      refresh: async () => {
        dataStore?.invalidate?.(["routerSummary", "servers", "externalIp"]);
        clearDynamicStatus("serversState");
        await forceRefreshIpsAfterSwitch();
        power?.classList.remove("is-pressing");
        if (power) {
          window.requestAnimationFrame(() => power.classList.add("is-pressing"));
          window.setTimeout(() => power.classList.remove("is-pressing"), 620);
        }
        await loadServersBasic({ skipIpRefresh: true });
      },
    }).catch(() => {}).finally(() => {
      powerApplyInFlight = false;
    });
  }

  async function loadRouting(options) {
    const opts = options || {};
    try {
      const { subject } = await loadCurrentWhoami({ force: Boolean(opts.force) });
      const uiClient = subject || await loadCurrentUiClient();
      const effectiveState = effectiveStateOf(uiClient);
      currentAdminMode = uiClient ? adminModeOf(uiClient) : "GLOBAL";
      const appliedMode = String(uiClient?.applied_mode || uiClient?.desired_mode || "GLOBAL").toUpperCase();
      const effectiveMode = String(uiClient?.effective_mode || effectiveState.effective_mode || "").toUpperCase();
      currentUserModeSource = String(uiClient?.mode_source || effectiveState.mode_source || (appliedMode === "GLOBAL" ? "GLOBAL" : "USER_OVERRIDE")).toUpperCase();
      const displayMode = appliedMode === "GLOBAL"
        ? (effectiveMode || "SELECTIVE")
        : (appliedMode === "DISABLED" ? "DIRECT" : appliedMode);
      currentUserMode = resolveUserMode(displayMode);
      setSelectValue("globalMode", currentUserMode, "SELECTIVE");
      syncModeSegment();
      clearDynamicStatus("routingState");
    } catch (e) {
      setText("routingState", t("status.error_prefix", { message: actionMessage(e) }));
    }
  }

  async function saveUserMode(mode) {
    const safe = resolveUserMode(mode || el("globalMode")?.value || currentUserMode);
    const controls = [
      el("modeDirectBtn"),
      el("modeSelectiveBtn"),
      el("modeTunnelBtn"),
      el("modeGlobalBtn"),
    ];
    const activeControl = controls.find((node) => String(node?.dataset?.mode || "").toUpperCase() === safe) || null;
    const scopeNode = el("modeSeg") || activeControl;

    await loadCurrentWhoami();

    if (!currentSubjectId) {
      setText("routingState", t("status.error_prefix", { message: t("user.error.device_not_detected") }));
      return;
    }
    if (isUserModeLockedByAdmin()) {
      syncModeSegment();
      setText("routingState", t("status.warning_prefix", { message: t("user.mode.admin_locked") }));
      return;
    }

    await window.FwrouterUIAction.runAction({
      id: "user.mode.save",
      button: activeControl,
      scope: scopeNode,
      resultTarget: scopeNode,
      messageTarget: el("routingState"),
      disable: controls,
      pendingMessage: "status.saving",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: async () => {
        if (activeControl) activeControl.classList.add("is-pending-target");
        return fetchApiV2(`/subjects/${encodeURIComponent(currentSubjectId)}/mode`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            mode: safe.toLowerCase(),
            actor_scope: "user",
            requested_by: "ui",
            run_now: false,
          }),
        });
      },
      job: (action) => action?.job?.job_id,
      onProgress: (status) => status === "queued" ? "status.queued" : "status.applying",
      confirm: async () => waitForAppliedState(
        () => loadRouting({ force: true }),
        () => currentUserMode === safe && String(currentUserModeSource || "").trim().toUpperCase() === "USER_OVERRIDE"
      ),
      refresh: async () => {
        dataStore?.invalidate?.(["routerSummary", "externalIp"]);
        clearDynamicStatus("routingState");
      },
    }).catch(() => {}).finally(() => {
      if (activeControl) activeControl.classList.remove("is-pending-target");
      syncModeSegment();
    });
  }

  async function switchUserMode(mode) {
    const safe = resolveUserMode(mode);
    const select = el("globalMode");

    if (!select) return;
    if (isUserModeLockedByAdmin()) {
      syncModeSegment();
      setText("routingState", t("status.warning_prefix", { message: t("user.mode.admin_locked") }));
      return;
    }

    if (select.value !== safe) {
      select.value = safe;
      select.dispatchEvent(new Event("change", { bubbles: true }));
    }

    await saveUserMode(safe);

    try {
      setDynamicStatus("serversState", "status.updating_ip");

      await loadClientExternalIpPair(userPingConfig, {
        cacheBust: true,
        keepCurrentOnFail: false,
        useBackendFallback: false,
      });

      clearDynamicStatus("serversState");
    } catch (_) {
      setText("serversState", t("status.warning_prefix", { message: t("user.warning.ip_after_mode_failed") }));
    }
  }

  async function resetUserModeToGlobal() {
    const controls = [
      el("modeDirectBtn"),
      el("modeSelectiveBtn"),
      el("modeTunnelBtn"),
      el("modeGlobalBtn"),
    ];
    const activeControl = el("modeGlobalBtn");
    const scopeNode = el("modeSeg") || activeControl;

    await loadCurrentWhoami();

    if (!currentSubjectId) {
      setText("routingState", t("status.error_prefix", { message: t("user.error.device_not_detected") }));
      return;
    }
    if (isUserModeLockedByAdmin()) {
      syncModeSegment();
      setText("routingState", t("status.warning_prefix", { message: t("user.mode.admin_locked") }));
      return;
    }
    if (String(currentUserModeSource || "").trim().toUpperCase() === "GLOBAL") {
      syncModeSegment();
      return;
    }

    await window.FwrouterUIAction.runAction({
      id: "user.mode.reset_global",
      button: activeControl,
      scope: scopeNode,
      resultTarget: scopeNode,
      messageTarget: el("routingState"),
      disable: controls,
      pendingMessage: "user.mode.returning_global",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: async () => {
        if (activeControl) activeControl.classList.add("is-pending-target");
        return fetchApiV2(
          `/subjects/${encodeURIComponent(currentSubjectId)}/mode?requested_by=ui&run_now=false`,
          { method: "DELETE" }
        );
      },
      job: (action) => action?.job?.job_id,
      onProgress: (status) => status === "queued" ? "status.queued" : "user.mode.returning_global",
      confirm: async () => waitForAppliedState(() => loadRouting({ force: true }), () => String(currentUserModeSource || "").trim().toUpperCase() === "GLOBAL"),
      refresh: async () => {
        dataStore?.invalidate?.(["routerSummary", "externalIp"]);
        clearDynamicStatus("routingState");
        try {
          setDynamicStatus("serversState", "status.updating_ip");
          await loadClientExternalIpPair(userPingConfig, {
            cacheBust: true,
            keepCurrentOnFail: false,
            useBackendFallback: false,
          });
          clearDynamicStatus("serversState");
        } catch (_) {
          setText("serversState", t("status.warning_prefix", { message: t("user.warning.ip_after_mode_failed") }));
        }
      },
    }).catch(() => {}).finally(() => {
      if (activeControl) activeControl.classList.remove("is-pending-target");
      syncModeSegment();
    });
  }

  async function refreshRuntimeOnReturn() {
    if (document.hidden || runtimePollBusy) return;
    if ((document.documentElement.dataset.view || "") !== "user") return;
    if (document.querySelector("#user-top .is-pending-scope, #user-top .is-pending")) return;
    const now = Date.now();
    if (now - runtimeRefreshLastAt < RUNTIME_REFRESH_MIN_INTERVAL_MS) return;

    runtimePollBusy = true;
    runtimeRefreshLastAt = now;
    try {
      await Promise.allSettled([
        loadRouting(),
        loadUserServerOverride(),
      ]);
    } finally {
      runtimePollBusy = false;
    }
  }

  function bindRuntimeRefreshOnReturn() {
    window.addEventListener("focus", refreshRuntimeOnReturn);
    window.addEventListener("pageshow", refreshRuntimeOnReturn);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) refreshRuntimeOnReturn();
    });
  }

  function wire() {
    if (userBootstrapped) return;
    userBootstrapped = true;
    userPingConfig = getUserPingConfig();

    const serverSelect = el("serverSelect");

    if (serverSelect && window.FwrouterPingSelect) {
      serverPicker = window.FwrouterPingSelect.createTablePicker({
        root: serverSelect,
        placeholder: "VPN-auto",
        alwaysOpen: true,
        columns: userServerColumns(),
      });

      serverSelect.addEventListener("change", () => {
        activeSource = "auto";
        activeAutoValue = serverPicker?.getValue() || "";

        if (activeAutoValue && activeAutoValue !== "__empty__") {
          rememberAutoTarget(activeAutoValue);
          preferredServer = activeAutoValue;
        }

        activeAllValue = "";
        allServersPicker?.setValue("");
        syncCurrentHighlights();
      });
    }

    const allServersSelect = el("allServersSelect");

    if (allServersSelect && window.FwrouterPingSelect) {
      allServersPicker = window.FwrouterPingSelect.createTablePicker({
        root: allServersSelect,
        placeholder: t("user.placeholder.all_servers"),
        alwaysOpen: true,
        columns: userServerColumns(),
      });

      allServersSelect.addEventListener("change", () => {
        activeSource = "all";
        activeAllValue = allServersPicker?.getValue() || "";
        activeAutoValue = lastAutoPreferred || preferredServer || currentServerName || "";

        if (activeAutoValue) serverPicker?.setValue(activeAutoValue);

        syncCurrentHighlights();
      });
    }

    el("modeDirectBtn")?.addEventListener("click", () => switchUserMode("DIRECT"));
    el("modeSelectiveBtn")?.addEventListener("click", () => switchUserMode("SELECTIVE"));
    el("modeTunnelBtn")?.addEventListener("click", () => switchUserMode("VPN"));
    el("modeGlobalBtn")?.addEventListener("click", () => resetUserModeToGlobal());
    el("globalMode")?.addEventListener("change", syncModeSegment);

    el("powerConnect")?.addEventListener("click", onPowerClick);

    const powerBtn = el("powerConnect");

    if (powerBtn && window.IntersectionObserver) {
      const observer = new IntersectionObserver((entries) => {
        const hit = entries && entries[0];
        powerInView = Boolean(hit && hit.isIntersecting && hit.intersectionRatio > 0.25);
        updatePowerWorkingState();
      }, { threshold: [0, 0.25, 0.5, 1] });

      observer.observe(powerBtn);
    }

    document.addEventListener("visibilitychange", updatePowerWorkingState);

    const bindAccordionAction = (id, handler) => {
      const btn = el(id);
      if (!btn) return;

      btn.addEventListener("click", (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        handler();
      });
    };

    bindAccordionAction("vpnAutoReloadBtn", () => {
      loadServersBasic();
    });

    bindAccordionAction("allServersReloadBtn", () => {
      loadServersBasic();
    });

    bindAccordionAction("vpnAutoPingBtn", () => {
      runUserManualCheck("user_vpn_auto", el("vpnAutoPingBtn"))
        .catch((e) => setText("serversState", t("status.error_prefix", { message: actionMessage(e) })));
    });

    bindAccordionAction("allServersPingBtn", () => {
      runUserManualCheck("user_global", el("allServersPingBtn"))
        .catch((e) => setText("serversState", t("status.error_prefix", { message: actionMessage(e) })));
    });

    Promise.allSettled([
      loadRouting(),
      loadServersBasic(),
    ]);

    syncModeSegment();
    updateUserStatus();
    updatePowerModeTone();
    bindRuntimeRefreshOnReturn();
    bindServerPingSync();
  }

  document.addEventListener("fwrouter:view", (event) => {
    const view = event && event.detail ? event.detail.view : "";
    if (view === "user") wire();
  });

  function applyUserRoutingSummary(router) {
    if ((document.documentElement.dataset.view || "") !== "user" || powerApplyInFlight) return;
    const provenance = el("userCurrentProvenance");
    const inheritsGlobal = currentUserModeSource === "GLOBAL";
    if (!canUseGlobalServerLabel() || (currentUserMode === "DIRECT" && !inheritsGlobal)) {
      if (provenance) { provenance.hidden = true; provenance.textContent = ""; }
      return;
    }
    const mode = String(router.global_mode || "").toUpperCase();
    const label = mode === "DIRECT" && inheritsGlobal
      ? "DIRECT"
      : String(router.current_server_name || t("routing.server_name_unavailable"));
    setServerCurrentLabel(label);
    window.FwrouterUI.renderCurrentAutoProvenance(provenance, router, currentUserMode);
  }

  window.FwrouterUI?.subscribeVisibleRouterSummary?.(applyUserRoutingSummary);

  document.addEventListener("fwrouter:locale", () => {
    if ((document.documentElement.dataset.view || "user") !== "user") return;
    syncModeSegment();
    updateUserStatus();
    updatePowerModeTone();
    const latestRouter = window.FwrouterUI?.currentRouterSummary?.();
    if (latestRouter) applyUserRoutingSummary(latestRouter);
    serverPicker?.setColumns?.(userServerColumns());
    allServersPicker?.setColumns?.(userServerColumns());
    allServersPicker?.setPlaceholder?.(t("user.placeholder.all_servers"));
    repaintLists();
  });
})();
