// Admin VPN-auto table rendering helpers.
(function () {
  const t = (key, params) => window.FwrouterI18n?.t(key, params) || key;
  const {
    escapeHtml,
    countryCodeToFlagEmoji,
    flagEmojiToCountryCode,
    stripLeadingFlagEmoji,
  } = window.FwrouterUI;

  function formatPing(delay) {
    if (window.FwrouterPingSelect?.formatPingValue) {
      return window.FwrouterPingSelect.formatPingValue(delay);
    }
    if (typeof delay === "number" && delay > 0) return `${delay} ms`;
    if (delay === 0 || delay === -1) return "timeout";
    return "—";
  }

  function renderPing(delay, status, pending) {
    if (window.FwrouterPingSelect?.renderPingCell) {
      return window.FwrouterPingSelect.renderPingCell({ pending, delay, status });
    }
    if (pending) return '<span class="ping-spinner" aria-hidden="true"></span>';
    return escapeHtml(formatPing(delay));
  }

  function renderEffectiveLatency(delay, status, pending) {
    if (pending || String(status || "").toLowerCase() === "checking") return `<span class="ping-status ping-status--value" title="${escapeHtml(t("manual_check.loading"))}">${escapeHtml(t("manual_check.loading"))}</span>`;
    const value = String(status || "unknown").toLowerCase();
    if (value === "usable" || value === "healthy") {
      const label = typeof delay === "number" && delay >= 0 ? `${delay} ms` : t("health.status.healthy");
      return `<span class="ping-status ping-status--value" title="${escapeHtml(label)}">${escapeHtml(label)}</span>`;
    }
    const key = value === "error" || value === "failed" || value === "unavailable" ? "health.status.error"
      : value === "no_data" ? "health.latency.no_data" : "health.status.unknown";
    const label = t(key);
    const freshness = value === "stale" ? t("health.evidence.stale") : "";
    return `<span class="ping-status ping-status--value"${freshness ? ` title="${escapeHtml(freshness)}"` : ""}>${escapeHtml(label)}</span>`;
  }

  function memberStatusKey(member) {
    const value = String(member?.status || "unknown").toLowerCase();
    if (value === "failed") {
      const reason = `${member?.error_code || ""} ${member?.error_message || ""}`.toLowerCase();
      return /timeout|timed.?out|deadline/.test(reason) ? "health.status.timeout" : "health.status.error";
    }
    if (value === "healthy") return "health.status.healthy";
    if (value === "unavailable") return "health.status.unavailable";
    if (value === "stale") return "health.status.stale";
    if (value === "unsupported") return "health.status.unsupported";
    return "health.status.unknown";
  }

  function logicalHealthKey(status) {
    const value = String(status || "unknown").toLowerCase();
    const canonical = ["healthy", "error", "unknown", "stale", "no_data"].includes(value)
      ? value : (window.FwrouterUserServers?.projectCanonicalHealth({ health_status: value }) || value);
    return `admin.autolist.logical_health.${canonical}`;
  }

  function logicalHealthStatus(status) {
    const value = String(status || "unknown").toLowerCase();
    if (["healthy", "error", "unknown", "stale", "no_data"].includes(value)) return value;
    return window.FwrouterUserServers?.projectCanonicalHealth({ health_status: value }) || "unknown";
  }

  function renderTopologySummary(topology) {
    const total = Number(topology?.totalMembers || 0);
    const usable = Number(topology?.usableMembers || 0);
    const status = logicalHealthStatus(topology?.healthStatus);
    const displayStatus = status === "stale" ? "unknown" : status;
    const health = t(logicalHealthKey(displayStatus));
    const freshness = String(status || "").toLowerCase() === "stale" ? t("health.evidence.stale") : "";
    const description = `${t("admin.autolist.logical_health_summary", { health, usable, total })}${freshness ? ` · ${freshness}` : ""}`;
    return `<span class="admin-server-health admin-server-health--${displayStatus}" role="status" aria-label="${escapeHtml(description)}" title="${escapeHtml(description)}">
      <span class="admin-server-health__indicator" aria-hidden="true"></span>
      <span class="admin-server-health__count">${escapeHtml(`${usable}/${total}`)}</span>
    </span>`;
  }

  function renderTopologyMembersHtml(members, pending) {
    const ordered = (Array.isArray(members) ? members : [])
      // A provider can advertise a former runtime member again.
      .filter((member) => member && (member.is_active !== false
        || (member.is_provider_member === true && member.provider_advertised === true)))
      .slice()
      .sort((left, right) => {
        const order = Number(left.member_order || 0) - Number(right.member_order || 0);
        if (order) return order;
        return String(left.member_id || "").localeCompare(String(right.member_id || ""));
      });
    if (!ordered.length) return `<div class="admin-server-members__empty">${escapeHtml(t("admin.autolist.members_empty"))}</div>`;
    const providerMembers = ordered.filter((member) => Boolean(member.is_provider_member));
    const ordinaryMembers = ordered.filter((member) => !member.is_provider_member);
    const sections = [];
    if (ordinaryMembers.length) sections.push(renderOrdinaryTopologyMembers(ordinaryMembers, pending));
    if (providerMembers.length) sections.push(renderProviderTopologyMembers(providerMembers, pending));
    return sections.join("");
  }

  function renderOrdinaryTopologyMembers(ordered, pending) {
    const rows = ordered.map((member) => {
      const index = Number(member.presentation_index || Number(member.member_order || 0) + 1);
      const status = String(member.status || "unknown").toLowerCase();
      const latency = status === "healthy"
        ? (typeof member.latency_ms === "number" && member.latency_ms >= 0 ? `${member.latency_ms} ms` : t("health.status.healthy"))
        : status === "failed" || status === "unavailable" ? t(memberStatusKey(member))
          : status === "stale" ? t("health.status.stale")
            : status === "unknown" && !member.checked_at ? t("health.latency.no_data")
              : t("health.status.unknown");
      const latencyHtml = pending
        ? '<span class="ping-spinner" role="status" aria-label="' + escapeHtml(t("manual_check.loading")) + '"></span>'
        : escapeHtml(latency);
      const active = Boolean(member.is_effective_active);
      return `<div class="admin-server-member-row admin-server-member-row--${escapeHtml(status)} ${active ? "is-effective-active" : ""}">
        <span class="admin-server-member-label">${escapeHtml(t("admin.autolist.member_label", { index }))}</span>
        <span class="admin-server-member-active ${active ? "is-active" : ""}" ${active ? `role="img" aria-label="${escapeHtml(t("admin.autolist.member_active"))}" title="${escapeHtml(t("admin.autolist.member_active"))}"` : "aria-hidden=\"true\""}><span aria-hidden="true"></span></span>
        <span class="admin-server-member-latency">${latencyHtml}</span>
        <span class="admin-server-member-health admin-server-member-health--${escapeHtml(status)}"><span class="admin-server-member-health__indicator" aria-hidden="true"></span>${escapeHtml(t(memberStatusKey(member)))}</span>
      </div>`;
    }).join("");
    return `<div class="admin-server-members-table" role="table" aria-label="${escapeHtml(t("admin.autolist.members"))}">
      <div class="admin-server-member-row admin-server-member-row--head" role="row">
        <span>${escapeHtml(t("admin.autolist.member_column.node"))}</span>
        <span>${escapeHtml(t("admin.autolist.member_column.active"))}</span>
        <span>${escapeHtml(t("admin.autolist.member_column.latency"))}</span>
        <span>${escapeHtml(t("admin.autolist.member_column.health"))}</span>
      </div>${rows}</div>`;
  }

  function renderProviderTopologyMembers(members, pending) {
    const groups = new Map();
    members.forEach((member) => {
      const key = `${String(member.provider_source_ref || "")}:${String(member.location_id || "")}`;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(member);
    });
    const html = [...groups.values()].map((group) => {
      const first = group[0] || {};
      const location = String(first.location_label || "").trim() || t("admin.provider.location");
      const rows = group.map((member) => {
        const index = Number(member.provider_member_ordinal || 1);
        const status = String(member.status || "unknown").toLowerCase();
        const latency = status === "healthy" && typeof member.latency_ms === "number"
          ? `${member.latency_ms} ms`
          : status === "failed" || status === "unavailable" ? t(memberStatusKey(member))
            : t("health.latency.no_data");
        const latencyHtml = pending
          ? `<span class="ping-spinner" role="status" aria-label="${escapeHtml(t("manual_check.loading"))}"></span>`
          : escapeHtml(latency);
        const technicalId = String(member.provider_member_id || "");
        const current = Boolean(member.is_provider_current);
        const applied = Boolean(member.is_provider_applied);
        const effective = Boolean(member.is_effective_active);
        const sourceRef = String(member.provider_source_ref || "");
        const protocol = String(member.provider_protocol || "");
        const memberId = String(member.provider_member_id || "");
        const locationId = String(member.location_id || "");
        const revision = Number(member.provider_binding_revision || 0);
        const commonAttrs = `data-provider-source="${escapeHtml(sourceRef)}" data-provider-member="${escapeHtml(memberId)}" data-provider-location="${escapeHtml(locationId)}" data-provider-protocol="${escapeHtml(protocol)}" data-provider-revision="${escapeHtml(String(revision))}"`;
        return `<div class="admin-provider-member-row admin-provider-member-row--${escapeHtml(status)}">
          <span class="admin-provider-member-label">${escapeHtml(`${t("admin.provider.member")} ${index}`)}<small class="admin-provider-member-id">${escapeHtml(technicalId)}</small></span>
          <span class="admin-provider-member-state">${current ? `<span class="admin-provider-badge is-current">${escapeHtml(t("admin.provider.current"))}</span>` : ""}${applied ? `<span class="admin-provider-badge is-applied">${escapeHtml(t("admin.provider.applied"))}</span>` : ""}${effective ? `<span class="admin-provider-badge is-effective">${escapeHtml(t("admin.provider.effective"))}</span>` : ""}${current && !applied ? `<span class="admin-provider-badge is-pending">${escapeHtml(t("admin.provider.pending"))}</span>` : ""}</span>
          <label class="admin-provider-member-auto"><input type="checkbox" ${member.auto_enabled ? "checked" : ""} ${commonAttrs} data-provider-auto />${escapeHtml(t("admin.provider.auto"))}</label>
          <label class="admin-provider-member-priority">${escapeHtml(t("admin.provider.priority"))}<input class="input input--mono" type="number" min="-1" max="5" step="1" value="${escapeHtml(String(member.priority ?? 0))}" ${member.auto_enabled ? "" : "disabled"} ${commonAttrs} data-provider-priority /></label>
          <span class="admin-provider-member-latency">${latencyHtml}</span>
          <span class="admin-provider-member-health admin-server-member-health--${escapeHtml(status)}"><span class="admin-server-member-health__indicator" aria-hidden="true"></span>${escapeHtml(t(memberStatusKey(member)))}</span>
          <button type="button" class="btn admin-provider-member-switch" ${current ? "disabled" : ""} ${commonAttrs} data-provider-switch>${escapeHtml(t("admin.provider.switch"))}</button>
        </div>`;
      }).join("");
      return `<section class="admin-provider-location" aria-label="${escapeHtml(location)}"><h4 class="admin-provider-location__title">${escapeHtml(location)}</h4><div class="admin-provider-members-table" role="table" aria-label="${escapeHtml(location)}"><div class="admin-provider-members-table__head" role="row"><span>${escapeHtml(t("admin.provider.member"))}</span><span>${escapeHtml(t("admin.provider.current"))} / ${escapeHtml(t("admin.provider.applied"))}</span><span>${escapeHtml(t("admin.provider.auto"))}</span><span>${escapeHtml(t("admin.provider.priority"))}</span><span>${escapeHtml(t("admin.autolist.member_column.latency"))}</span><span>${escapeHtml(t("admin.autolist.member_column.health"))}</span><span></span></div>${rows}</div><div class="admin-provider-action-status" data-provider-action-status aria-live="polite"></div></section>`;
    }).join("");
    return html || `<div class="admin-server-members__empty">${escapeHtml(t("admin.autolist.members_empty"))}</div>`;
  }

  function renderAdminServerName(name, meta, options) {
    const text = String(name || "").trim();
    const titleAttr = options?.suppressTitle ? "" : ` title="${escapeHtml(text)}"`;
    if (!text) return `<span class="picklist__label admin-server-label"${options?.suppressTitle ? "" : ` title="—"`}><span class="admin-server-icon-slot" aria-hidden="true"></span><span class="picklist__label-text">—</span></span>`;

    if (/^proxy(?:\s|$|\d)/i.test(text)) {
      return `<span class="picklist__label picklist__label--proxy admin-server-label"${titleAttr}><span class="picklist__flag picklist__flag--proxy admin-server-icon-slot" aria-hidden="true">🔌</span><span class="picklist__label-text">${escapeHtml(text)}</span></span>`;
    }

    const match = text.match(/^([a-z]{2})\s+(.+)$/i);
    const metaCode = String(meta?.countryCode || "").trim().toLowerCase() || flagEmojiToCountryCode(text);
    if (!match && !metaCode) {
      return `<span class="picklist__label admin-server-label"${titleAttr}><span class="admin-server-icon-slot" aria-hidden="true"></span><span class="picklist__label-text">${escapeHtml(text)}</span></span>`;
    }

    const code = (match ? match[1] : metaCode).toLowerCase();
    const rest = match ? match[2].trim() : stripLeadingFlagEmoji(text);
    const fallbackFlag = countryCodeToFlagEmoji(code);

    return `<span class="picklist__label admin-server-label"${options?.suppressTitle ? "" : ` title="${escapeHtml(rest)}"`}>
        <span class="picklist__flag-wrap admin-server-icon-slot" aria-hidden="true">
        <img
          class="picklist__flag-img"
          src="/static/flags/${escapeHtml(code)}.svg"
          alt=""
          loading="eager"
          decoding="async"
          onerror="this.style.display='none';if(this.nextElementSibling){this.nextElementSibling.style.display='inline-flex';}"
        />
        <span class="picklist__flag picklist__flag--fallback" style="display:none">${escapeHtml(fallbackFlag)}</span>
      </span>
      <span class="picklist__label-text">${escapeHtml(rest)}</span>
    </span>`;
  }

  function sortHead(label, key, sortKey, sortDir) {
    const active = sortKey === key;
    const arrow = active ? (sortDir === "asc" ? "↑" : "↓") : "";

    return `<button
      type="button"
      class="picklist__sort ${active ? "is-active" : ""}"
      data-auto-sort="${escapeHtml(key)}"
      title="${escapeHtml(t("admin.autolist.sort_title", { label }))}"
    >
      <span class="picklist__sort-label">${escapeHtml(label)}</span>
      <span class="picklist__sort-arrow" aria-hidden="true">${escapeHtml(arrow)}</span>
    </button>`;
  }

  function renderAutolistTableHtml(names, options) {
    const opts = options || {};
    const currentCandidates = Array.isArray(opts.currentCandidates) ? opts.currentCandidates : [];
    const currentEffectiveCandidates = Array.isArray(opts.currentEffectiveCandidates) ? opts.currentEffectiveCandidates : currentCandidates;
    const currentHiddenUser = Array.isArray(opts.currentHiddenUser) ? opts.currentHiddenUser : [];
    const currentPriorities = opts.currentPriorities || {};
    const autolistDelays = opts.autolistDelays instanceof Map ? opts.autolistDelays : new Map();
    const autolistStatuses = opts.autolistStatuses instanceof Map ? opts.autolistStatuses : new Map();
    const autolistServerMeta = opts.autolistServerMeta instanceof Map ? opts.autolistServerMeta : new Map();
    const adminCurrentServerId = String(opts.adminCurrentServerId || "");
    const selectedAutolistServerKey = String(opts.selectedAutolistServerKey || "");
    const activatingAutolistServerKey = String(opts.activatingAutolistServerKey || "");
    const pingPending = Boolean(opts.pingPending);

    const rows = (Array.isArray(names) ? names : []).map((name) => {
      const meta = autolistServerMeta.get(name) || {};
      const providerOnlyGroup = String(meta.kind || "") === "provider_vpn";
      const providerManagedLegacy = Boolean(meta.providerManagedLegacy);
      const vpnAutoExcluded = Boolean(meta.vpnAutoExcluded);
      const checkedAuto = currentCandidates.includes(name) && !providerManagedLegacy ? "checked" : "";
      const isVisible = !currentHiddenUser.includes(name);
      const checkedVisible = isVisible ? "checked" : "";
      const delay = autolistDelays.has(name) ? autolistDelays.get(name) : null;
      const pingStatus = autolistStatuses.get(name) || "";
      const priority = Number(currentPriorities[name] ?? 0);
      const isCurrent = Boolean(adminCurrentServerId && name === adminCurrentServerId);
      const isSelected = selectedAutolistServerKey && name === selectedAutolistServerKey;
      const isActivating = activatingAutolistServerKey && name === activatingAutolistServerKey;

      let nameHtml = renderAdminServerName(meta.label || name, meta, { suppressTitle: providerManagedLegacy });
      if (providerManagedLegacy) {
        nameHtml += ` <span class="admin-provider-managed-badge">${escapeHtml(t("admin.provider.managed_legacy"))}</span>`;
      } else if (vpnAutoExcluded) {
        nameHtml += ` <span class="admin-vpn-auto-excluded-badge" title="${escapeHtml(t("admin.autolist.exclusive_excluded_title"))}">${escapeHtml(t("admin.autolist.exclusive_excluded"))}</span>`;
      }
      const topology = meta.topology || {};
      const hasMemberExpansion = !providerManagedLegacy && topology.totalMembers > 0;
      const topologyHtml = `<div class="admin-server-topology"><span class="admin-server-topology__health-slot">${renderTopologySummary(topology)}</span><span class="admin-server-topology__toggle-slot">${hasMemberExpansion ? `<button type="button" class="admin-server-members-toggle" data-topology-server="${escapeHtml(name)}" aria-label="${escapeHtml(t("admin.autolist.members"))}" title="${escapeHtml(t("admin.autolist.members"))}" aria-expanded="false"><span aria-hidden="true"></span></button>` : ""}</span></div>`;
      const memberExpansionHtml = hasMemberExpansion
        ? `<div class="admin-server-members" data-topology-members="${escapeHtml(name)}" hidden></div>`
        : "";

      nameHtml += ` <span class="admin-server-current-slot"><span class="picklist__badge" data-auto-current-badge ${isCurrent ? "" : "hidden"}>${escapeHtml(t("admin.autolist.current"))}</span></span>`;

      const rowClass = [
        "server-matrix__row",
        "server-table__row",
        providerManagedLegacy ? "is-provider-managed-legacy" : "",
        vpnAutoExcluded ? "is-vpn-auto-excluded" : "",
        isCurrent ? "is-current" : "",
        isSelected ? "is-selected" : "",
        isActivating ? "is-activating" : "",
      ].filter(Boolean).join(" ");
      const rowTitle = providerManagedLegacy
        ? ""
        : ` title="${escapeHtml(t(vpnAutoExcluded ? "admin.autolist.exclusive_row_title" : "admin.autolist.row_title"))}"`;

      return `<div class="${rowClass}" data-auto-server-row="${escapeHtml(name)}"${rowTitle}>
        <div class="server-matrix__name server-table__cell"${providerManagedLegacy ? "" : ` title="${escapeHtml(vpnAutoExcluded ? t("admin.autolist.exclusive_row_title") : stripLeadingFlagEmoji(String(meta.label || name).replace(/^([a-z]{2})\s+/i, "").trim() || name))}"`}>
          ${nameHtml}${topologyHtml}
        </div>

        <div class="server-matrix__ping server-table__cell">
          ${renderEffectiveLatency(delay, pingStatus, pingPending)}
        </div>

        <label class="server-switch server-table__cell"${providerManagedLegacy ? "" : ` title="${escapeHtml(vpnAutoExcluded ? t("admin.autolist.exclusive_excluded_title") : t("admin.autolist.auto_title"))}"`}>
          <input type="checkbox" data-auto-candidate="${escapeHtml(name)}" ${checkedAuto} ${providerOnlyGroup || providerManagedLegacy ? "disabled" : ""}${vpnAutoExcluded ? ` aria-description="${escapeHtml(t("admin.autolist.exclusive_excluded_title"))}"` : ""} />
          <span class="server-switch__track"><span class="server-switch__thumb"></span></span>
        </label>

        <label class="server-switch server-table__cell"${providerManagedLegacy ? "" : ` title="${escapeHtml(t("admin.autolist.visible_title"))}"`}>
          <input type="checkbox" data-auto-visible="${escapeHtml(name)}" ${checkedVisible} ${providerOnlyGroup || providerManagedLegacy ? "disabled" : ""} />
          <span class="server-switch__track"><span class="server-switch__thumb"></span></span>
        </label>

        <div class="server-matrix__priority server-table__cell"${providerManagedLegacy ? "" : ` title="${escapeHtml(t("admin.autolist.priority_title"))}"`}>
          <input
            class="input input--mono"
            type="number"
            min="-1"
            max="5"
            step="1"
            value="${escapeHtml(String(priority))}"
            data-auto-priority="${escapeHtml(name)}"
            ${checkedAuto && !providerOnlyGroup && !providerManagedLegacy && !vpnAutoExcluded ? "" : "disabled"}
          />
        </div>
        ${memberExpansionHtml}
      </div>`;
    }).join("");

    return `<div class="server-matrix__head server-table__head">
      <div class="server-table__cell server-table__cell--name">${sortHead(t("admin.autolist.server"), "name", opts.sortKey, opts.sortDir)}</div>
      <div class="server-table__cell server-table__cell--ping">${sortHead(t("admin.autolist.ping"), "ping", opts.sortKey, opts.sortDir)}</div>
      <div class="server-table__cell server-table__cell--auto">${sortHead(t("admin.autolist.auto"), "auto", opts.sortKey, opts.sortDir)}</div>
      <div class="server-table__cell server-table__cell--visible">${sortHead(t("admin.autolist.visible"), "visible", opts.sortKey, opts.sortDir)}</div>
      <div class="server-table__cell server-table__cell--priority">${sortHead(t("admin.autolist.priority"), "priority", opts.sortKey, opts.sortDir)}</div>
    </div>
    <div class="server-matrix__body server-table__body">
      ${rows || `<div class="muted" style="padding:12px 0;">${escapeHtml(t("admin.autolist.empty"))}</div>`}
    </div>`;
  }

  function isConfirmedGlobalAuto(serverMode, source) {
    return String(serverMode || "").toUpperCase() === "AUTO"
      && String(source || "").trim().toLowerCase() === "auto";
  }

  function patchCurrentServerRows(root, currentServerId) {
    if (!root?.querySelectorAll) return;
    const current = String(currentServerId || "");
    root.querySelectorAll("[data-auto-server-row]").forEach((row) => {
      const isCurrent = Boolean(current && row.dataset?.autoServerRow === current);
      row.classList?.toggle("is-current", isCurrent);
      const badge = row.querySelector?.("[data-auto-current-badge]");
      if (badge) badge.hidden = !isCurrent;
    });
  }

  window.FwrouterAdminAutolist = {
    renderAdminServerName,
    renderAutolistTableHtml,
    renderTopologyMembersHtml,
    isConfirmedGlobalAuto,
    patchCurrentServerRows,
  };
})();
