// admin.js — admin panel: autolist, devices, selective defaults
(function () {
  const el = (id) => document.getElementById(id);
  const t = (key, params) => window.FwrouterI18n?.t(key, params) || key;
  const AUTO_REFRESH_MIN_INTERVAL_MS = 2000;

  const {
    fetchJson,
    fetchApiV2,
    actionMessage,
    waitForAppliedState,
    escapeHtml,
    setText,
    setDynamicStatus,
    clearDynamicStatus,
  } = window.FwrouterUI;
  const dataStore = window.FwrouterDataStore || null;
  const {
    compactModeLabel: modeLabel,
    compactSourceLabel: sourceLabel,
    subjectAliasPayload,
    subjectAliasConfirmed,
    subjectModeRejected,
  } = window.FwrouterLabels;
  const {
    adminDeviceMode,
    adminDeviceModeOptions,
    splitDevices,
    renderAdminDeviceRows,
    renderAdminVlessClientsHtml,
  } = window.FwrouterAdminDevices;
  const {
    renderAdminServerName,
    renderAutolistTableHtml,
  } = window.FwrouterAdminAutolist;

  function setSelectValue(id, value, fallback) {
    const node = el(id);
    if (!node) return;

    const next = (value || fallback || "").toUpperCase();
    node.value = next || (fallback || "");

    if (node.value !== next && fallback) {
      node.value = fallback;
    }
  }

  function enhanceAdminSelects(root) {
    if (!window.FwrouterLiquidSelect) return;

    const scope = root || el("admin-top") || document;
    window.FwrouterLiquidSelect.refresh(scope);
  }

  function isInteractiveTarget(target) {
    return Boolean(
      target &&
      target.closest(
        [
          "button",
          "input",
          "select",
          "textarea",
          "label",
          "a",
          ".server-switch",
          ".lg-select",
          ".picklist__badge",
        ].join(", ")
      )
    );
  }

  let adminDevicesTab = "lan";
  let adminDevicesData = [];
  let adminVlessClients = [];
  let adminDevicesLoaded = false;
  let adminVlessLoaded = false;
  let adminClientDisplaySettings = {
    system_visibility: {
      lan: true,
      external_network_source: true,
      vless_client: true,
      docker: true,
      host: true,
    },
    show_inactive: false,
    show_internal_vless: false,
    subject_traffic_preferences: {},
  };
  let currentRouterSelfSubjectId = "";
  let adminBootstrapped = false;
  let adminAutoRefreshBusy = false;
  let adminAutoRefreshLastAt = 0;
  let adminVpnAutoExclusiveSourceRef = "";
  let adminVpnAutoExclusiveSourceLabel = "";

  const EXTERNAL_NETWORK_HOST_SUFFIX = "";
  const devVlessClientsStorageKey = "fwrouter.dev.vlessClients";
  const UI_AUTOLIST_CONFIG_KEY = "fwrouter.ui.autolistConfig.v1";
  const GLOBAL_FIXED_TARGET_KINDS = new Set(["vpn_server", "custom_https_proxy"]);

  function cleanHostname(name) {
    if (!name) return "";

    let n = String(name).trim().replace(/\.$/, "");

    if (EXTERNAL_NETWORK_HOST_SUFFIX && n.endsWith(EXTERNAL_NETWORK_HOST_SUFFIX)) {
      return n.slice(0, -EXTERNAL_NETWORK_HOST_SUFFIX.length);
    }

    if (EXTERNAL_NETWORK_HOST_SUFFIX && n.endsWith(EXTERNAL_NETWORK_HOST_SUFFIX + ".")) {
      return n.slice(0, -(EXTERNAL_NETWORK_HOST_SUFFIX.length + 1));
    }

    return n;
  }

  function isGlobalFixedTargetKind(kind) {
    return GLOBAL_FIXED_TARGET_KINDS.has(String(kind || ""));
  }

  let currentCandidates = [];
  let currentEffectiveCandidates = [];
  let currentHiddenUser = [];
  let currentPriorities = {};
  let autolistServers = [];
  let autolistServerMeta = new Map();
  let autolistDelays = new Map();
  let autolistStatuses = new Map();
  let manualCheckPending = false;
  const preferenceEdits = new Map();
  let catalogRead = 0;
  let savingPreferences = false;
  let preferenceIssue = null;
  let autolistSortKey = "";
  let autolistSortDir = "asc";
  let adminCurrentMode = "SELECTIVE";
  let adminCurrentProxy = "";
  let adminCurrentServerId = "";
  let adminServerMode = "";
  let adminCurrentSource = "global";
  let autolistSaveTimer = null;

  let selectedAutolistServerKey = "";
  let activatingAutolistServerKey = "";
  const expandedTopologyServerIds = new Set();

  function resolveMode(value) {
    const mode = String(value || "").toUpperCase();
    if (mode === "DIRECT" || mode === "SELECTIVE" || mode === "VPN") return mode;
    return "SELECTIVE";
  }

  function setDevVlessClients(items) {
    try {
      window.localStorage.setItem(devVlessClientsStorageKey, JSON.stringify(items || []));
    } catch (_) {
      // ignore localStorage errors
    }
  }

  function getUiAutolistConfig() {
    const fallback = {
      group: "PROXY",
      url: "https://cp.cloudflare.com/generate_204",
      ip_check_direct_url: "https://api64.ipify.org?format=json",
      ip_check_vpn_url: "https://api64.ipify.org?format=json",
      timeout_ms: 2500,
      cooldown_sec: 900,
      min_interval_sec: 300,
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

  function setUiAutolistConfig(next) {
    const merged = {
      ...getUiAutolistConfig(),
      ...(next && typeof next === "object" ? next : {}),
    };
    try {
      window.localStorage.setItem(UI_AUTOLIST_CONFIG_KEY, JSON.stringify(merged));
    } catch (_) {
      // ignore storage errors
    }
    return merged;
  }

  function getVlessClientId(item) {
    return String(
      item?.id ||
      item?.uuid ||
      item?.client_id ||
      item?.email ||
      item?.name ||
      ""
    ).trim();
  }

  async function resetAutolistManualServer(triggerNode) {
    if (activatingAutolistServerKey) return;

    const applyButton = triggerNode || el("autolistApplyCurrent");
    activatingAutolistServerKey = selectedAutolistServerKey || adminCurrentProxy || "";
    renderAutolistServers();

    await window.FwrouterUIAction.runAction({
      id: "admin.autolist.reset_manual_server",
      button: applyButton,
      scope: applyButton,
      resultTarget: applyButton || el("autolistState"),
      messageTarget: el("adminVpnState"),
      disable: [applyButton],
      pendingMessage: "admin.status.return_auto",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2("/routing/global/fixed-server?confirm_switch=true&requested_by=ui", {
        method: "DELETE",
      }),
      confirm: async () => waitForAppliedState(async () => {
        dataStore?.invalidate?.(["routerSummary", "servers"]);
        await loadAdminVpnOverview({ silent: true, force: true });
      }, () => window.FwrouterAdminAutolist.isConfirmedGlobalAuto(adminServerMode, adminCurrentSource)),
      refresh: async () => {
        dataStore?.invalidate?.(["routerSummary", "servers"]);
        setAdminStatus("");
        await loadAdminVpnOverview({ silent: true, force: true });
        await loadAutolist({ liveMeasure: false, skipOverview: true });
      },
    }).catch(() => {}).finally(() => {
      activatingAutolistServerKey = "";
      renderAutolistServers();
    });
  }

  function ensureAdminGlobalPills() {
    let node = el("adminGlobalPills");
    if (node) return node;

    const title = el("adminServerCurrent");
    const status = el("adminGlobalStatus");
    if (!title || !status || !title.parentElement) return null;

    node = document.createElement("div");
    node.id = "adminGlobalPills";
    node.className = "admin-global-meta-pills";

    title.parentElement.insertBefore(node, status);
    return node;
  }

  function setAdminStatus(txt) {
    const value = String(txt || "").trim();
    if (value && value.startsWith("error:")) {
      setText("adminVpnState", value);
      return;
    }
    setText("adminVpnState", "");
  }

  function syncAdminModeSeg(mode) {
    const safe = resolveMode(mode || adminCurrentMode);

    el("adminModeDirectBtn")?.classList.toggle("is-active", safe === "DIRECT");
    el("adminModeSelectiveBtn")?.classList.toggle("is-active", safe === "SELECTIVE");
    el("adminModeTunnelBtn")?.classList.toggle("is-active", safe === "VPN");

    adminCurrentMode = safe;
  }

  function updateAdminCurrentView(proxyNow, mode, source, serverId, serverMode, options) {
    const opts = options || {};
    const current = String(proxyNow || "DIRECT");
    const rawSource = String(source || "").trim().toLowerCase();
    const safeSource = sourceLabel(source);
    const safeMode = modeLabel(resolveMode(mode));

    adminCurrentProxy = current;
    adminCurrentServerId = String(serverId || "");
    adminServerMode = String(serverMode || "").toUpperCase();
    adminCurrentSource = rawSource || "global";

    const title = el("adminServerCurrent");
    if (title) {
      title.innerHTML = renderAdminServerName(current);
    }

    const pills = ensureAdminGlobalPills();
    if (pills) {
      const modeClass = resolveMode(mode).toLowerCase();
      pills.innerHTML = `
        <span class="admin-meta-pill admin-meta-pill--success">${escapeHtml(t("admin.status.active"))}</span>
        <span class="admin-meta-pill admin-meta-pill--info">${escapeHtml(safeSource)}</span>
        <span class="admin-meta-pill admin-meta-pill--mode admin-meta-pill--mode-${escapeHtml(modeClass)}">${escapeHtml(safeMode)}</span>
      `;
    }

    setText("adminProxyNow", current);

    const status = el("adminGlobalStatus");
    if (status) {
      status.textContent = t("admin.status.global", { mode: safeMode, source: safeSource });
    }

    if (!opts.skipAutolist) renderAutolistServers();
    else window.FwrouterAdminAutolist?.patchCurrentServerRows?.(el("autoServerTable"), resolveMode(mode) === "DIRECT" ? "" : adminCurrentServerId);
  }

  async function loadAdminVpnOverview(options) {
    const opts = options || {};
    const silent = Boolean(opts.silent);
    const force = Boolean(opts.force);

    if (!silent) setAdminStatus(t("status.updating"));

    try {
      const summaryData = dataStore
        ? await dataStore.getRouterSummary({ force })
        : await fetchApiV2("/ui/router-summary", { cache: "no-store" });
      const router = summaryData.router || {};
      const mode = resolveMode(String(router.global_mode || "SELECTIVE"));
      const backendProxyNow = mode === "DIRECT"
        ? "DIRECT"
        : window.FwrouterLabels.safeHumanServerLabel(router.current_server_name);
      // The router summary is the authoritative persisted routing projection.
      // A development localStorage override can be stale after auto selection
      // or restart and must not change the displayed source or active server.
      const proxyNow = backendProxyNow;
      const source = String(router.current_server_source || "auto");

      updateAdminCurrentView(proxyNow, mode, source, router.current_server_id, router.server_mode);
      window.FwrouterUI.renderCurrentAutoProvenance(el("adminCurrentProvenance"), router, mode);
      syncAdminModeSeg(mode);
      setAdminStatus("");
    } catch (e) {
      setAdminStatus(t("status.error_prefix", { message: actionMessage(e) }));
    }
  }

  async function saveAdminGlobalMode(mode) {
    clearDynamicStatus("adminSelectiveDenial");
    const next = resolveMode(mode);
    const controls = [
      el("adminModeDirectBtn"),
      el("adminModeSelectiveBtn"),
      el("adminModeTunnelBtn"),
    ];
    const activeControl = controls.find((node) => String(node?.dataset?.mode || "").toUpperCase() === next) || null;
    const scopeNode = el("adminModeSeg") || activeControl;

    await window.FwrouterUIAction.runAction({
      id: "admin.global_mode.save",
      button: activeControl,
      scope: scopeNode,
      resultTarget: scopeNode,
      messageTarget: el("adminVpnState"),
      disable: controls,
      pendingMessage: "status.saving",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: async () => {
        if (activeControl) activeControl.classList.add("is-pending-target");
        return fetchApiV2("/routing/global", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            mode: next.toLowerCase(),
            requested_by: "ui",
            run_now: false,
          }),
        });
      },
      job: (action) => action?.job?.job_id,
      onProgress: (status) => status === "queued" ? "status.queued" : "status.applying",
      confirm: async () => waitForAppliedState(
        () => loadAdminVpnOverview({ silent: true, force: true }),
        () => adminCurrentMode === next
      ),
      refresh: async () => {
        dataStore?.invalidate?.("routerSummary");
        setAdminStatus("");
      },
    }).catch((error) => {
      if (next !== "SELECTIVE" || error?.code !== "SELECTIVE_ENFORCEMENT_NOT_READY") return;
      // The API envelope and a failed job carry the original failure at different levels.
      const failure = error.job ? error.payload : error.payload?.error;
      const dnsOnly = failure?.code === error.code
        && failure.message === "Selective routing is blocked because dnsmasq readiness for domain rules is unconfirmed.";
      setDynamicStatus("adminSelectiveDenial", dnsOnly
        ? "admin.action.selective_dns_unconfirmed" : "admin.action.selective_not_ready");
    }).finally(() => {
      if (activeControl) activeControl.classList.remove("is-pending-target");
    });
  }

  function sortedAutolistServers() {
    const list = autolistServers.slice();
    const priorityOf = (name) => {
      const text = String(name || "").trim().toLowerCase();
      if (text === "proxy6") return -10;
      if (text.startsWith("proxy ")) return -5;
      return 0;
    };

    if (!autolistSortKey) {
      return list.sort((left, right) => {
        const l = priorityOf(left);
        const r = priorityOf(right);
        return l !== r ? l - r : left.localeCompare(right, "ru");
      });
    }

    list.sort((left, right) => {
      const priorityDelta = priorityOf(left) - priorityOf(right);
      if (priorityDelta !== 0) {
        return priorityDelta;
      }

      if (autolistSortKey === "name") {
        return autolistSortDir === "asc"
          ? left.localeCompare(right, "ru")
          : right.localeCompare(left, "ru");
      }

      if (autolistSortKey === "ping") {
        const l = autolistDelays.get(left);
        const r = autolistDelays.get(right);
        const lv = (typeof l === "number" && l > 0) ? l : 999999;
        const rv = (typeof r === "number" && r > 0) ? r : 999999;
        return autolistSortDir === "asc" ? lv - rv : rv - lv;
      }

      if (autolistSortKey === "auto") {
        const l = currentEffectiveCandidates.includes(left) ? 1 : 0;
        const r = currentEffectiveCandidates.includes(right) ? 1 : 0;

        if (l !== r) {
          return autolistSortDir === "asc" ? l - r : r - l;
        }

        return left.localeCompare(right, "ru");
      }

      if (autolistSortKey === "priority") {
        const l = currentEffectiveCandidates.includes(left) ? Number(currentPriorities[left] ?? 0) : 9999;
        const r = currentEffectiveCandidates.includes(right) ? Number(currentPriorities[right] ?? 0) : 9999;
        if (l !== r) {
          return autolistSortDir === "asc" ? l - r : r - l;
        }
        return left.localeCompare(right, "ru");
      }

      if (autolistSortKey === "visible") {
        const l = currentHiddenUser.includes(left) ? 0 : 1;
        const r = currentHiddenUser.includes(right) ? 0 : 1;

        if (l !== r) {
          return autolistSortDir === "asc" ? l - r : r - l;
        }

        return left.localeCompare(right, "ru");
      }

      return 0;
    });

    return list;
  }

  function syncAutolistApplyButton() {
    const btn = el("autolistApplyCurrent");
    if (!btn) return;

    const selected = selectedAutolistServerKey || "";
    const hasSelected = Boolean(selected && autolistServers.includes(selected));
    const meta = autolistServerMeta.get(selected) || {};
    const fixedEligible = Boolean(hasSelected && isGlobalFixedTargetKind(meta.kind) && meta.globalList !== false
      && !preferenceEdits.get(selected)?.global_list);
    const isSelectedCurrent = Boolean(selected && selected === adminCurrentServerId);
    const isManualCurrent = adminCurrentSource === "manual";

    const canApply = Boolean(
      hasSelected &&
      fixedEligible &&
      !activatingAutolistServerKey &&
      (!isSelectedCurrent || isManualCurrent)
    );

    btn.disabled = !canApply;

    btn.classList.toggle("is-reset-action", Boolean(hasSelected && isSelectedCurrent && isManualCurrent));
    btn.classList.toggle("is-reset-mode", Boolean(hasSelected && isSelectedCurrent && isManualCurrent));
    btn.classList.toggle("is-vpn-auto-return", Boolean(hasSelected && isSelectedCurrent && isManualCurrent));

    if (activatingAutolistServerKey) {
      btn.title = t("admin.action.switching");
      btn.setAttribute("aria-label", t("admin.action.switching"));
      return;
    }

    if (!selected) {
      btn.title = t("admin.action.choose_server");
      btn.setAttribute("aria-label", t("admin.action.choose_server"));
      return;
    }

    if (!fixedEligible) {
      btn.title = t("admin.action.not_global_fixed");
      btn.setAttribute("aria-label", t("admin.action.not_global_fixed"));
      return;
    }

    if (isSelectedCurrent && isManualCurrent) {
      btn.title = t("admin.action.return_auto");
      btn.setAttribute("aria-label", t("admin.action.return_auto"));
      return;
    }

    if (isSelectedCurrent) {
      btn.title = t("admin.action.already_current");
      btn.setAttribute("aria-label", t("admin.action.already_current"));
      return;
    }

    btn.title = t("admin.action.make_current", { server: selected });
    btn.setAttribute("aria-label", t("admin.action.make_current", { server: selected }));
  }

  const preferenceInputs = "input[data-auto-candidate], input[data-auto-visible], input[data-auto-priority]";

  function preferenceField(input) {
    const { autoCandidate, autoVisible, autoPriority } = input.dataset;
    if (autoCandidate) return [autoCandidate, "vpn_auto"];
    if (autoVisible) return [autoVisible, "global_list"];
    return [autoPriority, "vpn_auto_priority"];
  }

  function canEditPreference(meta, field) {
    if (!meta?.editable) return false;
    if (field === "global_list") return true;
    if (field === "vpn_auto") return !(meta.providerRoot && meta.vpnAutoExcluded);
    return meta.preferences.vpn_auto && !meta.vpnAutoExcluded;
  }

  function priorityPending(id) {
    return Boolean(preferenceEdits.get(id)?.vpn_auto_priority || autolistServerMeta.get(id)?.prioritySubmitted);
  }

  function syncPriorityLock(auto, id) {
    if (!auto || (auto.disabled && !auto.dataset.priorityPending)) return;
    auto.disabled = priorityPending(id);
    auto.dataset.priorityPending = auto.disabled ? "1" : "";
  }

  function projectPreferences() {
    currentCandidates = [];
    currentEffectiveCandidates = [];
    currentHiddenUser = [];
    currentPriorities = Object.create(null);
    for (const [id, meta] of autolistServerMeta) {
      const edits = preferenceEdits.get(id);
      const prefs = meta.preferences;
      const auto = edits?.vpn_auto?.value ?? prefs.vpn_auto;
      let priority = prefs.vpn_auto_priority;
      // Preview Core's defaults, never submit them as manual priorities.
      if (auto && !prefs.vpn_auto && priority === 0 && meta.priorityOrigin !== "manual") priority = 1;
      if (!auto && prefs.vpn_auto && priority === 1 && meta.priorityOrigin === "auto") priority = 0;
      currentPriorities[id] = edits?.vpn_auto_priority?.value ?? priority;
      if (auto) currentCandidates.push(id);
      if (prefs.vpn_auto && meta.autoEligible && !meta.vpnAutoExcluded) currentEffectiveCandidates.push(id);
      if (!(edits?.global_list?.value ?? prefs.global_list)) currentHiddenUser.push(id);
    }
  }

  function renderAutolistServers() {
    const wrap = el("autoServerTable");
    if (!wrap) {
      syncAutolistApplyButton();
      return;
    }

    projectPreferences();
    const prevBody = wrap.querySelector(".server-matrix__body");
    const prevScrollTop = prevBody ? prevBody.scrollTop : 0;

    wrap.classList.add("server-table", "server-table--full");

    wrap.innerHTML = renderAutolistTableHtml(sortedAutolistServers(), {
      currentCandidates,
      currentEffectiveCandidates,
      currentHiddenUser,
      currentPriorities,
      autolistDelays,
      autolistStatuses,
      autolistServerMeta,
      adminCurrentProxy,
      adminCurrentServerId: adminCurrentMode === "DIRECT" ? "" : adminCurrentServerId,
      selectedAutolistServerKey,
      activatingAutolistServerKey,
      pingPending: manualCheckPending,
      sortKey: autolistSortKey,
      sortDir: autolistSortDir,
    });
    wrap.querySelectorAll(preferenceInputs).forEach((input) => {
      const [id, field] = preferenceField(input);
      if (!canEditPreference(autolistServerMeta.get(id), field)
          || (field === "vpn_auto_priority" && preferenceEdits.get(id)?.vpn_auto)) input.disabled = true;
      if (field === "vpn_auto") syncPriorityLock(input, id);
    });

    const exclusiveNotice = el("autolistExclusiveNotice");
    if (exclusiveNotice) {
      const exclusiveActive = Boolean(adminVpnAutoExclusiveSourceRef)
        || Array.from(autolistServerMeta.values()).some((meta) => Boolean(meta.vpnAutoExclusiveSourceRef));
      exclusiveNotice.hidden = !exclusiveActive;
      exclusiveNotice.textContent = exclusiveActive
        ? t("admin.autolist.exclusive_active", { source: adminVpnAutoExclusiveSourceLabel || t("settings.subscription.exclusive.subscription_fallback") })
        : "";
      exclusiveNotice.classList.toggle("is-active", exclusiveActive);
    }

    const nextBody = wrap.querySelector(".server-matrix__body");
    if (nextBody) {
      nextBody.scrollTop = prevScrollTop;
    }

    expandedTopologyServerIds.forEach((serverId) => {
      const toggle = wrap.querySelector(`[data-topology-server="${CSS.escape(serverId)}"]`);
      if (toggle) {
        setTopologyMembersExpanded(serverId, toggle, true);
      }
    });

    syncAutolistApplyButton();
  }

  const topologyMemberReads = new WeakMap();

  async function loadTopologyMembers(serverId, target) {
    const read = Symbol();
    topologyMemberReads.set(target, read);
    target.classList.add("is-loading");
    target.innerHTML = `<div class="admin-server-members__loading" role="status"><span class="ping-spinner" aria-hidden="true"></span>${escapeHtml(t("admin.autolist.members_loading"))}</div>`;
    try {
      const data = await fetchApiV2(`/servers/${encodeURIComponent(serverId)}/members`);
      if (topologyMemberReads.get(target) !== read) return;
      const members = Array.isArray(data?.topology?.members) ? data.topology.members : [];
      target.innerHTML = window.FwrouterAdminAutolist.renderTopologyMembersHtml(members, manualCheckPending);
    } catch (error) {
      if (topologyMemberReads.get(target) !== read) return;
      target.textContent = t("status.error_prefix", { message: actionMessage(error) });
    } finally {
      if (topologyMemberReads.get(target) === read) {
        topologyMemberReads.delete(target);
        target.classList.remove("is-loading");
      }
    }
  }

  function setTopologyMembersExpanded(serverId, toggle, expanded) {
    const target = document.querySelector(`[data-topology-members="${CSS.escape(serverId)}"]`);
    if (!target) return;

    if (!expanded) {
      expandedTopologyServerIds.delete(serverId);
      topologyMemberReads.delete(target);
      target.classList.remove("is-loading");
      target.hidden = true;
      toggle?.setAttribute("aria-expanded", "false");
      return;
    }

    expandedTopologyServerIds.add(serverId);
    target.hidden = false;
    toggle?.setAttribute("aria-expanded", "true");
    loadTopologyMembers(serverId, target);
  }

  function toggleTopologyMembers(serverId, toggle) {
    const target = document.querySelector(`[data-topology-members="${CSS.escape(serverId)}"]`);
    if (!target) return;
    setTopologyMembersExpanded(serverId, toggle, target.hidden);
  }

  async function submitProviderMemberAction(control, action, values) {
    const sourceRef = String(control?.dataset.providerSource || "");
    const target = control?.closest("[data-topology-members]");
    const serverId = String(target?.dataset.topologyMembers || "");
    if (!sourceRef || !target || !serverId) return;
    const revision = Number(control.dataset.providerRevision || 0);
    const payload = {
      action,
      member_id: String(control.dataset.providerMember || ""),
      location_id: String(control.dataset.providerLocation || ""),
      protocol: String(control.dataset.providerProtocol || ""),
      ...(Number.isInteger(revision) && revision > 0 ? { expected_revision: revision } : {}),
      ...(values || {}),
    };
    const status = target.querySelector("[data-provider-action-status]");
    await window.FwrouterUIAction.runAction({
      id: `admin.provider.${action}`,
      button: control,
      scope: target,
      resultTarget: status,
      messageTarget: status,
      disable: [...target.querySelectorAll("button, input")],
      pendingMessage: "status.applying",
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
        dataStore?.invalidate?.(["servers", "workspace", "health"]);
        await loadAdminVpnOverview({ silent: true });
        await loadAutolist({ liveMeasure: false, skipOverview: true });
      },
    }).catch((error) => {
      if (status) status.textContent = t("status.error_prefix", { message: actionMessage(error) });
    });
  }

  function getAutolistPingRequest() {
    const group = el("autoGroup")?.value || "PROXY";
    const url = el("autoUrl")?.value || "http://www.gstatic.com/generate_204";
    const timeoutMs = Number(el("autoTimeout")?.value || 2500);
    const maxTests = Math.max(1, autolistServers.length || 1);
    const budgetMs = Math.max(timeoutMs * maxTests + 3000, 5000);

    return { group, url, timeoutMs, maxTests, budgetMs };
  }

  async function activateAutolistServer(name, triggerNode) {
    const serverName = String(name || "").trim();
    if (!serverName || activatingAutolistServerKey) return;
    const meta = autolistServerMeta.get(serverName) || {};
    if (!isGlobalFixedTargetKind(meta.kind) || meta.globalList === false || preferenceEdits.get(serverName)?.global_list) {
      setAdminStatus(t("status.error_prefix", { message: t("admin.action.not_global_fixed") }));
      syncAutolistApplyButton();
      return;
    }

    const applyButton = triggerNode || el("autolistApplyCurrent");

    selectedAutolistServerKey = serverName;
    activatingAutolistServerKey = serverName;
    renderAutolistServers();

    await window.FwrouterUIAction.runAction({
      id: "admin.autolist.activate_server",
      button: applyButton,
      scope: applyButton,
      resultTarget: applyButton || el("autolistState"),
      messageTarget: el("adminVpnState"),
      disable: [applyButton],
      pendingMessage: "admin.status.switching",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: async () => {
        const serversData = dataStore
          ? await dataStore.getServers()
          : await fetchApiV2("/servers?inventory_state=active&limit=1000", { cache: "no-store" });
        const servers = Array.isArray(serversData.servers) ? serversData.servers : [];
        const match = servers.find((server) => String(server.server_id || "").trim() === serverName);
        if (!match || !match.server_id) {
          throw new Error(t("admin.error.server_not_found"));
        }

        return fetchApiV2("/routing/global/fixed-server", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            server_id: String(match.server_id),
            requested_by: "ui",
            confirm_switch: true,
          }),
        });
      },
      refresh: async () => {
        dataStore?.invalidate?.(["routerSummary", "servers"]);
        setAdminStatus("");
        await loadAdminVpnOverview({ silent: true });
        await loadAutolist({ liveMeasure: false, skipOverview: true });
      },
    }).catch(() => {}).finally(() => {
      activatingAutolistServerKey = "";
      renderAutolistServers();
    });
  }

  async function runAutolistManualCheck() {
    const req = getAutolistPingRequest();
    manualCheckPending = true;
    renderAutolistServers();
    await window.FwrouterUIAction.runAction({
      id: "admin.global.manual_check",
      button: el("autolistPing"),
      scope: el("autolistPing"),
      resultTarget: el("autolistPing"),
      messageTarget: el("autolistState"),
      disable: [el("autolistPing")],
      pendingMessage: "manual_check.loading",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: () => fetchApiV2("/servers/manual-check", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope: "admin_all", checked_by: "admin_ui", timeout_ms: Number(req.timeoutMs || 2500) }),
      }),
      refresh: async (response) => {
        const result = response?.manual_check || {};
        const aggregate = result.members || {};
        const groups = result.groups || {};
        dataStore?.invalidate?.(["servers"]);
        await loadAutolist({ liveMeasure: false, skipOverview: true });
        setDynamicStatus("autolistState", "manual_check.global_summary", {
          groups: Number(groups.total || 0), members: Number(aggregate.total || 0), failed: Number(aggregate.failed || 0),
        });
        return { resultTarget: el("autolistPing") };
      },
    }).finally(() => {
      manualCheckPending = false;
      renderAutolistServers();
    });
  }

  async function loadAutolistPickPingData() {
    return loadAutolistHistoryPingData();
  }

  async function loadAutolistHistoryPingData(force = false) {
    const data = !dataStore
      ? await fetchApiV2("/servers?inventory_state=active&limit=1000&include_provider_legacy=true", { cache: "no-store" })
      : force ? await dataStore.getServers({ include_provider_legacy: true, force: true })
        : await dataStore.getServers({ include_provider_legacy: true });
    if (!Array.isArray(data?.servers)) throw new Error(t("state.apply_unconfirmed"));
    const seen = new Set();
    for (const server of data.servers) {
      const id = server && String(server.server_id || "").trim();
      if (!id || id !== server.server_id || seen.has(id)) throw new Error(t("state.apply_unconfirmed"));
      seen.add(id);
    }
    const catalog = new Map();
    for (const server of data.servers.filter((server) => !Boolean(server.provider_internal_member))) {
      const id = server.server_id;
      if (id.startsWith("virtual:")) continue;
      const prefs = server.preferences || {};
      const editable = server.inventory_state === "active" && !prefs.manually_deleted_at
        && !server.provider_managed_legacy && (!server.kind || isGlobalFixedTargetKind(server.kind));
      if (editable && (typeof prefs.vpn_auto !== "boolean" || typeof prefs.global_list !== "boolean"
          || !Number.isInteger(prefs.vpn_auto_priority) || prefs.vpn_auto_priority < -1 || prefs.vpn_auto_priority > 5
          || !["auto", "manual", "legacy"].includes(prefs.vpn_auto_priority_origin))) {
        throw new Error(t("state.apply_unconfirmed"));
      }
      catalog.set(id, {
        id, editable: editable && server.preferences_version_supported === true, preferences: prefs,
        label: String(server.provider_managed_legacy ? (server.server_name || id)
          : (server.provider_group_label || server.server_name || id)),
        kind: String(server.kind || ""),
        providerRoot: Boolean(server.provider_admin_group),
        providerManagedLegacy: Boolean(server.provider_managed_legacy),
        vpnAutoExcluded: Boolean(server.vpn_auto_excluded),
        autoEligible: server.auto_eligible !== false,
        vpnAutoExclusiveSourceRef: String(server.vpn_auto_exclusive_source_ref || ""),
        countryCode: String(server.country_code || ""),
        globalList: prefs.global_list === true,
        priorityOrigin: String(server?.preferences?.vpn_auto_priority_origin || "legacy"),
        topology: {
          healthStatus: window.FwrouterUserServers?.projectCanonicalHealth(server?.topology) || "unknown",
          usableMembers: Number(server?.topology?.usable_members || 0),
          totalMembers: Number(server?.topology?.total_members || 0),
          breakdown: server?.topology?.breakdown || {},
        },
        delay: typeof server?.topology?.effective_latency_ms === "number" ? server.topology.effective_latency_ms : null,
        manual: server?.ping?.manual || null,
      });
    }
    return catalog;
  }

  function acceptAutolist(catalog) {
    autolistServerMeta = catalog;
    autolistServers = [...catalog.keys()];
    autolistDelays = new Map(autolistServers.map((id) => [id, catalog.get(id).delay]));
    autolistStatuses = new Map(autolistServers.map((id) => [id, catalog.get(id).topology.healthStatus]));
    if (!catalog.has(selectedAutolistServerKey)) selectedAutolistServerKey = "";
    renderAutolistServers();
  }

  async function loadAutolist(options) {
    if (savingPreferences) return;
    const read = ++catalogRead;
    const liveMeasure = Boolean(options?.liveMeasure);
    clearDynamicStatus("autolistState");
    try {
      const [catalog, settingsResponse] = await Promise.all([
        (liveMeasure ? loadAutolistPickPingData() : loadAutolistHistoryPingData()),
        dataStore
          ? dataStore.getSettingsWorkspace().catch(() => null)
          : fetchApiV2("/ui/settings/workspace", { cache: "no-store" }).catch(() => null),
      ]);
      if (read !== catalogRead) return;
      const subscription = settingsResponse?.workspace?.subscription || {};
      const exclusiveRefFromWorkspace = String(subscription?.vpn_auto_exclusive?.source_ref || "");
      const exclusiveSource = (Array.isArray(subscription?.metadata?.subscriptions?.items)
        ? subscription.metadata.subscriptions.items : [])
        .find((item) => String(item?.source_ref || "") === exclusiveRefFromWorkspace);
      adminVpnAutoExclusiveSourceRef = exclusiveRefFromWorkspace
        || [...catalog.values()].find((meta) => meta.vpnAutoExclusiveSourceRef)?.vpnAutoExclusiveSourceRef || "";
      adminVpnAutoExclusiveSourceLabel = String(exclusiveSource?.display_label || "").trim();
      acceptAutolist(catalog);
      // A later catalog can witness a lost write, not acknowledge it or clear Retry.
      for (const [id, edits] of preferenceEdits) rememberPreferenceMatches(id, edits, catalog, true);
      if (preferenceIssue?.key === "admin.autolist.load_failed") {
        preferenceIssue = null;
        showPreferenceState();
      }
      if (!options?.skipOverview) await loadAdminVpnOverview({ silent: true });
    } catch (e) {
      if (read !== catalogRead) return;
      if (autolistServerMeta.size) setText("autolistState", t("status.error_prefix", { message: actionMessage(e) }));
      else if (!preferenceEdits.size) {
        preferenceIssue = { key: "admin.autolist.load_failed" };
        showPreferenceState();
      }
    }
  }

  async function refreshAllSubscriptions() {
    const button = el("autolistRefresh");
    await window.FwrouterUIAction.runAction({
      id: "admin.subscription.refresh_all",
      button,
      scope: button?.closest(".admin-icon-actions"),
      resultTarget: el("autolistState"),
      messageTarget: el("autolistState"),
      disable: [button, el("autolistPing"), el("autolistApplyCurrent")],
      pendingMessage: "status.updating",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2("/subscription/refresh", { method: "POST" }),
      job: (result) => result?.job?.job_id || result?.job_id,
      jobTimeoutMs: 600000,
      refresh: async (_response, job) => {
        dataStore?.invalidate?.(["servers", "routerSummary", "settingsWorkspace", "health"]);
        await loadAutolist({ liveMeasure: false });
        const outcome = job?.result && typeof job.result === "object" ? job.result : {};
        const source = outcome.source_outcomes?.find((item) => item?.display_label)?.display_label
          || t("settings.subscription.all_sources");
        const reason = window.FwrouterUI?.translateBackendMessage?.(outcome.error_message || outcome.message || "") || "";
        const hasFacts = [outcome.intent_saved, outcome.runtime_verified, outcome.last_good_retained].some((value) => value !== undefined);
        const fact = (value, yes, no) => t(value === true ? yes : value === false ? no : "settings.subscription.fact.unknown");
        const message = String(outcome.outcome || "").toLowerCase() === "no_op"
          ? t("settings.subscription.outcome.no_op", { source })
          : hasFacts
            ? t("settings.subscription.operation.terminal_result", {
              source,
              intent: fact(outcome.intent_saved, "settings.subscription.fact.saved", "settings.subscription.fact.not_saved"),
              runtime: fact(outcome.runtime_verified, "settings.subscription.fact.verified", "settings.subscription.fact.not_verified"),
              last_good: fact(outcome.last_good_retained, "settings.subscription.fact.retained", "settings.subscription.fact.not_confirmed"),
              reason,
            })
            : t("status.ready");
        setText("autolistState", message);
      },
    }).catch(async (error) => {
      const outcome = error?.result || error?.job?.result;
      const failed = outcome?.source_outcomes?.find((item) => ["partial", "failed", "unconfirmed", "error"].includes(String(item?.outcome || "").toLowerCase()));
      const reason = window.FwrouterUI?.translateBackendMessage?.(failed?.error_message || error?.message || "") || actionMessage(error);
      const hasFacts = [outcome?.intent_saved, outcome?.runtime_verified, outcome?.last_good_retained].some((value) => value !== undefined);
      const fact = (value, yes, no) => t(value === true ? yes : value === false ? no : "settings.subscription.fact.unknown");
      const message = hasFacts
        ? t("settings.subscription.operation.terminal_result", {
          source: failed?.display_label || t("settings.subscription.all_sources"),
          intent: fact(outcome.intent_saved, "settings.subscription.fact.saved", "settings.subscription.fact.not_saved"),
          runtime: fact(outcome.runtime_verified, "settings.subscription.fact.verified", "settings.subscription.fact.not_verified"),
          last_good: fact(outcome.last_good_retained, "settings.subscription.fact.retained", "settings.subscription.fact.not_confirmed"),
          reason,
        })
        : failed
        ? t("settings.subscription.operation.partial", { source: failed.display_label || t("settings.subscription.all_sources"), reason })
        : t("status.error_prefix", { message: reason });
      dataStore?.invalidate?.(["servers", "routerSummary", "settingsWorkspace", "health"]);
      await loadAutolist({ liveMeasure: false });
      setText("autolistState", message);
    });
  }

  function wireAutolistConfig() {
    const cfg = getUiAutolistConfig();
    if (el("autoGroup")) el("autoGroup").value = cfg.group || "PROXY";
    if (el("autoUrl")) el("autoUrl").value = cfg.url || "";
    if (el("autoIpDirectUrl")) el("autoIpDirectUrl").value = cfg.ip_check_direct_url || cfg.url || "https://api.ipify.org?format=json";
    if (el("autoIpVpnUrl")) el("autoIpVpnUrl").value = cfg.ip_check_vpn_url || cfg.url || "https://api.ipify.org?format=json";
    if (el("autoTimeout")) el("autoTimeout").value = cfg.timeout_ms || 2500;
    if (el("autoCooldown")) el("autoCooldown").value = cfg.cooldown_sec || 900;
    if (el("autoInterval")) el("autoInterval").value = cfg.min_interval_sec || 300;
    const saveLocal = () => setUiAutolistConfig({
      group: el("autoGroup")?.value || "PROXY",
      url: el("autoUrl")?.value || "https://cp.cloudflare.com/generate_204",
      ip_check_direct_url: el("autoIpDirectUrl")?.value || "https://api64.ipify.org?format=json",
      ip_check_vpn_url: el("autoIpVpnUrl")?.value || "https://api64.ipify.org?format=json",
      timeout_ms: Number(el("autoTimeout")?.value || 2500),
      cooldown_sec: Number(el("autoCooldown")?.value || 900),
      min_interval_sec: Number(el("autoInterval")?.value || 300),
    });
    ["autoGroup", "autoUrl", "autoIpDirectUrl", "autoIpVpnUrl", "autoTimeout", "autoCooldown", "autoInterval"].forEach((id) => {
      el(id)?.addEventListener("change", saveLocal);
      el(id)?.addEventListener("input", saveLocal);
    });
  }

  function showPreferenceState() {
    const status = el("autolistPreferences");
    if (!status) return;
    status.hidden = !savingPreferences && !preferenceIssue && !preferenceEdits.size;
    const issue = preferenceIssue;
    setText("autolistPreferenceMessage", issue ? t(issue.key, {
      server: issue.server, field: issue.field && t(`admin.autolist.${issue.field}`),
    }) : t(savingPreferences ? "status.saving" : "admin.autolist.unsaved"));
    el("autolistRetry").hidden = !issue || savingPreferences;
    el("autolistDiscard").hidden = !preferenceEdits.size || savingPreferences;
  }

  function scheduleAutolistSave() {
    clearTimeout(autolistSaveTimer);
    showPreferenceState();
    if (!savingPreferences && !preferenceIssue && preferenceEdits.size) {
      autolistSaveTimer = setTimeout(() => saveAutolist(), 450);
    }
  }

  function editPreference(input, typing = false) {
    const [id, field] = preferenceField(input);
    const meta = autolistServerMeta.get(id);
    if (input.disabled || !canEditPreference(meta, field)) return;
    const edits = { ...preferenceEdits.get(id) };
    if (field === "vpn_auto" && priorityPending(id)) return;
    let value = input.checked;
    if (field === "vpn_auto_priority") {
      if (edits.vpn_auto) return;
      value = Number(input.value);
      if (!input.value.trim() || !Number.isInteger(value) || value < -1 || value > 5) {
        if (!typing) input.value = String(meta.preferences[field]);
        if (!edits[field]) return;
        value = null; // Withdraw the draft, never PATCH a fallback or the previous digit.
      } else if (value === currentPriorities[id] && edits[field]) return;
    }
    const previous = edits[field];
    const base = previous?.confirmed || previous?.base || meta.preferences;
    // A typed priority also declares manual origin; an equal digit need not be a no-op.
    const unchanged = value === base[field] &&
      (field !== "vpn_auto_priority" || base.vpn_auto_priority_origin === "manual");
    if (value === null || (!savingPreferences && !preferenceIssue && unchanged)) delete edits[field];
    else edits[field] = { base, value };
    if (Object.keys(edits).length) preferenceEdits.set(id, edits);
    else preferenceEdits.delete(id);
    if (field === "vpn_auto_priority") {
      // Capture input before a late refresh, without replacing the focused number field.
      currentPriorities[id] = value ?? meta.preferences[field];
      syncPriorityLock(input.closest("[data-auto-server-row]")?.querySelector("input[data-auto-candidate]"), id);
    } else renderAutolistServers();
    if (value === null && preferenceEdits.size) showPreferenceState();
    else scheduleAutolistSave();
  }

  function preferenceGroup(field, prefs) {
    if (field === "global_list") return { global_list: prefs.global_list };
    return {
      vpn_auto: prefs.vpn_auto,
      vpn_auto_priority: prefs.vpn_auto_priority,
      vpn_auto_priority_origin: prefs.vpn_auto_priority_origin,
    };
  }

  function preferenceTarget(field, { base, value }) {
    const target = preferenceGroup(field, base);
    target[field] = value;
    if (field === "vpn_auto_priority") {
      target.vpn_auto_priority_origin = "manual";
    } else if (field === "vpn_auto") {
      if (value && !base.vpn_auto && base.vpn_auto_priority === 0 && base.vpn_auto_priority_origin !== "manual") {
        target.vpn_auto_priority = 1;
        target.vpn_auto_priority_origin = "auto";
      } else if (!value && base.vpn_auto_priority === 1 && base.vpn_auto_priority_origin === "auto") {
        target.vpn_auto_priority = 0;
      }
    }
    return target;
  }

  function matchesPreference(prefs, group) {
    return Object.entries(group).every(([key, value]) => prefs?.[key] === value);
  }

  function preferenceConflict(id, field, meta) {
    return {
      key: "admin.autolist.conflict", server: meta?.label || autolistServerMeta.get(id)?.label || id,
      field: { vpn_auto: "auto", global_list: "visible", vpn_auto_priority: "priority" }[field],
    };
  }

  function changedPreferences(id, edits, catalog) {
    const meta = catalog.get(id);
    const prefs = meta?.preferences;
    const changes = {};
    for (const [field, edit] of Object.entries(edits)) {
      if (meta?.editable && matchesPreference(prefs, preferenceTarget(field, edit))) continue;
      if (edit.confirmed || !canEditPreference(meta, field)
          || !matchesPreference(prefs, preferenceGroup(field, edit.base))) {
        preferenceIssue = preferenceConflict(id, field, meta);
        return null;
      }
      changes[field] = edit.value;
    }
    return changes;
  }

  function rememberPreferenceMatches(id, edits, catalog, uncertainOnly = false) {
    const meta = catalog.get(id);
    for (const [field, edit] of Object.entries(edits)) {
      if (uncertainOnly && !edit.uncertainWrite) continue;
      const target = preferenceTarget(field, edit);
      if (preferenceEdits.get(id)?.[field] === edit && meta?.editable && matchesPreference(meta.preferences, target)) {
        edit.confirmed = target;
      }
    }
  }

  async function saveAutolist(discard = false) {
    if (savingPreferences) return;
    clearTimeout(autolistSaveTimer);
    const batch = [...preferenceEdits];
    let failedId = null;
    let failedEdits = null;
    ++catalogRead;
    savingPreferences = true;
    preferenceIssue = null;
    showPreferenceState();
    try {
      let catalog = await loadAutolistHistoryPingData(true);
      // A pre-read match is already confirmed. A later reversal is a conflict, not a pending write.
      if (!discard) {
        for (const [id, edits] of batch) rememberPreferenceMatches(id, edits, catalog);
      }
      let submitted = false;
      for (const [id, edits] of batch) {
        const latest = preferenceEdits.get(id);
        if (!latest) continue;
        if (discard) {
          for (const field of Object.keys(edits)) if (latest[field] === edits[field]) delete latest[field];
          if (!Object.keys(latest).length) preferenceEdits.delete(id);
          continue;
        }
        if (latest !== edits) continue;
        const changes = changedPreferences(id, edits, catalog);
        if (!changes) break;
        const fields = Object.keys(changes);
        if (!fields.length) continue;
        submitted = true;
        // Keep Auto locked even if typing withdraws the draft. A fresh catalog replaces this row.
        const row = autolistServerMeta.get(id);
        if (row && "vpn_auto_priority" in changes) row.prioritySubmitted = true;
        try {
          const expected = {};
          for (const field of fields) Object.assign(expected, preferenceGroup(field, edits[field].base));
          const result = await fetchApiV2(`/servers/${encodeURIComponent(id)}/preferences`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ ...changes, expected_preferences: expected, requested_by: "ui", reconcile_mihomo: false }),
          });
          const saved = result?.server_preferences;
          const prefs = saved?.server?.preferences;
          if (saved?.ok !== true || saved.server_id !== id || saved.server?.server_id !== id
              || !fields.every((field) => matchesPreference(prefs, preferenceTarget(field, edits[field])))) {
            throw new Error(t("state.apply_unconfirmed"));
          }
          // Rebase only acknowledged fields. Do not lose edits made during the request.
          for (const field of fields) {
            const edit = preferenceEdits.get(id)?.[field];
            if (!edit) continue;
            const target = preferenceTarget(field, edits[field]);
            if (edit === edits[field]) edit.confirmed = target;
            else edit.base = target;
          }
        } catch (error) {
          failedId = id;
          failedEdits = edits;
          const result = error?.payload?.data?.server_preferences;
          const conflict = error?.code === "SERVER_PREFERENCES_CONFLICT";
          const rejected = result?.server_id === id && result.ok === false && result.changed === false;
          if (!conflict && !rejected) {
            for (const field of fields) {
              if (preferenceEdits.get(id)?.[field] === edits[field]) edits[field].uncertainWrite = true;
            }
          }
          const group = result?.conflict_group;
          const field = group === "global_list" ? group : fields.find((key) => key !== "global_list");
          preferenceIssue = conflict && field
            ? preferenceConflict(id, field, catalog.get(id))
            : { key: "admin.autolist.save_failed" };
          break;
        }
      }
      if (submitted) {
        dataStore?.invalidate?.("servers");
        catalog = await loadAutolistHistoryPingData(true);
        // A lost PATCH reply still requires Retry, but never replay a target already seen here.
        if (failedEdits) rememberPreferenceMatches(failedId, failedEdits, catalog);
      }
      for (const [id, edits] of preferenceEdits) {
        if (id === failedId) continue;
        const remaining = changedPreferences(id, edits, catalog);
        if (!remaining) continue;
        for (const field of Object.keys(edits)) if (!(field in remaining)) delete edits[field];
        if (!Object.keys(edits).length) preferenceEdits.delete(id);
      }
      acceptAutolist(catalog);
    } catch {
      preferenceIssue ||= { key: "admin.autolist.save_failed" };
    } finally {
      savingPreferences = false;
      scheduleAutolistSave();
    }
  }

  async function loadSelectiveDefault(options) {
    const opts = options || {};
    clearDynamicStatus("selectiveState");

    try {
      const j = dataStore
        ? await dataStore.getRouterSummary({ force: Boolean(opts.force) })
        : await fetchApiV2("/ui/router-summary", { cache: "no-store" });
      const router = j.router || {};
      const sel = String(router.selective_default || "DIRECT").toUpperCase();
      currentRouterSelfSubjectId = String(router.router_self_subject_id || "");

      setSelectValue("selectiveDefault", sel, "DIRECT");
      clearDynamicStatus("selectiveState");

      enhanceAdminSelects(el("admin-top"));
    } catch (e) {
      setText("selectiveState", t("status.error_prefix", { message: actionMessage(e) }));
    }
  }

  async function saveSelectiveDefault() {
    const selectNode = el("selectiveDefault");
    clearDynamicStatus("selectiveState");
    const selDef = selectNode?.value || "DIRECT";

    await window.FwrouterUIAction.runAction({
      id: "admin.selective_default.save",
      button: selectNode,
      scope: selectNode,
      resultTarget: selectNode || el("selectiveState"),
      messageTarget: el("selectiveState"),
      disable: [selectNode],
      pendingMessage: "status.saving",
      successMessage: null,
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2("/routing/global", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          selective_default: String(selDef).toLowerCase(),
          requested_by: "ui",
          run_now: true,
        }),
      }),
      job: (action) => action?.job?.job_id,
      onProgress: (status) => status === "queued" ? "status.queued" : "status.applying",
      confirm: async () => waitForAppliedState(
        () => loadSelectiveDefault({ force: true }),
        () => String(el("selectiveDefault")?.value || "").toUpperCase() === String(selDef).toUpperCase()
      ),
      refresh: async () => {
        dataStore?.invalidate?.("routerSummary");
        await loadAdminVpnOverview({ silent: true });
        clearDynamicStatus("selectiveState");
        enhanceAdminSelects(el("admin-top"));
      },
    }).catch(() => {});
  }

  function renderAdminVlessClients() {
    const wrap = el("adminDevicesWrap");
    if (!wrap) return;

    const count = el("adminDevicesCountVless");
    if (count) count.textContent = String(adminVlessClients.length);

    wrap.innerHTML = renderAdminVlessClientsHtml(adminVlessClients);
  }

  function guardedLanDevice(device) {
    // The existing guard validates active LAN role, implementation, MAC and nullable alias.
    return device.id.trim() && device.aliasGuard && subjectAliasPayload(null, device.aliasGuard)
      && uniqueAdminDevice(adminDevicesData, device.id) === device;
  }

  function collectAdminLanDrafts() {
    const drafts = new Map();
    if (adminDevicesTab !== "lan" || !adminDevicesData.length) return drafts;
    const { localClients } = splitDevices(adminDevicesData, adminClientDisplaySettings);
    for (const device of localClients) {
      if (!guardedLanDevice(device)) continue;
      const edits = adminDeviceEdits(device.id, device);
      if (!edits?.saveButton || edits.saveButton.disabled) continue;
      const alias = edits.aliasDirty ? edits.aliasInput.value : undefined;
      const mode = edits.modeDirty && device.committedMode ? edits.mode : undefined;
      if (alias !== undefined || mode) {
        drafts.set(device.id, { mac: device.mac, expectedAlias: device.aliasGuard.alias,
          committedMode: device.committedMode, alias, mode });
      }
    }
    return drafts;
  }

  function restoreAdminLanDrafts(localClients, drafts) {
    for (const device of localClients) {
      const draft = drafts.get(device.id);
      if (!draft || draft.mac !== device.mac || !guardedLanDevice(device)) continue;
      const edits = adminDeviceEdits(device.id, device);
      if (!edits?.saveButton) continue;
      const { aliasInput, modeSelect } = edits;
      // Only carry the edited controls. The new row owns its baseline and guard.
      if (draft.alias !== undefined && draft.expectedAlias === device.aliasGuard.alias
          && aliasInput && !aliasInput.disabled && aliasInput.dataset.initialValue !== undefined
          && draft.alias.trim() !== aliasInput.dataset.initialValue.trim()) {
        aliasInput.value = draft.alias;
        aliasInput.dataset.editedValue = draft.alias.trim();
      }
      if (draft.mode && draft.committedMode === device.committedMode && modeSelect
          && adminDeviceModeOptions(device).includes(draft.mode)
          && Array.from(modeSelect.options).some((option) => option.value === draft.mode && !option.disabled)) {
        modeSelect.value = draft.mode;
        modeSelect.dataset.editedValue = draft.mode;
      }
    }
  }

  function renderAdminDevices(drafts) {
    const wrap = el("adminDevicesWrap");
    if (!wrap) return;

    const { localClients, networkSources, services, infrastructure } = splitDevices(adminDevicesData, adminClientDisplaySettings);

    const lanCount = el("adminDevicesCountLan");
    const externalNetworkCount = el("adminDevicesCountExternalNetwork");
    const vlessCount = el("adminDevicesCountVless");
    const dockerCount = el("adminDevicesCountDocker");
    const hostCount = el("adminDevicesCountHost");

    if (lanCount) lanCount.textContent = String(localClients.length);
    if (externalNetworkCount) externalNetworkCount.textContent = String(networkSources.length);
    if (vlessCount) vlessCount.textContent = String(adminVlessClients.length);
    if (dockerCount) dockerCount.textContent = String(services.length);
    if (hostCount) hostCount.textContent = String(infrastructure.length);

    syncAdminDeviceTabs();

    if (adminDevicesTab === "vless") {
      renderAdminVlessClients();
      return;
    }

    const items = adminDevicesTab === "external-network"
      ? networkSources
      : adminDevicesTab === "docker"
        ? services
        : adminDevicesTab === "host"
          ? infrastructure
          : localClients;

    wrap.innerHTML = renderAdminDeviceRows(items, cleanHostname);
    if (drafts?.size && adminDevicesTab === "lan") restoreAdminLanDrafts(localClients, drafts);

    enhanceAdminSelects(wrap);
    syncAllAdminDeviceSaveStates();
  }

  async function loadAdminDevices(refresh) {
    clearDynamicStatus("adminDevicesState");

    try {
      const [displayData, lanData, externalNetworkData, vlessData, dockerData, hostData, routerCoreData] = await Promise.all([
        dataStore ? dataStore.getSettingsDisplay({ force: Boolean(refresh) }) : fetchApiV2("/ui/settings/display", { cache: "no-store" }),
        dataStore ? dataStore.getSettingsInventory({ role: "lan_client", limit: 500, force: Boolean(refresh) }) : fetchApiV2("/ui/settings/inventory?role=lan_client&limit=500", { cache: "no-store" }),
        dataStore ? dataStore.getSettingsInventory({ role: "external_network_source", limit: 500, force: Boolean(refresh) }) : fetchApiV2("/ui/settings/inventory?role=external_network_source&limit=500", { cache: "no-store" }),
        dataStore ? dataStore.getSettingsInventory({ role: "vless_client", limit: 500, force: Boolean(refresh) }) : fetchApiV2("/ui/settings/inventory?role=vless_client&limit=500", { cache: "no-store" }),
        dataStore ? dataStore.getSettingsInventory({ role: "docker_runtime", limit: 500, force: Boolean(refresh) }) : fetchApiV2("/ui/settings/inventory?role=docker_runtime&limit=500", { cache: "no-store" }),
        dataStore ? dataStore.getSettingsInventory({ role: "host_runtime", limit: 500, force: Boolean(refresh) }) : fetchApiV2("/ui/settings/inventory?role=host_runtime&limit=500", { cache: "no-store" }),
        dataStore ? dataStore.getSettingsInventory({ role: "router_core", limit: 500, force: Boolean(refresh) }) : fetchApiV2("/ui/settings/inventory?role=router_core&limit=500", { cache: "no-store" }),
      ]);
      // Read the current controls after the await: another edit may have happened in flight.
      const drafts = collectAdminLanDrafts();
      adminClientDisplaySettings = displayData.display_settings || adminClientDisplaySettings;
      const hiddenSubjectIds = new Set(
        Array.isArray(adminClientDisplaySettings.hidden_subject_ids)
          ? adminClientDisplaySettings.hidden_subject_ids.map((item) => String(item || "").trim()).filter(Boolean)
          : []
      );
      const clients = [
        ...(Array.isArray(lanData.items) ? lanData.items : []),
        ...(Array.isArray(externalNetworkData.items) ? externalNetworkData.items : []),
        ...(Array.isArray(vlessData.items) ? vlessData.items : []),
        ...(Array.isArray(dockerData.items) ? dockerData.items : []),
        ...(Array.isArray(hostData.items) ? hostData.items : []),
        ...(Array.isArray(routerCoreData.items) ? routerCoreData.items : []),
      ].filter((item) => {
        const subjectId = String(item?.subject_id || "").trim();
        if (subjectId && hiddenSubjectIds.has(subjectId)) return false;
        if (!adminClientDisplaySettings.show_inactive && !Boolean(item?.is_active)) return false;
        if (item?.inventory_role === "vless_client" && !adminClientDisplaySettings.show_internal_vless && Boolean(item?.is_internal)) return false;
        return true;
      });
      adminDevicesData = clients
        .filter((item) => {
          const role = String(item.inventory_role || "");
          return (
            role === "lan_client"
            || role === "external_network_source"
            || role === "docker_runtime"
            || role === "host_runtime"
            || role === "router_core"
          );
        })
        .map((item) => ({
          id: String(item.subject_id || ""),
          inventory_role: String(item.inventory_role || ""),
          implementation_kind: String(item.implementation_kind || ""),
          display_system_id: String(item.display_system_id || ""),
          ip: String(item.ip_address || ""),
          mac: String(item.mac_address || ""),
          hostname: String(item.hostname || ""),
          name: String(item.display_name || item.alias || item.ip_address || ""),
          alias: adminDeviceAlias(item.alias),
          // The comparison value is nullable and exact, never the displayed name.
          aliasGuard: item.supports_expected_alias === true ? {
            alias: item.alias, mac_address: item.mac_address, is_active: item.is_active,
            inventory_role: item.inventory_role, implementation_kind: item.implementation_kind,
          } : null,
          committedMode: adminDeviceMode(item.committed_desired_mode),
          override: adminDeviceMode(item.committed_desired_mode === undefined
            ? item.desired_mode : item.committed_desired_mode),
          effective_mode: item.apply_state === "clean" ? adminDeviceMode(item.recorded_applied_mode) : "",
          mode_source: item.mode_source,
          supported_admin_modes: item.supported_admin_modes,
          active: Boolean(item.is_active),
          subject_type: String(item.implementation_kind || ""),
          traffic_total_bytes: Number(item.traffic_total_bytes || 0),
          traffic_month_bytes: Number(item.traffic_month_bytes || 0),
          traffic_panel_metrics: Array.isArray(item.traffic_panel_metrics) ? item.traffic_panel_metrics : [],
        }));
      adminVlessClients = clients
        .filter((item) => item.inventory_role === "vless_client")
        .map((item) => ({
          id: String(item.client_id || item.client_uuid || item.subject_id || ""),
          uuid: String(item.client_uuid || ""),
          email: String(item.email || ""),
          subscription_url: String(item.subscription_url || ""),
          subscription_path: String(item.subscription_path || ""),
          local_name: String(item.alias || item.display_name || ""),
          name: String(item.display_name || item.alias || item.email || ""),
          enabled: item.enabled !== false,
          last_seen: String(item.last_seen_at || ""),
          traffic_month_bytes: Number(item.traffic_month_bytes || item.traffic_total_bytes || 0),
          traffic_panel_metrics: Array.isArray(item.traffic_panel_metrics) ? item.traffic_panel_metrics : [],
          is_internal: Boolean(item.is_internal),
          is_aggregate: Boolean(item.is_aggregate),
          member_count: Number(item.member_count || 0),
        }));
      adminDevicesLoaded = true;
      adminVlessLoaded = true;
      clearDynamicStatus("adminDevicesState");
      syncAdminDeviceTabs();
      renderAdminDevices(drafts);
      return adminDevicesData;
    } catch (e) {
      setText("adminDevicesState", t("status.error_prefix", { message: actionMessage(e) }));
    }
  }

  async function loadAdminVlessClients(refresh) {
    await loadAdminDevices(refresh);
  }

  function adminHasPendingUi() {
    return Boolean(document.querySelector("#admin-top .is-pending-scope, #admin-top .is-pending"));
  }

  async function refreshAdminOnReturn() {
    if (document.hidden || (document.documentElement.dataset.view || "") !== "admin") return;
    if (adminAutoRefreshBusy || adminHasPendingUi()) return;
    const now = Date.now();
    if (now - adminAutoRefreshLastAt < AUTO_REFRESH_MIN_INTERVAL_MS) return;

    adminAutoRefreshBusy = true;
    adminAutoRefreshLastAt = now;
    try {
      await Promise.allSettled([
        loadAdminVpnOverview({ silent: true }),
        loadSelectiveDefault(),
        loadAdminDevices(false),
      ]);
    } finally {
      adminAutoRefreshBusy = false;
    }
  }

  function bindAdminRefreshOnReturn() {
    window.addEventListener("focus", refreshAdminOnReturn);
    window.addEventListener("pageshow", refreshAdminOnReturn);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) refreshAdminOnReturn();
    });
  }

  function syncAdminDeviceTabs() {
    const btnLan = el("adminDevicesTabLan");
    const btnExternalNetwork = el("adminDevicesTabExternalNetwork");
    const btnVless = el("adminDevicesTabVless");
    const btnDocker = el("adminDevicesTabDocker");
    const btnHost = el("adminDevicesTabHost");
    if (!btnLan || !btnExternalNetwork || !btnVless || !btnDocker || !btnHost) return;
    const { localClients, networkSources, services, infrastructure } = splitDevices(adminDevicesData, adminClientDisplaySettings);

    const visibility = adminClientDisplaySettings.system_visibility || {};
    const visible = (kind) => (
      Object.prototype.hasOwnProperty.call(visibility, kind)
        ? Boolean(visibility[kind])
        : true
    );
    const optionalVisible = (kind, count) => (
      visible(kind) && Number(count || 0) > 0
    );

    btnLan.hidden = !visible("lan");
    btnExternalNetwork.hidden = !optionalVisible("external_network_source", networkSources.length);
    btnVless.hidden = !optionalVisible("vless_client", adminVlessClients.length);
    btnDocker.hidden = !(visible("docker") || visible("host")) || !services.length;
    btnHost.hidden = !optionalVisible("router_core", infrastructure.length);

    const visibleTabs = [
      !btnLan.hidden ? "lan" : "",
      !btnExternalNetwork.hidden ? "external-network" : "",
      !btnVless.hidden ? "vless" : "",
      !btnDocker.hidden ? "docker" : "",
      !btnHost.hidden ? "host" : "",
    ].filter(Boolean);

    if (!visibleTabs.includes(adminDevicesTab)) {
      adminDevicesTab = visibleTabs[0] || "lan";
    }

    btnLan.classList.toggle("is-active", adminDevicesTab === "lan");
    btnExternalNetwork.classList.toggle("is-active", adminDevicesTab === "external-network");
    btnVless.classList.toggle("is-active", adminDevicesTab === "vless");
    btnDocker.classList.toggle("is-active", adminDevicesTab === "docker");
    btnHost.classList.toggle("is-active", adminDevicesTab === "host");
  }

  function setAdminDevicesTab(tab) {
    const btnLan = el("adminDevicesTabLan");
    const btnExternalNetwork = el("adminDevicesTabExternalNetwork");
    const btnVless = el("adminDevicesTabVless");
    const btnDocker = el("adminDevicesTabDocker");
    const btnHost = el("adminDevicesTabHost");

    if (!btnLan || !btnExternalNetwork) return;

    adminDevicesTab = ["external-network", "vless", "docker", "host"].includes(tab) ? tab : "lan";

    btnLan.classList.toggle("is-active", adminDevicesTab === "lan");
    btnExternalNetwork.classList.toggle("is-active", adminDevicesTab === "external-network");
    btnVless?.classList.toggle("is-active", adminDevicesTab === "vless");
    btnDocker?.classList.toggle("is-active", adminDevicesTab === "docker");
    btnHost?.classList.toggle("is-active", adminDevicesTab === "host");

    if (adminDevicesTab === "vless" && !adminVlessLoaded) {
      loadAdminVlessClients(false);
      return;
    }

    renderAdminDevices();
  }

  function getAdminDeviceRow(subjectId) {
    return document.querySelector(`[data-admin-device-row="${CSS.escape(String(subjectId || ""))}"]`);
  }

  function adminDeviceAlias(value) {
    return value === null ? "" : typeof value === "string" ? value.trim() : undefined;
  }

  function uniqueAdminDevice(devices, subjectId) {
    const matches = devices?.filter((item) => item.id === subjectId);
    return matches?.length === 1 ? matches[0] : null;
  }

  function adminDeviceEdits(subjectId, device = uniqueAdminDevice(adminDevicesData, subjectId)) {
    const row = getAdminDeviceRow(subjectId);
    if (!row || !device) return null;
    const key = CSS.escape(subjectId);
    const aliasInput = row.querySelector(`[data-admin-alias-for="${key}"]`);
    const control = row.querySelector(`[data-admin-device="${key}"]`);
    const modeSelect = control?.disabled ? null : control;
    const saveButton = row.querySelector(`[data-admin-save-device="${key}"]`);
    const alias = aliasInput?.value.trim();
    const aliasDirty = aliasInput && !aliasInput.disabled && (device.alias !== undefined || device.aliasGuard)
      && aliasInput.dataset.editedValue === alias && aliasInput.dataset.initialValue !== undefined
      && alias !== aliasInput.dataset.initialValue.trim() && alias !== device.alias;
    const mode = modeSelect?.value;
    const modeDirty = modeSelect && modeSelect.selectedOptions?.[0]?.disabled === false
      && modeSelect.dataset.editedValue === mode && modeSelect.dataset.initialValue === device.override
      && mode !== device.override && adminDeviceModeOptions(device).includes(mode);
    return { row, device, aliasInput, modeSelect, saveButton, alias, mode, aliasDirty, modeDirty };
  }

  function syncAdminDeviceSaveState(subjectId, device) {
    const edits = adminDeviceEdits(subjectId, device);
    if (!edits?.saveButton) return;
    const { saveButton, aliasDirty, modeDirty } = edits;
    const isDirty = Boolean(aliasDirty || modeDirty);
    saveButton.disabled = !isDirty;
    saveButton.classList.toggle("is-dirty", isDirty);
  }

  function syncAllAdminDeviceSaveStates() {
    adminDevicesData.forEach((item) => syncAdminDeviceSaveState(item.id, item));
  }

  async function saveAdminDevice(subjectId, triggerNode) {
    const normalized = String(subjectId || "").trim();
    if (!normalized) return;
    const edits = adminDeviceEdits(normalized);
    if (!edits?.saveButton || (triggerNode && triggerNode !== edits.saveButton)) {
      setText("adminDevicesState", t("status.error_prefix", { message: t("admin.error.device_not_found") }));
      return;
    }
    const { row, device, aliasInput, modeSelect, saveButton, alias, mode, aliasDirty, modeDirty } = edits;
    if (!aliasDirty && !modeDirty) return;
    const guard = aliasDirty && device.aliasGuard;

    clearDynamicStatus("adminDevicesState");
    let modePending = false;
    await window.FwrouterUIAction.runAction({
      id: "admin.device.save",
      button: triggerNode || saveButton,
      scope: row || saveButton || modeSelect,
      resultTarget: el("adminDevicesState"),
      messageTarget: el("adminDevicesState"),
      disable: [aliasInput, modeSelect, saveButton],
      pendingMessage: "status.saving",
      successMessage: "status.ok",
      failedMessage: "status.error_prefix",
      action: async () => {
        if (aliasDirty) {
          const payload = subjectAliasPayload(alias, guard);
          if (!payload) throw new Error(t("api_error.SUBJECT_ALIAS_UNSUPPORTED"));
          const saved = await fetchApiV2(`/subjects/${encodeURIComponent(normalized)}/alias`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          dataStore?.invalidate?.(["settingsInventory"]);
          if (guard ? !subjectAliasConfirmed(saved.subject, normalized, payload, guard)
              : saved.subject?.subject_id !== normalized || adminDeviceAlias(saved.subject.alias) !== alias) {
            throw new Error(t("state.apply_unconfirmed"));
          }
          // A subsequent mode job can fail independently. Don't replay an acknowledged rename.
          aliasInput.dataset.initialValue = alias;
          device.alias = alias;
          if (guard) guard.alias = saved.subject.alias;
          device.name = alias || saved.subject.display_name || device.hostname || device.ip;
          if (!modeDirty) return saved;
        }

        modePending = true;
        return fetchApiV2(`/subjects/${encodeURIComponent(normalized)}/mode`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            mode: mode.toLowerCase(),
            actor_scope: "admin",
            requested_by: "ui",
            run_now: false,
          }),
        });
      },
      job: (action) => action?.job?.job_id,
      refresh: async () => {
        modePending = false;
        dataStore?.invalidate?.(["settingsInventory", "settingsDisplay"]);
        let fresh;
        await waitForAppliedState(
          async () => { fresh = uniqueAdminDevice(await loadAdminDevices(true), normalized); },
          () => Boolean(fresh) && (!aliasDirty || fresh.alias === alias)
            && (!guard || (fresh.aliasGuard?.alias === guard.alias && fresh.mac === device.mac
              && fresh.inventory_role === device.inventory_role && fresh.implementation_kind === device.implementation_kind))
            && (!modeDirty || fresh.committedMode === mode),
          { timeoutMs: 30000 }
        );
        clearDynamicStatus("adminDevicesState");
        const freshRow = getAdminDeviceRow(normalized);
        const freshModeSelect = freshRow?.querySelector(`[data-admin-device="${CSS.escape(normalized)}"]`) || null;
        const freshSaveButton = freshRow?.querySelector(`[data-admin-save-device="${CSS.escape(normalized)}"]`) || null;
        return { resultTarget: freshRow || freshSaveButton || freshModeSelect || row || saveButton || modeSelect };
      },
    }).catch((error) => {
      if (modePending && subjectModeRejected(error) && modeSelect.value === mode
          && getAdminDeviceRow(normalized) === row) {
        modeSelect.value = device.override;
        delete modeSelect.dataset.editedValue;
        enhanceAdminSelects(row);
      }
      syncAdminDeviceSaveState(normalized);
    });
  }

  function getAdminVlessClientRow(clientId) {
    return document.querySelector(`[data-vless-client="${CSS.escape(String(clientId || ""))}"]`);
  }

  async function saveAdminVlessClientName(id, triggerNode) {
    const clientId = String(id || "").trim();
    if (!clientId) return;

    const input = document.querySelector(`input[data-admin-vless-name-for="${CSS.escape(clientId)}"]`);
    const row = getAdminVlessClientRow(clientId);
    const name = input ? input.value.trim() : "";

    await window.FwrouterUIAction.runAction({
      id: "admin.vless_client.rename",
      button: triggerNode,
      scope: row || triggerNode || input,
      resultTarget: el("adminDevicesState"),
      messageTarget: el("adminDevicesState"),
      disable: [input, triggerNode],
      pendingMessage: "status.saving",
      successMessage: "status.ok",
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2(`/xray/clients/${encodeURIComponent(clientId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          alias: name || null,
          requested_by: "ui",
        }),
      }),
      refresh: async () => {
        dataStore?.invalidate?.(["settingsInventory", "settingsDisplay"]);
        clearDynamicStatus("adminDevicesState");
        await loadAdminVlessClients(false);
        return { resultTarget: getAdminVlessClientRow(clientId) || triggerNode || input };
      },
    }).catch((e) => {
      if (!(e && e.status === 404)) return;
      adminVlessClients = adminVlessClients.map((client) => (
        getVlessClientId(client) === clientId
          ? { ...client, local_name: name }
          : client
      ));
      setDevVlessClients(adminVlessClients);
      setText("adminDevicesState", t("status.dev"));
      renderAdminDevices();
    });
  }

  async function deleteAdminVlessClient(id, triggerNode) {
    const clientId = String(id || "").trim();
    if (!clientId) return;

    const ok = window.confirm(t("admin.confirm.delete_vless"));
    if (!ok) return;

    const row = getAdminVlessClientRow(clientId);
    await window.FwrouterUIAction.runAction({
      id: "admin.vless_client.delete",
      button: triggerNode,
      scope: row || triggerNode,
      resultTarget: el("adminDevicesState"),
      messageTarget: el("adminDevicesState"),
      disable: [triggerNode],
      pendingMessage: "status.deleting",
      successMessage: "status.ok",
      failedMessage: "status.error_prefix",
      action: async () => fetchApiV2(`/xray/clients/${encodeURIComponent(clientId)}`, {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ requested_by: "ui" }),
      }),
      refresh: async () => {
        dataStore?.invalidate?.(["settingsInventory", "settingsDisplay"]);
        clearDynamicStatus("adminDevicesState");
        await loadAdminVlessClients(true);
      },
    }).catch((e) => {
      if (!(e && e.status === 404)) return;
      adminVlessClients = adminVlessClients.filter((client) => getVlessClientId(client) !== clientId);
      setDevVlessClients(adminVlessClients);
      setText("adminDevicesState", t("status.dev"));
      renderAdminDevices();
    });
  }

  function wire() {
    if (adminBootstrapped) return;
    adminBootstrapped = true;

    el("adminModeDirectBtn")?.addEventListener("click", () => saveAdminGlobalMode("DIRECT"));
    el("adminModeSelectiveBtn")?.addEventListener("click", () => saveAdminGlobalMode("SELECTIVE"));
    el("adminModeTunnelBtn")?.addEventListener("click", () => saveAdminGlobalMode("VPN"));

    el("autolistRefresh")?.addEventListener("click", refreshAllSubscriptions);
    el("autolistPing")?.addEventListener("click", () => {
      runAutolistManualCheck().catch((e) => {
        setText("autolistState", t("status.error_prefix", {
          message: actionMessage(e),
        }));
      });
    });
    window.FwrouterPingSelect?.onServerPingUpdated?.((detail) => {
      if ((document.documentElement.dataset.view || "") !== "admin") return;
      if (!adminBootstrapped) return;
      if (String(detail?.source || "") === "admin") return;
      loadAutolist({ liveMeasure: false, skipOverview: true });
    });

    el("autolistApplyCurrent")?.addEventListener("click", () => {
      if (!selectedAutolistServerKey) return;

      const isSelectedCurrent = selectedAutolistServerKey === adminCurrentServerId;
      const isManualCurrent = adminCurrentSource === "manual";

      if (isSelectedCurrent && isManualCurrent) {
        resetAutolistManualServer(el("autolistApplyCurrent"));
        return;
      }

      activateAutolistServer(selectedAutolistServerKey, el("autolistApplyCurrent"));
    });

    el("selectiveDefault")?.addEventListener("change", saveSelectiveDefault);

    el("adminDevicesRefresh")?.addEventListener("click", () => {
      if (adminDevicesTab === "vless") {
        loadAdminVlessClients(true);
      } else {
        loadAdminDevices(true);
      }
    });

    el("adminDevicesTabLan")?.addEventListener("click", () => setAdminDevicesTab("lan"));
    el("adminDevicesTabExternalNetwork")?.addEventListener("click", () => setAdminDevicesTab("external-network"));
    el("adminDevicesTabVless")?.addEventListener("click", () => setAdminDevicesTab("vless"));
    el("adminDevicesTabDocker")?.addEventListener("click", () => setAdminDevicesTab("docker"));
    el("adminDevicesTabHost")?.addEventListener("click", () => setAdminDevicesTab("host"));

    wireAutolistConfig();
    el("autolistRetry")?.addEventListener("click", () => saveAutolist());
    el("autolistDiscard")?.addEventListener("click", () => saveAutolist(true));

    document.addEventListener("change", (ev) => {
      const providerAuto = ev.target.closest("input[data-provider-auto]");
      if (providerAuto) {
        const row = providerAuto.closest(".admin-provider-member-row");
        const priority = row?.querySelector("input[data-provider-priority]");
        if (priority) priority.disabled = !providerAuto.checked;
        submitProviderMemberAction(providerAuto, "preferences", { auto: Boolean(providerAuto.checked) });
        return;
      }
      const providerPriority = ev.target.closest("input[data-provider-priority]");
      if (providerPriority) {
        let value = Number(providerPriority.value || 0);
        if (!Number.isFinite(value)) value = 0;
        value = Math.max(-1, Math.min(5, Math.trunc(value)));
        providerPriority.value = String(value);
        submitProviderMemberAction(providerPriority, "preferences", {
          auto: Boolean(providerPriority.closest(".admin-provider-member-row")?.querySelector("input[data-provider-auto]")?.checked),
          priority: value,
        });
        return;
      }
      const preference = ev.target.closest(preferenceInputs);
      if (preference && el("autoServerTable")?.contains(preference)) editPreference(preference);
    });

    document.addEventListener("input", (ev) => {
      const priority = ev.target.closest("input[data-auto-priority]");
      if (priority && el("autoServerTable")?.contains(priority)) return editPreference(priority, true);
      const aliasInput = ev.target.closest("input[data-admin-alias-for]");
      if (!aliasInput) return;
      aliasInput.dataset.editedValue = aliasInput.value.trim();
      syncAdminDeviceSaveState(aliasInput.dataset.adminAliasFor || "");
    });

    document.addEventListener("change", (ev) => {
      const modeSelect = ev.target.closest("select[data-admin-device]");
      if (!modeSelect) return;
      modeSelect.dataset.editedValue = modeSelect.value;
      syncAdminDeviceSaveState(modeSelect.dataset.adminDevice || "");
    });

    document.addEventListener("click", (ev) => {
      const providerSwitch = ev.target.closest("button[data-provider-switch]");
      if (providerSwitch) {
        ev.preventDefault();
        ev.stopPropagation();
        submitProviderMemberAction(providerSwitch, "switch");
        return;
      }
      const membersToggle = ev.target.closest("[data-topology-server]");
      if (membersToggle) {
        ev.preventDefault();
        ev.stopPropagation();
        toggleTopologyMembers(membersToggle.dataset.topologyServer || "", membersToggle);
        return;
      }
      const row = ev.target.closest("[data-auto-server-row]");
      if (!row || isInteractiveTarget(ev.target)) return;

      const name = row.dataset.autoServerRow || "";
      if (!name) return;
      if (autolistServerMeta.get(name)?.providerManagedLegacy) return;

      selectedAutolistServerKey = name;
      document.querySelectorAll("[data-auto-server-row]").forEach((candidate) => {
        candidate.classList.toggle("is-selected", candidate === row);
      });
      syncAutolistApplyButton();
    });

    document.addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-auto-sort]");
      if (!btn) return;

      const key = btn.dataset.autoSort || "";
      if (!key) return;

      if (autolistSortKey === key) {
        autolistSortDir = autolistSortDir === "asc" ? "desc" : "asc";
      } else {
        autolistSortKey = key;
        autolistSortDir = key === "name" ? "asc" : "desc";
      }

      renderAutolistServers();
    });

    document.addEventListener("click", (ev) => {
      const saveDeviceBtn = ev.target.closest("button[data-admin-save-device]");
      if (saveDeviceBtn) {
        const subjectId = saveDeviceBtn.dataset.adminSaveDevice || "";
        if (subjectId) saveAdminDevice(subjectId, saveDeviceBtn);
        return;
      }

      const saveVlessBtn = ev.target.closest("button[data-admin-save-vless-name]");
      if (saveVlessBtn) {
        const id = saveVlessBtn.dataset.adminSaveVlessName || "";
        if (id) saveAdminVlessClientName(id, saveVlessBtn);
        return;
      }

      const deleteVlessBtn = ev.target.closest("button[data-admin-delete-vless]");
      if (deleteVlessBtn) {
        const id = deleteVlessBtn.dataset.adminDeleteVless || "";
        if (id) deleteAdminVlessClient(id, deleteVlessBtn);
      }
    });

    syncAutolistApplyButton();

    loadAutolist({ liveMeasure: false });
    loadAdminVpnOverview({ silent: false });
    loadSelectiveDefault();
    loadAdminDevices(false);
    bindAdminRefreshOnReturn();

    enhanceAdminSelects(el("admin-top"));
  }

  document.addEventListener("fwrouter:view", (event) => {
    const view = event && event.detail ? event.detail.view : "";
    if (view === "admin") wire();
  });

  function applyAdminRoutingSummary(router) {
    if ((document.documentElement.dataset.view || "") !== "admin") return;
    const mode = resolveMode(String(router.global_mode || "SELECTIVE"));
    const current = mode === "DIRECT" ? "DIRECT" : window.FwrouterLabels.safeHumanServerLabel(router.current_server_name);
    updateAdminCurrentView(current, mode, router.current_server_source || "auto", router.current_server_id, router.server_mode, { skipAutolist: true });
    window.FwrouterUI.renderCurrentAutoProvenance(el("adminCurrentProvenance"), router, mode);
  }

  window.FwrouterUI?.subscribeVisibleRouterSummary?.(applyAdminRoutingSummary);

  document.addEventListener("fwrouter:locale", () => {
    if ((document.documentElement.dataset.view || "") !== "admin") return;
    updateAdminCurrentView(adminCurrentProxy, adminCurrentMode, adminCurrentSource, adminCurrentServerId, adminServerMode);
    const latestRouter = window.FwrouterUI?.currentRouterSummary?.();
    if (latestRouter) applyAdminRoutingSummary(latestRouter);
    showPreferenceState();
    renderAutolistServers();
    syncAdminDeviceTabs();
    renderAdminDevices();
    enhanceAdminSelects(el("admin-top"));
  });

  document.addEventListener("fwrouter:display-settings-updated", (event) => {
    if ((document.documentElement.dataset.view || "") !== "admin") return;
    const next = event && event.detail ? event.detail.display_settings : null;
    if (!next || typeof next !== "object") return;
    adminClientDisplaySettings = {
      ...adminClientDisplaySettings,
      ...next,
    };
    syncAdminDeviceTabs();
    renderAdminDevices();
  });
})();
