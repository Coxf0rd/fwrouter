// Shared UI labels for mode/source/runtime/kind values.
(function () {
  const t = (key) => window.FwrouterI18n?.t(key) || key;

  const domainCategories = {
    local_client: "local_client",
    lan: "local_client",
    lan_client: "local_client",
    external_client: "external_client",
    explicit_external_client: "external_client",
    vless_client: "external_client",
    xray: "external_client",
    external_network_source: "external_network_source",
    external_network_client: "external_network_source",
    service: "service",
    docker: "service",
    docker_runtime: "service",
    host: "service",
    host_runtime: "service",
    infrastructure: "infrastructure",
    fwrouter: "infrastructure",
    router_core: "infrastructure",
  };

  function subjectDomainCategory(value) {
    const candidates = value && typeof value === "object"
      ? [value.domain_category, value.subject_role, value.inventory_role, value.subject_type, value.kind, value.implementation_kind]
      : [value];
    for (const candidate of candidates) {
      if (typeof candidate !== "string") continue;
      const key = candidate.trim().toLowerCase();
      if (Object.prototype.hasOwnProperty.call(domainCategories, key)) return domainCategories[key];
    }
    return "local_client";
  }

  function domainCategoryLabel(category) {
    const value = subjectDomainCategory(category);
    return ({
      local_client: t("domain.category.local_client"),
      external_client: t("domain.category.external_client"),
      external_network_source: t("domain.category.external_network_source"),
      service: t("domain.category.service"),
      infrastructure: t("domain.category.infrastructure"),
    }[value] || t("subject.kind.client"));
  }

  const implementationLabels = {
    lan: "LAN",
    xray: "Xray/VLESS",
    explicit_external_client: "Xray/VLESS",
    docker: "Docker",
    host: "Host",
    fwrouter: "FWRouter",
    mihomo: "Mihomo",
  };

  function implementationLabel(value) {
    const label = value?.implementation_label;
    if (typeof label === "string" && label.trim()) return label.trim();
    const kind = typeof value === "string" ? value : value?.implementation_kind || value?.subject_type;
    if (typeof kind !== "string") return "";
    const key = kind.trim().toLowerCase();
    return Object.prototype.hasOwnProperty.call(implementationLabels, key)
      ? implementationLabels[key] : kind.trim();
  }

  function settingsSubjectKindLabel(kind) {
    return domainCategoryLabel(subjectDomainCategory(kind));
  }

  function settingsModeLabel(mode) {
    const value = String(mode || "").toLowerCase();
    return ({
      global: t("mode.global"),
      direct: t("mode.direct"),
      selective: t("mode.selective"),
      vpn: t("mode.vpn"),
      disabled: t("mode.disabled"),
      enabled: t("mode.enabled"),
      forced_vpn: t("mode.forced_vpn"),
    }[value] || value || "-");
  }

  function compactModeLabel(mode) {
    const value = String(mode || "").toUpperCase();
    if (value === "GLOBAL") return t("mode.global");
    if (value === "DIRECT") return t("mode.direct");
    if (value === "VPN") return t("mode.vpn");
    if (value === "DISABLED") return t("mode.compact.disabled");
    if (value === "ENABLED") return t("mode.compact.enabled");
    return t("mode.selective");
  }

  function settingsSourceLabel(source) {
    const value = String(source || "").toLowerCase();
    return ({
      global: t("source.global"),
      admin_override: t("source.admin_override"),
      user_override: t("source.user_override"),
      emergency_direct: t("source.emergency_direct"),
      vless_forced_vpn: t("source.vless_forced_vpn"),
      inherited: t("source.inherited"),
    }[value] || value || "-");
  }

  function compactSourceLabel(source) {
    const value = String(source || "").trim().toLowerCase();

    if (value === "auto" || value === "vpn-auto") return t("source.compact.auto");
    if (value === "global") return t("source.compact.global");
    if (value === "manual") return t("source.compact.manual");
    if (value === "admin_locked" || value === "admin_override") return t("source.compact.admin");
    if (value === "user_override") return t("source.compact.user");
    if (value === "emergency_direct") return t("source.compact.emergency_direct");
    if (value === "inherited") return t("source.compact.inherited");

    return value ? value : t("source.compact.global");
  }

  function runtimeLabel(value) {
    const normalized = String(value || "").toLowerCase();
    return ({
      active: t("runtime.active"),
      inactive: t("runtime.inactive"),
      running: t("runtime.running"),
      stopped: t("runtime.stopped"),
      failed: t("runtime.failed"),
      degraded: t("runtime.degraded"),
      missing: t("runtime.missing"),
      not_configured: t("runtime.not_configured"),
    }[normalized] || normalized || "-");
  }

  function presentationState(input) {
    const raw = typeof input === "object" && input !== null ? input : { state: input };
    const explicitHealth = typeof raw.health === "object" && raw.health !== null
      ? String(raw.health.state || "").toLowerCase()
      : String(raw.health || "").toLowerCase();
    const canonicalStates = ["healthy", "warning", "degraded", "failed", "inactive", "disabled", "unknown"];
    const explicitState = explicitHealth || String(raw.projection?.state || raw.projection_state || raw.state || "").toLowerCase();
    if (canonicalStates.includes(explicitState) && explicitState !== "unknown") {
      return {
        state: explicitState,
        severity: explicitState === "failed"
          ? "error"
          : ["warning", "degraded"].includes(explicitState)
            ? "warning"
            : explicitState === "healthy"
              ? "info"
              : ["inactive", "disabled"].includes(explicitState) ? "inactive" : "info",
        label: t(`ux.state.${explicitState}`),
        summary: t(`ux.state.${explicitState}.summary`),
        action: ["warning", "degraded", "failed"].includes(explicitState)
          ? (raw.entity_type === "vpn" ? t("ux.action.check_vpn") : t("ux.action.check_diagnostics"))
          : "",
      };
    }
    const desiredMode = String(raw.desired_mode || raw.intent_mode || raw.mode || "").toLowerCase();
    const reconcile = String(raw.reconcile_state || raw.reconcile?.state || "").toLowerCase();
    const projection = String(raw.projection_state || raw.projection?.state || raw.status || raw.state || "").toLowerCase();
    const runtime = String(raw.runtime_state || raw.observed_state || raw.health || "").toLowerCase();
    const severity = String(raw.severity || raw.level || "").toLowerCase();
    const errorCode = String(raw.error_code || raw.reason_code || raw.reason || "").toLowerCase();
    const activeKnown = raw.is_active !== undefined || raw.active !== undefined;
    const isActive = raw.is_active !== undefined ? Boolean(raw.is_active) : Boolean(raw.active);
    const candidates = [severity, reconcile, projection, runtime, errorCode, explicitState].filter(Boolean);

    if (desiredMode === "disabled" || candidates.includes("disabled")) {
      return {
        state: "disabled",
        severity: "inactive",
        label: t("ux.state.disabled"),
        summary: t("ux.state.disabled.summary"),
        action: "",
      };
    }

    if ((activeKnown && !isActive) || candidates.includes("inactive") || candidates.includes("stopped") || candidates.includes("not_configured")) {
      return {
        state: "inactive",
        severity: "inactive",
        label: t("ux.state.inactive"),
        summary: t("ux.state.inactive.summary"),
        action: t("ux.action.wait_reconnect"),
      };
    }

    if (candidates.some((value) => ["failed", "failure", "error", "unavailable", "runtime_failed", "critical"].includes(value))) {
      return {
        state: "failed",
        severity: "error",
        label: t("ux.state.failed"),
        summary: t("ux.state.failed.summary"),
        action: raw.entity_type === "vpn" ? t("ux.action.check_vpn") : t("ux.action.check_diagnostics"),
      };
    }

    if (candidates.some((value) => ["drift", "degraded", "missing", "runtime_drift", "failed_adapter"].includes(value))) {
      return {
        state: "degraded",
        severity: "warning",
        label: t("ux.state.degraded"),
        summary: t("ux.state.degraded.summary"),
        action: t("ux.action.check_diagnostics"),
      };
    }

    if (candidates.some((value) => ["stale", "warning", "pending", "observation_stale", "intent_newer_than_runtime"].includes(value))) {
      return {
        state: "warning",
        severity: "warning",
        label: t("ux.state.warning"),
        summary: t("ux.state.warning.summary"),
        action: t("ux.action.refresh_diagnostics"),
      };
    }

    if (candidates.includes("unknown")) {
      return {
        state: "unknown",
        severity: "info",
        label: t("ux.state.unknown"),
        summary: t("ux.state.unknown.summary"),
        action: "",
      };
    }

    return {
      state: "healthy",
      severity: "info",
      label: t("ux.state.healthy"),
      summary: t("ux.state.healthy.summary"),
      action: "",
    };
  }

  function presentationLevelClass(state) {
    const ux = typeof state === "object" && state !== null ? state : presentationState(state);
    return ({
      healthy: "info",
      warning: "warning",
      degraded: "warning",
      failed: "error",
      inactive: "inactive",
      disabled: "inactive",
      unknown: "info",
    }[ux.state] || "info");
  }

  function settingsModeOptions(client) {
    const role = client.inventory_role;
    let choices;
    if (role === "router_core") choices = ["direct"];
    else if (role === "host_runtime" || role === "docker_runtime") choices = ["direct", "vpn", "disabled"];
    else if (role === "vless_client") choices = String(client.implementation_kind).toLowerCase() === "xray"
      ? ["vpn", "disabled"] : ["direct", "selective", "vpn", "disabled"];
    else if (role === "lan_client" || role === "external_network_source") choices = ["global", "direct", "selective", "vpn", "disabled"];
    else return [];

    const declared = client.supported_admin_modes;
    if (declared === undefined) return choices;
    if (!Array.isArray(declared)) return [];
    const supported = declared.map(value => typeof value === "string" ? value.trim().toLowerCase() : "");
    return choices.filter(mode => supported.includes(mode));
  }

  function subjectAliasPayload(alias, guard) {
    const payload = { alias: alias || null };
    if (!guard) return payload;
    if ((guard.alias !== null && typeof guard.alias !== "string") || typeof guard.mac_address !== "string" || !guard.mac_address
        || guard.is_active !== true || guard.inventory_role !== "lan_client" || guard.implementation_kind !== "lan") return null;
    payload.expected_alias = guard.alias;
    return payload;
  }

  function subjectAliasConfirmed(subject, id, payload, guard) {
    return subject?.subject_id === id && subject.alias === payload.alias
      && subject.detail?.mac_address === guard.mac_address && subject.subject_role === guard.inventory_role
      && subject.implementation_kind === guard.implementation_kind;
  }

  function subjectModeRejected(error) {
    // POST may return a conflict in an HTTP 200 envelope. Poll failures carry the terminal job.
    const status = error.job?.status || error.payload?.data?.status;
    return ["conflict", "failed", "cancelled"].includes(status) || error.status === 422;
  }

  function defaultEnabledModeFor(client) {
    const category = subjectDomainCategory(client);
    if (category === "external_client" || category === "service" || category === "infrastructure") return "direct";
    return "global";
  }

  function safeHumanServerLabel(value, unavailableKey = "routing.server_name_unavailable") {
    const label = String(value || "").trim();
    if (!label) return t(unavailableKey);
    if (/^(?:sub:)?[a-f0-9]{24,}$/i.test(label) || /^(?:sub:)?[a-z0-9_-]{36,}$/i.test(label) || /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(label)) {
      return t(unavailableKey);
    }
    return label;
  }

  window.FwrouterLabels = {
    subjectDomainCategory,
    domainCategoryLabel,
    implementationLabel,
    settingsSubjectKindLabel,
    settingsModeLabel,
    compactModeLabel,
    settingsSourceLabel,
    compactSourceLabel,
    runtimeLabel,
    presentationState,
    presentationLevelClass,
    settingsModeOptions,
    subjectAliasPayload,
    subjectAliasConfirmed,
    subjectModeRejected,
    defaultEnabledModeFor,
    safeHumanServerLabel,
  };
})();
