// Admin devices/Vless rendering helpers.
(function () {
  const t = (key, params) => window.FwrouterI18n?.t(key, params) || key;
  const {
    escapeHtml,
    trafficMetricLabel,
    formatTrafficBytes,
  } = window.FwrouterUI;
  const {
    compactModeLabel: modeLabel,
    compactSourceLabel: sourceLabel,
    subjectDomainCategory,
    settingsModeOptions,
    implementationLabel,
  } = window.FwrouterLabels;

  function formatObservedTraffic(item) {
    if (item?.available === false || typeof item?.bytes !== "number"
        || !Number.isFinite(item.bytes) || item.bytes < 0) return "—";
    return formatTrafficBytes(item.bytes);
  }

  function renderTrafficMetricPair(metrics) {
    const items = Array.isArray(metrics) ? metrics : [];
    if (!items.length) {
      return `
        <div class="device-row__traffic-grid">
          <div class="device-row__traffic-item">
            <span class="device-row__traffic-label">${escapeHtml(t("traffic.generic"))}</span>
            <strong class="mono">—</strong>
          </div>
        </div>
      `;
    }

    return `
      <div class="device-row__traffic-grid">
        ${items.map((item) => `
          <div class="device-row__traffic-item">
            <span class="device-row__traffic-label">${escapeHtml(trafficMetricLabel(item))}</span>
            <strong class="mono">${escapeHtml(formatObservedTraffic(item))}</strong>
          </div>
        `).join("")}
      </div>
    `;
  }

  function renderDeviceIcon(isExternalNetwork) {
    if (isExternalNetwork) {
      return `
        <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
          <circle cx="8" cy="8" r="2.3" fill="currentColor"></circle>
          <circle cx="15.8" cy="6.2" r="2.3" fill="currentColor"></circle>
          <circle cx="16" cy="15.8" r="2.3" fill="currentColor"></circle>
          <circle cx="8.2" cy="17.6" r="2.3" fill="currentColor"></circle>
          <path d="M9.8 8.2l3.8-.9M15.9 8.5v5M9.7 16.9l4-1.1M9.2 10l-1 5.1" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"></path>
        </svg>
      `;
    }

    return `
      <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
        <rect x="4.5" y="5.5" width="15" height="10" rx="2.4" fill="none" stroke="currentColor" stroke-width="1.7"></rect>
        <path d="M9 18.5h6M10.6 15.7v2.8M13.4 15.7v2.8" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"></path>
      </svg>
    `;
  }

  function renderVlessIcon() {
    return `
      <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
        <path d="M7.4 5.2h9.2a2.2 2.2 0 0 1 2.2 2.2v9.2a2.2 2.2 0 0 1-2.2 2.2H7.4a2.2 2.2 0 0 1-2.2-2.2V7.4a2.2 2.2 0 0 1 2.2-2.2Z" fill="none" stroke="currentColor" stroke-width="1.7"></path>
        <path d="M8.4 9.2h7.2M8.4 12h7.2M8.4 14.8h4.8" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"></path>
      </svg>
    `;
  }

  function renderSystemIcon(kind) {
    if (kind === "docker") {
      return `
        <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
          <rect x="4.5" y="9" width="15" height="8.5" rx="2.2" fill="none" stroke="currentColor" stroke-width="1.7"></rect>
          <path d="M7.2 9V6.4h3V9M11.4 9V5.4h3V9M15.6 9V7.2h2.2V9" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"></path>
        </svg>
      `;
    }
    if (kind === "host") {
      return `
        <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
          <rect x="5.5" y="4.5" width="13" height="15" rx="2.2" fill="none" stroke="currentColor" stroke-width="1.7"></rect>
          <path d="M8.5 8.5h7M8.5 12h7M8.5 15.5h3" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"></path>
        </svg>
      `;
    }
    return renderDeviceIcon(false);
  }

  function getVlessClientId(item) {
    return String(item?.id || item?.uuid || item?.client_id || item?.email || "").trim();
  }

  function getExternalClientId(item) {
    return getVlessClientId(item);
  }

  function shortSubscriptionPath(client) {
    const rawPath = String(client?.subscription_path || "").trim();
    const rawUrl = String(client?.subscription_url || "").trim();
    const fallbackAlias = String(client?.email || client?.name || client?.id || "").trim();

    const candidates = [rawPath, rawUrl, fallbackAlias].filter(Boolean);
    for (const candidate of candidates) {
      const text = String(candidate || "").trim();
      if (!text) continue;
      if (text.startsWith("/s/")) return text.split(/[?#]/, 1)[0];

      try {
        const url = new URL(text, "http://fwrouter.local");
        if (url.pathname.startsWith("/s/")) return url.pathname;
      } catch (_) {
        // Fall through to alias handling.
      }

      if (/^[A-Za-z0-9._-]{1,64}$/.test(text)) return `/s/${text}`;
    }

    return "";
  }

  function renderAdminVlessClientsHtml(clients) {
    const items = Array.isArray(clients) ? clients : [];
    if (!items.length) return `<div class="empty">${escapeHtml(t("admin.devices.no_external_clients"))}</div>`;

    return items.map((client) => {
      const id = getExternalClientId(client);
      const label = client.local_name || client.name || client.email || id || t("admin.devices.external_client");
      const displayId = shortSubscriptionPath(client) || client.email || client.uuid || id;
      const displayTitle = client.subscription_url || client.subscription_path || client.email || client.uuid || id;
      const trafficHtml = renderTrafficMetricPair(client.traffic_panel_metrics);
      const enabledLabel = client.enabled ? t("admin.devices.enabled") : t("admin.devices.disabled");
      const lastSeenValue = String(client.last_seen || "").trim();
      const lastSeenDate = lastSeenValue ? window.FwrouterSettingsEvents?.parseBackendTs(lastSeenValue) : null;
      const lastSeenDateTime = lastSeenDate && !Number.isNaN(lastSeenDate.getTime())
        ? ` datetime="${escapeHtml(lastSeenDate.toISOString())}"`
        : "";
      const lastSeenText = lastSeenValue
        ? (window.FwrouterSettingsEvents?.formatTs(lastSeenValue, { absolute: true, seconds: true }) || t("time.no_observation"))
        : t("time.no_observation");
      const implementation = implementationLabel(client.implementation_kind || "xray");
      const aggregateControls = client.is_aggregate
        ? `<div class="muted">${escapeHtml(t("admin.devices.subscription_group"))}</div>`
        : `
              <input
                class="input input--mono"
                data-admin-vless-name-for="${escapeHtml(id)}"
                value="${escapeHtml(client.local_name || client.name || "")}"
                placeholder="${escapeHtml(t("admin.devices.client_local_name"))}"
              />

              <button class="btn" data-admin-save-vless-name="${escapeHtml(id)}" type="button">
                ${escapeHtml(t("inventory.save"))}
              </button>

              <button class="btn btn--danger device-row__delete" data-admin-delete-vless="${escapeHtml(id)}" type="button">
                ${escapeHtml(t("inventory.delete"))}
              </button>
            `;

      return `
        <div class="device-row device-row--external-client" data-vless-client="${escapeHtml(id)}">
          <div class="device-row__icon device-row__icon--external-client" aria-hidden="true">
            ${renderVlessIcon()}
          </div>

          <div class="device-row__main">
            <div class="device-row__head">
              <div class="device-title">${escapeHtml(label)}</div>
              <div class="device-row__last-seen"><time data-admin-vless-last-seen${lastSeenDateTime}>${escapeHtml(lastSeenText)}</time></div>
              <div class="muted mono device-row__meta" title="${escapeHtml(displayTitle)}">
                ${escapeHtml(displayId)} · ${escapeHtml(enabledLabel)} · ${escapeHtml(t("inventory.info.implementation"))}: ${escapeHtml(implementation)}
              </div>
            </div>

            ${trafficHtml}

            <div class="device-actions device-actions--vless">
              ${aggregateControls}
            </div>
          </div>
        </div>
      `;
    }).join("");
  }

  function settingsVisibilityValue(visibility, key) {
    if (key && Object.prototype.hasOwnProperty.call(visibility, key)) {
      return Boolean(visibility[key]);
    }
    return true;
  }

  function settingsSlug(value) {
    return String(value || "")
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9_]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 64);
  }

  function externalNetworkSystemId(device) {
    const explicit = settingsSlug(device?.display_system_id);
    if (explicit) return explicit;
    const implementation = String(device?.implementation_kind || device?.subject_type || "").trim().toLowerCase();
    const slug = settingsSlug(implementation || "external");
    return slug ? `external-network-${slug}` : "";
  }

  function settingsItemVisible(device, displaySettings) {
    const settings = displaySettings || {};
    const visibility = settings.system_visibility && typeof settings.system_visibility === "object"
      ? settings.system_visibility
      : {};
    const kind = String(device?.inventory_role || "");
    const visibilityKey = ({
      lan_client: "lan",
      external_network_source: "external_network_source",
      vless_client: "vless_client",
      docker_runtime: "docker",
      host_runtime: "host",
    }[kind] || kind);
    if (!settingsVisibilityValue(visibility, visibilityKey)) {
      return false;
    }
    if (kind === "external_network_source") {
      const concreteKey = externalNetworkSystemId(device);
      return settingsVisibilityValue(visibility, concreteKey);
    }
    return true;
  }

  function splitDevices(devices, displaySettings) {
    const list = (Array.isArray(devices) ? devices : [])
      .filter((d) => settingsItemVisible(d, displaySettings));
    const services = list.filter((d) => subjectDomainCategory(d) === "service");
    const infrastructure = list.filter((d) => subjectDomainCategory(d) === "infrastructure");
    return {
      lan: list.filter((d) => String(d.inventory_role || "") === "lan_client"),
      externalNetwork: list.filter((d) => String(d.inventory_role || "") === "external_network_source"),
      docker: list.filter((d) => String(d.inventory_role || "") === "docker_runtime"),
      host: list.filter((d) => String(d.inventory_role || "") === "host_runtime"),
      localClients: list.filter((d) => subjectDomainCategory(d) === "local_client"),
      externalClients: list.filter((d) => subjectDomainCategory(d) === "external_client"),
      networkSources: list.filter((d) => subjectDomainCategory(d) === "external_network_source"),
      services,
      infrastructure,
    };
  }

  function adminDeviceMode(value) {
    const mode = typeof value === "string" ? value.trim().toUpperCase() : "";
    return ["GLOBAL", "DIRECT", "VPN", "SELECTIVE", "DISABLED"].includes(mode) ? mode : "";
  }

  function adminDeviceModeOptions(device) {
    const role = device.inventory_role;
    if (!adminDeviceMode(device.override)
        || (device.supported_admin_modes !== undefined && !Array.isArray(device.supported_admin_modes))
        || !["lan_client", "external_network_source", "host_runtime", "docker_runtime", "router_core"].includes(role)) return [];
    const choices = role === "router_core" ? ["direct"] : settingsModeOptions(device);
    const supported = Array.isArray(device.supported_admin_modes)
      ? device.supported_admin_modes.map(adminDeviceMode) : null;
    // Admin can display an existing disabled policy, but the power action belongs to Settings.
    return choices.map(adminDeviceMode).filter((mode) =>
      mode && mode !== "DISABLED" && (!supported || supported.includes(mode)));
  }

  function renderAdminDeviceRows(devices, cleanHostname) {
    const items = Array.isArray(devices) ? devices : [];
    if (!items.length) return `<div class="empty">${escapeHtml(t("admin.devices.no_active"))}</div>`;

    return items.map((d) => {
      const mode = adminDeviceMode(d.override);
      const effective = adminDeviceMode(d.effective_mode);
      // The current policy can cancel an edit even when it isn't an allowed write target.
      const options = adminDeviceModeOptions(d);
      const readOnly = !options.some((value) => value !== mode);
      const label = d.name || cleanHostname(d.hostname) || d.ip || "";
      const hasMac = !!(d.mac && d.mac.length);
      const domainCategory = subjectDomainCategory(d);
      const isExternalNetwork = domainCategory === "external_network_source";
      const subjectType = String(d.subject_type || d.implementation_kind || (isExternalNetwork ? "tailscale" : "lan")).toLowerCase();
      const isSystem = domainCategory === "service" || domainCategory === "infrastructure";
      const subjectId = String(d.id || "");

      const metaParts = [];
      if (d.ip) metaParts.push(escapeHtml(d.ip));
      if (d.mac) metaParts.push(escapeHtml(d.mac));
      if (isSystem && d.hostname) metaParts.push(escapeHtml(d.hostname));
      const implementation = implementationLabel(d);
      if (implementation) metaParts.push(`${escapeHtml(t("inventory.info.implementation"))}: ${escapeHtml(implementation)}`);
      const meta = metaParts.join(" · ");
      const trafficHtml = renderTrafficMetricPair(d.traffic_panel_metrics);

      const iconClass = isSystem
        ? `device-row__icon device-row__icon--${escapeHtml(subjectType)}`
        : isExternalNetwork
        ? "device-row__icon device-row__icon--external-network"
        : "device-row__icon device-row__icon--lan";

      const nameControl = hasMac
        ? `<input class="input input--mono" data-admin-alias-for="${escapeHtml(subjectId)}" data-initial-value="${escapeHtml(String(d.name || ""))}" value="${escapeHtml(d.name || "")}" placeholder="${escapeHtml(t("admin.devices.device_name"))}" />`
        : (
            isExternalNetwork
              ? `<div class="muted device-row__readonly">${escapeHtml(t("admin.devices.external_network_name"))}</div>`
              : `<input class="input input--mono" data-admin-alias-for="${escapeHtml(subjectId)}" data-initial-value="${escapeHtml(String(d.name || ""))}" value="${escapeHtml(d.name || "")}" placeholder="${escapeHtml(t("admin.devices.device_name"))}" />`
          );

      return `
        <div class="device-row" data-admin-device-row="${escapeHtml(subjectId)}">
          <div class="${iconClass}" aria-hidden="true">
            ${isSystem ? renderSystemIcon(subjectType) : renderDeviceIcon(isExternalNetwork)}
          </div>

          <div class="device-row__main">
            <div class="device-row__head">
              <div class="device-title">${escapeHtml(label)}</div>
              <div class="muted mono device-row__meta">${meta}</div>
            </div>

            ${trafficHtml}

            <div class="muted settings-client-row__foot">
              ${escapeHtml(t("admin.devices.policy_line", {
                policy: mode ? modeLabel(mode) : "—",
                current: effective ? modeLabel(effective) : "—",
                source: d.mode_source ? sourceLabel(d.mode_source) : "—",
              }))}
            </div>

            <div class="device-actions">
              ${nameControl}

              <select class="input" data-admin-device="${escapeHtml(subjectId)}" data-initial-value="${mode}"${readOnly ? " disabled" : ""}>
                ${options.includes(mode) ? "" : `<option value="${mode}" selected${readOnly ? " disabled" : ""}>${mode ? escapeHtml(modeLabel(mode)) : "—"}</option>`}
                ${options.map((value) => `<option value="${value}"${value === mode ? " selected" : ""}>${escapeHtml(modeLabel(value))}</option>`).join("")}
              </select>

              <button class="btn" type="button" data-admin-save-device="${escapeHtml(subjectId)}" disabled>${escapeHtml(t("inventory.save"))}</button>
            </div>
          </div>
        </div>
      `;
    }).join("");
  }

  window.FwrouterAdminDevices = {
    adminDeviceMode,
    adminDeviceModeOptions,
    splitDevices,
    renderAdminDeviceRows,
    renderAdminVlessClientsHtml,
  };
})();
