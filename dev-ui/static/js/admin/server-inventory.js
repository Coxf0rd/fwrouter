import { showPending, reportRead, watchForm } from "../core/interaction.js";
import { $, esc, icon } from "../core/dom.js";
import { t, tr as l } from "../core/i18n.js";
import {
  api,
  has,
  invalid,
  errorText,
  requireComplete,
  observationTime,
  observationWindow,
  redrawOnExpiry,
  readOnly,
  readDenied,
  recordRead,
} from "../core/backend.js";
import { state, save } from "../core/state.js";
import { touch, announce, notify } from "../core/activity.js";
import { createTable, clipped } from "../core/table.js";
import { modes, servers } from "../demo/data.js";
import { na, stamp } from "../core/format.js";

let expiryTimer;
let snapshot = null,
  reading = false,
  running = null,
  job = null,
  feedback = "",
  loadError = false,
  stale = false,
  revision = null;
const priorityDrafts = new Map();
const flags = ["de", "nl", "fi", "fr"];
const id = (v) => typeof v === "string" && Boolean(v.trim());
const text = (v) => (id(v) ? v : null);
const targetMode = (m) => (m === "auto" || m === "manual" ? m : null);
const routeMode = (m) => (Object.hasOwn(modes, m) ? m : null);
const flag = (code) =>
  flags.includes(code) ? `<i class="flag ${code}" aria-hidden="true"></i>` : "";
const modeLabel = (mode) =>
  mode === "auto"
    ? l("Авто", "Auto")
    : mode === "manual"
      ? l("Вручную", "Manual")
      : null;
// Configuration changes share one lane because they can influence the same VPN target.
// Ping is observational and has its own lane and resumable operation ID.
let pingRunning = null,
  pingJob = null,
  readQueue = Promise.resolve();
const busy = () => reading || !!running || !!job;
const currentOperation = () => running ?? job?.operation;
const setBusy = (el, value) => {
  el.classList.toggle("table-busy-icon", value);
  el.setAttribute("aria-busy", value);
};
const safeError = (e) =>
  errorText(e) || l("Причина не указана.", "No reason reported.");
const demoMode = () =>
  state.serverSelectionMode === "manual" ||
  (state.serverSelectionMode == null && state.server > 0)
    ? "manual"
    : "auto";
function demoSnapshot() {
  const mode = demoMode(),
    target =
      mode === "manual"
        ? (state.demoServerId ?? servers[state.server]?.[0] ?? servers[0]?.[0])
        : servers[0]?.[0];
  return {
    items: servers.map(([name, code, ru, en, latency]) => {
      const pref = state.demoServerPrefs[name];
      return {
        id: name,
        name,
        country: l(ru, en),
        countryCode: code,
        sourceName: "VPN-auto",
        present: true,
        canSelect: true,
        check: { state: "available", latencyMs: latency },
        auto: {
          enabled: pref?.enabled ?? true,
          eligible: pref?.enabled ?? true,
          priority: pref?.priority ?? null,
        },
      };
    }),
    activeServerId: state.mode === "DIRECT" ? null : target,
    selection: { mode, targetServerId: target, autoAvailable: true },
    routing: {
      mode: state.mode,
      fallback: state.fallback,
      vpnState: state.mode === "DIRECT" ? "down" : "up",
    },
    vpnAuto: { scope: { kind: "all" } },
  };
}
const view = () => (api ? snapshot : demoSnapshot());
function sourceNames(r) {
  if (readOnly)
    return !stale && id(r.providerName) ? [l("Поставщик: ", "Provider: ") + r.providerName] : [];
  return [
    ...(Array.isArray(r.sourceNames) && r.sourceNames.length
      ? r.sourceNames
      : [r.sourceName]),
    r.providerName,
  ].filter(id);
}
export function serverStatus(row, failedRead = false, now = Date.now()) {
  if (row.present === false) return "removed";
  if (failedRead || observationWindow(row.check, now) !== "current")
    return "unknown";
  return ["available", "unavailable", "failed"].includes(row.check.state)
    ? row.check.state : "unknown";
}
const checkState = (r) => {
  if (readOnly) return serverStatus(r, stale);
  if (r.present === false) return "removed";
  const ts = Date.parse(r.check?.freshUntil);
  if (Number.isFinite(ts) && ts <= Date.now()) return "stale";
  return Object.hasOwn(checks, r.check?.state) ? r.check.state : "unknown";
};
const checks = {
  available: ["Доступен", "Available", "green"],
  unavailable: ["Недоступен", "Unavailable", "error"],
  checking: ["Проверяется", "Checking", "warn"],
  failed: ["Ошибка проверки", "Check failed", "error"],
  stale: ["Устарело", "Stale", "warn"],
  removed: ["Нет в источнике", "Missing from source", "neutral"],
  unknown: readOnly ? ["Неизвестно", "Unknown", "neutral"] : ["—", "—", "neutral"],
};
const rowCheckState = (r) => checkState({ ...r, check: displayedCheck(r) });
const checkTitle = (r) => l(...checks[rowCheckState(r)]);
function rawLatency(check) {
  return check &&
    typeof check.latencyMs === "number" &&
    Number.isFinite(check.latencyMs) &&
    check.latencyMs >= 0 &&
    (!api || Number.isFinite(Date.parse(check.checkedAt)))
    ? check.latencyMs
    : null;
}
function pingOperation() {
  return pingRunning ?? pingJob?.operation;
}
function displayedCheck(r) {
  return pingOperation()?.checks?.get(r.id) ?? r.check;
}
export const latencyOf = (r) => {
  const c = displayedCheck(r);
  return r.present !== false &&
    ["available", "stale"].includes(checkState({ ...r, check: c }))
    ? rawLatency(c)
    : null;
};
const spinner = (label) =>
  `<span class="mini-spinner" role="img" aria-label="${esc(label)}"></span>`;
const pingLabel = () => l("Проверяется задержка", "Checking latency");
const signalPaths = {
  available:
    '<path d="M2 5a10 10 0 0 1 12 0M4.5 8a6 6 0 0 1 7 0M7 11a2 2 0 0 1 2 0"/><circle cx="8" cy="13.5" r=".6"/>',
  unavailable:
    '<path d="M2 5a10 10 0 0 1 12 0M4.5 8a6 6 0 0 1 7 0M6 11l4 4m0-4-4 4"/>',
  stale: '<circle cx="8" cy="8" r="6"/><path d="M8 4.5v4l2 1.5"/>',
  unknown: '<circle cx="8" cy="8" r="6"/><path d="M5.6 8h4.8"/>',
};
function pingCell(r) {
  const op = pingOperation(),
    c = displayedCheck(r),
    status = checkState({ ...r, check: c });
  const processing =
    !!(op?.pingIds.has(r.id) && !op.checks.has(r.id)) || status === "checking";
  const level =
    (!readOnly && stale) || status === "stale"
      ? "stale"
      : status === "available"
        ? "available"
        : ["failed", "unavailable"].includes(status)
          ? "unavailable"
          : "unknown";
  const val = processing ? rawLatency(r.check) : latencyOf(r);
  const milliseconds = (n) => Math.round(n) + l(" мс", " ms");
  const label = readOnly ? l(...checks[status]) : val === null ? "—" : milliseconds(val);
  const checked = observationTime(c?.checkedAt) <= Date.now();
  // A dated sample without an expiry is history, not current availability.
  const cached = readOnly && !stale && r.present === true && status === "unknown" &&
    checked && ["available", "unavailable", "failed"].includes(c?.state) &&
    (c.freshUntil == null || observationWindow(c) === "expired");
  const previous = cached && c.state === "available" ? rawLatency(c) : null;
  const measurement = readOnly && status === "available"
    ? val === null ? na() : milliseconds(val)
    : cached ? l("Ранее: ", "Previously: ") +
      (previous === null ? l(...checks[c.state]) : milliseconds(previous)) : "";
  const caption = [
    processing
      ? pingJob && !pingRunning
        ? l("Статус Ping не подтверждён", "Ping status unconfirmed")
        : pingLabel()
      : null,
    status === "unknown"
      ? l("Доступность неизвестна", "Availability unknown")
      : l(...checks[status]),
    measurement,
    stale && status !== "stale" ? l("Данные устарели", "Stale data") : null,
    !readOnly || checked
      ? l("Последняя проверка: ", "Last check: ") + stamp(c?.checkedAt)
      : null,
    cached ? l("В кэше: ", "Cached: ") + l(...checks[c.state]) : null,
    c?.reason,
    processing && val !== null
      ? l("Предыдущее измерение", "Previous measurement")
      : null,
  ]
    .filter(Boolean)
    .join(" · ");
  const detail = measurement ? `<small class="tool-row-caption">${measurement}</small>` : "";
  return `<span class="ping-reading signal-${level}${processing ? " ping-previous" : ""}" tabindex="0" role="img" title="${esc(caption)}" aria-label="${esc(readOnly ? caption : caption + " · " + label)}">${processing ? spinner(pingLabel()) : `<svg class="server-signal" viewBox="0 0 16 16" aria-hidden="true">${signalPaths[level]}</svg>`}<span aria-hidden="true">${label}${detail}</span></span>`;
}
function updatePingProgress(operation, response) {
  if (operation?.method !== "checkServers" || !response?.progress) return;
  const progress = response.progress;
  if (Array.isArray(progress.checks))
    for (const row of progress.checks) {
      if (
        !operation.pingIds.has(row?.serverId) ||
        !row.check ||
        typeof row.check !== "object" ||
        !["available", "unavailable", "failed", "stale", "unknown"].includes(
          row.check.state,
        )
      )
        continue;
      const previous = operation.checks.get(row.serverId),
        ts = Date.parse(row.check.checkedAt),
        old = Date.parse(previous?.checkedAt);
      if (
        previous &&
        Number.isFinite(old) &&
        (!Number.isFinite(ts) || ts < old)
      )
        continue;
      operation.checks.set(row.serverId, row.check);
    }
  if (
    Number.isInteger(progress.completed) &&
    Number.isInteger(progress.total) &&
    progress.completed >= 0 &&
    progress.completed <= progress.total &&
    (!operation.progress || progress.completed >= operation.progress.completed)
  )
    operation.progress = {
      completed: progress.completed,
      total: progress.total,
    };
  renderServerInventory();
}
const priorityOf = (r) =>
  !(readOnly && stale) && Number.isSafeInteger(r?.auto?.priority) && r.present !== false
    ? r.auto.priority
    : null;
function hostSelection(s) {
  return s?.selection ?? {};
}
function selectionInFlight(s) {
  return hostSelection(s).pending ?? null;
}
function canSelect(r, s) {
  const sel = hostSelection(s);
  return (
    r?.present !== false &&
    r?.canSelect === true &&
    !(sel.mode === "manual" && sel.targetServerId === r.id)
  );
}
function hasManual() {
  return !readOnly && (!api || has("setServerSelection") || has("activateServer"));
}
function hasAuto() {
  return !readOnly && (!api || has("setServerSelection") || has("returnServerToAuto"));
}
function autoReason(s) {
  const sel = hostSelection(s);
  if (readOnly)
    return sel.autoAvailable === false
      ? l("Для VPN-auto в списке нет подтверждённых кандидатов.", "No confirmed VPN-auto candidates in the snapshot.")
      : null;
  return sel.autoAvailable === false
    ? sel.autoReason ||
        l("VPN-auto сейчас недоступен.", "VPN-auto is currently unavailable.")
    : !hasAuto()
      ? l(
          "API возврата к VPN-auto не подключён.",
          "The return to VPN-auto API is not connected.",
        )
      : null;
}
export function renderServerObservation(s, failedRead) {
  // The read-only facade observes the default Mihomo cache, not the selected VPN adapter.
  const vpn = readOnly && (failedRead || !["VPN", "SELECTIVE", "GLOBAL"].includes(s?.routing?.mode))
    ? null : s?.routing?.vpnState;
  const activeId = s?.activeServerId;
  const active = !readOnly || (vpn === "up" && id(activeId))
    ? s?.items.find((r) => r.id === activeId && (!readOnly || r.present === true)) : undefined;
  $("adminServerCurrent").textContent =
    active?.name ?? (!readOnly && activeId ? l("Нет в инвентаре", "Not in inventory") : "—");
  $("activeFlag").hidden = !flags.includes(active?.countryCode);
  $("activeFlag").className =
    "flag " + (flags.includes(active?.countryCode) ? active.countryCode : "");
  const badge = $("adminVpnState");
  if (readOnly) {
    document.querySelector("[data-t=activeServer]").textContent =
      l("Сервер по прошлому наблюдению Mihomo", "Previously observed Mihomo server");
    badge.textContent = vpn === "up"
      ? l("Ранее Mihomo был запущен (кэш)", "Mihomo was running earlier (cached)")
      : vpn === "down" ? l("Ранее: ошибка Mihomo (кэш)", "Earlier Mihomo error (cached)")
        : l("Неизвестно", "Unknown");
    badge.className = "badge neutral";
  } else {
    badge.textContent = vpn === "up"
      ? l("VPN активен", "VPN active")
      : vpn === "down" ? l("VPN не активен", "VPN inactive")
        : l("Состояние VPN неизвестно", "VPN status unknown");
    badge.className = "badge " + (vpn === "up" ? "green" : vpn === "down" ? "warn" : "neutral");
  }
  return active;
}
function renderGlobal(s) {
  const mode = readOnly && s?.routing?.mode === "GLOBAL"
    ? "GLOBAL" : routeMode(s?.routing?.mode),
    local = mode === "GLOBAL" ? ["Global", "Global"] : mode ? modes[mode] : null,
    active = renderServerObservation(s, stale),
    sel = hostSelection(s),
    choice = modeLabel(sel.mode);
  $("modeTitle").textContent = local
    ? l(local[0], local[1])
    : l("Режим неизвестен", "Mode unknown");
  $("modeHelp").textContent = !local
    ? l("Нет подтверждённого состояния маршрутизации.", "No confirmed routing state.")
    : readOnly
      ? l("Заданный режим. Применение не подтверждено.",
          "Configured mode. Runtime application is unconfirmed.")
      : l(local[2], local[3]);
  $("activeServerSource").textContent =
    (readOnly
      ? choice && l("Выбор по снимку: ", "Selection in snapshot: ") + choice
      : [choice, ...(active ? sourceNames(active).slice(0, 1) : [])]
          .filter(Boolean)
          .join(" · ")) ||
    l("Источник выбора не подтверждён", "Selection source unconfirmed");
  $("adminSelectiveInline").hidden = $("modeDivider").hidden =
    mode !== "SELECTIVE";
  $("selectiveDefault").value = ["DIRECT", "VPN"].includes(s?.routing?.fallback)
    ? s.routing.fallback
    : "";
  showPending(
    $("selectiveDefault"),
    currentOperation()?.method === "setRoutingSettings" &&
      !!currentOperation()?.args[0]?.fallback,
  );
  $("selectiveDefault").disabled =
    readOnly || busy() || stale || (!!api && !has("setRoutingSettings"));
  document.querySelectorAll("[data-mode]").forEach((b) => {
    const active = b.dataset.mode === mode;
    b.classList.toggle("is-active", active);
    if (readOnly && !mode) b.removeAttribute("aria-pressed");
    else b.setAttribute("aria-pressed", active);
    setBusy(
      b,
      currentOperation()?.method === "setRoutingSettings" &&
        currentOperation()?.args?.[0]?.mode === b.dataset.mode,
    );
    b.disabled =
      readOnly || busy() || stale || (!!api && (!s || !has("setRoutingSettings")));
  });
}
function allowedAuto(r) {
  return (
    r.present !== false &&
    r.auto?.editable !== false &&
    typeof r.auto?.enabled === "boolean" &&
    (!readOnly && (!api || has("setServerAuto")))
  );
}
function autoReasonForRow(r) {
  return (
    r.auto?.editReason ??
    (r.present === false
      ? l(
          "Сервер больше не в источнике.",
          "The server is no longer in its source.",
        )
      : r.auto?.editable === false
        ? l("Участие нельзя изменить.", "Participation cannot be changed.")
        : typeof r.auto?.enabled !== "boolean"
          ? l(
              "Настройка участия неизвестна.",
              "Participation setting is unknown.",
            )
          : api && !has("setServerAuto")
            ? l(
                "API управления участием не подключён.",
                "Participation API is not connected.",
              )
            : "")
  );
}
// Eligibility is not a ping result or evidence of an active connection.
function autoStatus(r) {
  const { enabled, eligible } = r.auto ?? {};
  if (stale || r.present !== true || typeof enabled !== "boolean" ||
      typeof eligible !== "boolean" || (eligible && (!enabled || snapshot?.selection?.autoAvailable === false)))
    return "unknown";
  return eligible ? "candidate" : enabled ? "excluded" : "off";
}
function autoStatusLabel(status) {
  switch (status) {
    case "candidate": return l("Кандидат", "Candidate");
    case "excluded": return l("Включено, не кандидат", "Enabled, not a candidate");
    case "off": return l("Выключено", "Off");
    default: return l("Неизвестно", "Unknown");
  }
}
const autoLabel = (r) => autoStatusLabel(autoStatus(r));
function snapshotTarget(r, sel) {
  return !stale && r?.present === true && r.id === sel.targetServerId &&
    (sel.mode === "manual" || (sel.mode === "auto" && autoStatus(r) === "candidate"));
}
function autoCell(r, key) {
  if (readOnly) return autoLabel(r);
  const enabled = r.auto?.enabled === true,
    op = currentOperation(),
    applying = op?.kind === "participation" && op.rowId === r.id;
  const title =
    autoReasonForRow(r) ||
    (enabled
      ? l("Автовыбор разрешён", "Auto-selection allowed")
      : l("Исключён из автовыбора", "Excluded from auto-selection"));
  return `<button class="server-switch" type="button" role="switch" aria-checked="${enabled}" aria-busy="${applying}" aria-label="${esc(l("Участие в VPN-auto: ", "VPN-auto participation: ") + r.name)}" title="${esc(title)}" data-server-switch="${key}" data-focus-key="auto:${key}" ${busy() || stale || !allowedAuto(r) ? "disabled" : ""}><span class="switch-thumb"></span>${applying ? spinner(l("Сохраняется участие", "Saving participation")) : ""}</button>`;
}
function allowPriority(r) {
  return (
    !!r &&
    r.present !== false &&
    r.auto?.editable !== false &&
    (!readOnly && (!api || has("setServerAuto"))) &&
    !busy() &&
    !stale
  );
}
function priorityCell(r) {
  if (readOnly) return priorityOf(r) ?? "—";
  const saving =
    currentOperation()?.kind === "priority" &&
    currentOperation()?.rowId === r.id;
  const draft = priorityDrafts.get(r.id),
    value = (saving ? null : draft?.value) ?? priorityOf(r) ?? "";
  const hint = !allowPriority(r)
    ? (r.auto?.editReason ??
      (stale
        ? l("Сначала обновите список", "Refresh the list first")
        : l("Редактирование пока недоступно", "Editing currently unavailable")))
    : l(
        "Целое число от 0. Пустое поле — приоритет по умолчанию.",
        "Whole number from 0. Leave blank for the default priority.",
      );
  return `<div class="priority-cell" ${saving ? 'data-pending aria-busy="true"' : ""}><input type="number" inputmode="numeric" class="input inline-priority" min="0" max="${Number.MAX_SAFE_INTEGER}" step="1" value="${esc(value)}" placeholder="—" data-priority="${esc(r.id)}" data-focus-key="priority:${esc(r.id)}" aria-label="${esc(l("Приоритет: ", "Priority: ") + r.name)}" title="${esc(hint)}" ${!allowPriority(r) ? "disabled" : ""}><small class="field-error priority-error" role="status" ${draft?.error ? "" : "hidden"}>${esc(draft?.error ?? "")}</small></div>`;
}
function rowHtml(r) {
  const s = view(),
    sel = hostSelection(s),
    key = esc(r.id),
    active = !readOnly && r.id === s?.activeServerId,
    target = readOnly ? snapshotTarget(r, sel) : r.id === sel.targetServerId;
  const local = currentOperation()?.intent,
    remote = selectionInFlight(s),
    waiting =
      (local?.mode === "manual" && local.serverId === r.id) ||
      (remote?.mode === "manual" && remote.serverId === r.id);
  const eligible =
    canSelect(r, s) && hasManual() && !busy() && !stale && !remote;
  const hint = eligible
    ? l(
        "Двойное нажатие или Enter — выбрать сервер",
        "Double-click or Enter to select server",
      )
    : (r.selectReason ??
      l("Ручной выбор недоступен", "Manual selection unavailable"));
  const serverAttrs = readOnly
    ? 'class="id-cell"'
    : `class="server-select" role="button" aria-disabled="${!eligible}" tabindex="0" data-server-trigger="${key}" data-focus-key="server:${key}" title="${esc(hint)}" aria-label="${esc(r.name + " · " + hint)}"`;
  return `<tr data-row-id="${key}" ${active ? 'class="is-current-server"' : ""} ${waiting ? 'aria-busy="true"' : ""}>
 <td><span ${serverAttrs}>${flag(r.countryCode)}<strong>${clipped(r.name)}</strong>${waiting ? spinner(l("Ожидает применения", "Pending application")) : ""}</span><div class="tool-row-caption">${clipped(sourceNames(r).join(" · "))}</div><div class="server-row-badges">${active ? `<span class="badge green">${l("Текущий", "Current")}</span>` : ""}${(target || (active && sel.targetServerId === undefined)) && modeLabel(sel.mode) ? `<span class="badge neutral">${modeLabel(sel.mode)}</span>` : ""}</div></td>
 <td class="table-number mono">${pingCell(r)}</td><td class="server-auto-cell">${autoCell(r, key)}</td><td class="table-number ${r.auto?.enabled === false ? "priority-muted" : ""}">${priorityCell(r)}</td></tr>`;
}
export const availabilityColumn = {
  key: "latency",
  label: () => readOnly ? l("Доступность", "Availability") : t("latency"),
  sort: readOnly ? checkTitle : latencyOf,
  type: readOnly ? "text" : "number",
  numeric: !readOnly,
};
const serverTable = createTable({
  id: "autoServerTable",
  label: () => l("VPN-серверы", "VPN servers"),
  columns: [
    { key: "server", label: () => t("server"), sort: (r) => r.name },
    availabilityColumn,
    {
      key: "auto",
      label: () => readOnly ? l("Авто по снимку", "Auto in snapshot") : l("Авто", "Auto"),
      sort: readOnly ? autoLabel : (r) =>
        typeof r.auto?.enabled === "boolean" ? Number(r.auto.enabled) : null,
      type: readOnly ? "text" : "number",
    },
    {
      key: "priority",
      label: () => l("Приоритет", "Priority"),
      sort: priorityOf,
      type: "number",
      numeric: true,
    },
  ],
  renderRow: rowHtml,
  search: (r) => [
    r.name,
    r.id,
    r.country,
    r.countryCode,
    ...sourceNames(r),
    checkTitle(r),
  ],
  filters: [
    {
      key: "availability",
      label: () => readOnly ? l("Доступность: все", "Availability: all") : l("Все состояния", "All statuses"),
      options: () =>
        Object.entries(checks)
          .filter(([k]) => !readOnly || !["checking", "stale"].includes(k))
          .map(([k, [ru, en]]) => [
            k,
            k === "unknown"
              ? readOnly ? l("Доступность неизвестна", "Availability unknown") : l("Нет данных", "No data")
              : l(ru, en),
          ]),
      test: (r, k) => rowCheckState(r) === k,
    },
    ...(readOnly ? [{
      key: "auto",
      label: () => l("VPN-auto по снимку: все", "VPN-auto in snapshot: all"),
      options: () => ["candidate", "excluded", "off", "unknown"].map((status) => [
        status,
        status === "unknown" ? l("VPN-auto: неизвестно", "VPN-auto: unknown") : autoStatusLabel(status),
      ]),
      test: (r, status) => autoStatus(r) === status,
    }] : []),
  ],
  onRender: ({ total, count }) => {
    $("serverCount").textContent =
      (api && !snapshot
        ? "—"
        : `${count}${count === total ? "" : ` / ${total}`} ${l("в списке", "listed")}`) +
      (!readOnly && view()?.vpnAuto?.status ? ` · ${view().vpnAuto.status}` : "");
  },
});
function selectionNote(s) {
  const sel = hostSelection(s),
    target = s?.items.find((r) => r.id === sel.targetServerId),
    mode = targetMode(sel.mode);
  if (!s) return "";
  if (readOnly)
    return snapshotTarget(target, sel)
      ? l("Цель по снимку: ", "Target in snapshot: ") + target.name +
        l(". Подключение не подтверждено.", ". Connection unconfirmed.")
      : l("Цель не подтверждена.", "Target unconfirmed.");
  if (mode === null)
    return l(
      "Источник выбора не подтверждён backend.",
      "The backend has not confirmed the selection source.",
    );
  if (mode === "auto" && sel.targetServerId === null)
    return l(
      "VPN-auto пока не определил подходящий сервер.",
      "VPN-auto has not selected an eligible server yet.",
    );
  if (sel.targetServerId && (!target || target.present === false))
    return l(
      "Подтверждённой цели больше нет в инвентаре.",
      "The confirmed target is missing from the inventory.",
    );
  if (target && s.routing?.mode === "DIRECT")
    return (
      l("VPN-цель: ", "VPN target: ") +
      target.name +
      " · " +
      l("трафик остаётся DIRECT.", "traffic remains DIRECT.")
    );
  if (target && sel.targetServerId !== s.activeServerId)
    return (
      l("Назначенная цель: ", "Assigned target: ") +
      target.name +
      " · " +
      l(
        "фактическое подключение не подтверждено.",
        "actual connection is not confirmed.",
      )
    );
  return "";
}
function serverFeedback() {
  if (!readOnly || !loadError) return feedback;
  if (readDenied("servers")) return l("Сведения о серверах недоступны.", "Server data unavailable.");
  return l("Не удалось обновить серверы.", "Could not refresh servers.") +
    (stale ? " · " + t("inventoryStale") : "");
}
export function renderServerInventory() {
  const inventory = view(),
    s = readOnly && stale ? null : inventory,
    sel = hostSelection(s),
    mode = targetMode(sel.mode),
    auto = $("serverAutoReturn"),
    reminder = autoReason(s),
    remote = selectionInFlight(s),
    op = running ?? job?.operation;
  const autoWaiting = op?.intent?.mode === "auto" || remote?.mode === "auto";
  $("admin-autolist").toggleAttribute(
    "data-ping-paused",
    !!pingJob && !pingRunning,
  );
  $("admin-autolist").toggleAttribute("data-config-paused", !!job && !running);
  renderGlobal(s);
  $("demoAutoParams").hidden = !!api;
  if (readOnly) {
    const link = $("serverAdminLink");
    link.hidden = !s;
    link.textContent = l("Открыть VPN-auto в основном интерфейсе ↗", "Open VPN-auto in the main UI ↗");
  }
  const scope = s?.vpnAuto?.scope;
  $("serverScope").textContent =
    (scope?.kind === "subscription"
      ? l("Источник: ", "Source: ") + (scope.name ?? "—")
      : scope?.kind === "all"
        ? l("Все источники", "All sources")
        : l("Охват неизвестен", "Scope unknown")) +
    (!api ? ` · ${l("Демо", "Demo")}` : "");
  auto.classList.toggle("is-auto-active", mode === "auto" && !readOnly);
  setBusy(auto, !!autoWaiting);
  if (readOnly && !mode) auto.removeAttribute("aria-pressed");
  else auto.setAttribute("aria-pressed", mode === "auto");
  const autoDisabled =
    readOnly || !!reminder || mode === "auto" || busy() || stale || !s || !!remote;
  auto.setAttribute("aria-disabled", autoDisabled);
  auto.disabled = autoDisabled;
  auto.title =
    reminder ??
    (readOnly
      ? l("Выбор сервера доступен только для чтения", "Server selection is read-only")
      : mode === "auto"
        ? l("Выбором управляет VPN-auto", "VPN-auto controls selection")
        : l("Вернуть управление VPN-auto", "Return control to VPN-auto"));
  $("serverAutoText").textContent =
    mode === "auto"
      ? readOnly ? l("Задан автовыбор", "Auto configured") : l("Авто активно", "Auto active")
      : l("VPN-auto", "VPN-auto");
  $("serverFeedback").textContent = [
    !api
      ? ""
      : !has("getServerInventory")
        ? l(
            "API списка серверов не подключён.",
            "The server inventory API is not connected.",
          )
        : reading
          ? readOnly && stale
            ? l("Чтение серверов… Данные устарели.", "Loading servers… Stale data.")
            : l("Чтение серверов…", "Loading servers…")
          : serverFeedback(),
    remote && !op
      ? l(
          "Backend применяет выбор. Обновите список, чтобы проверить результат.",
          "The backend is applying selection. Refresh to check the result.",
        )
      : null,
    selectionNote(s),
    reminder,
  ]
    .filter(Boolean)
    .join(" · ");
  $("serverResumeRow").hidden =
    (!job || !!running) && (!pingJob || !!pingRunning);
  $("serverResume").hidden = !job || !!running;
  $("serverPingResume").hidden = !pingJob || !!pingRunning;
  $("serverPingResume").disabled = !has("getServerOperation");
  $("serverResume").disabled = !has("getServerOperation");
  const refresh = $("autolistRefresh"),
    ping = $("autolistPing");
  refresh.disabled = reading || (!!api && !has("getServerInventory"));
  refresh.title =
    api && !has("getServerInventory")
      ? l(
          "API списка серверов не подключён",
          "Server inventory API not connected",
        )
      : l("Обновить список серверов", "Refresh server list");
  setBusy(refresh, reading);
  const pingActive = pingOperation();
  ping.disabled =
    !!pingOperation() ||
    stale ||
    !s?.items.some((r) => r.present !== false) ||
    !api ||
    readOnly ||
    !has("checkServers");
  const stats = pingActive?.progress;
  ping.title =
    !api || !has("checkServers")
      ? l(
          "Измерение доступно только через API FWRouter.",
          "Measurement requires the FWRouter API.",
        )
      : stats
        ? `${l("Проверено", "Checked")}: ${stats.completed}/${stats.total}`
        : l("Проверить задержку", "Check latency");
  setBusy(ping, !!pingRunning);
  const progressLabel = stats
    ? `${l("Проверено", "Checked")} ${stats.completed}/${stats.total}`
    : ping.title;
  ping.setAttribute("aria-label", progressLabel);
  const presentation = pingActive ? "refresh" : "gauge";
  if (ping.dataset.icon !== presentation) {
    ping.dataset.icon = presentation;
    ping.innerHTML =
      icon(presentation) + '<span class="ping-button-text">Ping</span>';
  }

  if (readOnly) {
    clearTimeout(expiryTimer);
    if (s && !stale)
      expiryTimer = redrawOnExpiry(s.items.map((row) => row.check), renderServerInventory);
  }
  serverTable.update({
    rows: inventory?.items ?? [],
    phase: reading
      ? "loading"
      : loadError
        ? "error"
        : api && !has("getServerInventory")
          ? "unavailable"
          : s
            ? "ready"
            : "loading",
    stale,
    className: "server-matrix live-server-table",
  });
}
function read() {
  const task = readQueue.then(readSnapshot);
  readQueue = task.catch(() => {});
  return task;
}
async function readSnapshot() {
  const result = requireComplete(await api.getServerInventory());
  if (
    !Array.isArray(result?.items) ||
    result.items.some((r) => !id(r?.id) || !id(r.name)) ||
    new Set(result.items.map((r) => r.id)).size !== result.items.length
  )
    throw invalid();
  if (
    Number.isSafeInteger(result.revision) &&
    revision !== null &&
    result.revision < revision
  )
    throw new Error(
      l("Получен более старый снимок.", "An older snapshot was received."),
    );
  if (Number.isSafeInteger(result.revision)) revision = result.revision;
  snapshot = result;
  recordRead("servers", null, loadServerInventory);
  stale = false;
  loadError = false;
  for (const key of priorityDrafts.keys())
    if (!result.items.some((r) => r.id === key)) priorityDrafts.delete(key);
}
export async function loadServerInventory() {
  if (!has("getServerInventory")) return;

  if (reading) return;
  reading = true;
  feedback = "";
  renderServerInventory();
  try {
    await read();
    return true;
  } catch (e) {
    loadError = true;
    if (recordRead("servers", e, loadServerInventory)) {
      snapshot = null;
      revision = null;
      stale = false;
      if (e?.status === 401 || e?.status === 403) serverTable.clearSearch();
      return false;
    }
    stale = !!snapshot;
    if (!readOnly) feedback =
      l("Не удалось обновить серверы: ", "Could not refresh servers: ") +
      safeError(e) +
      (stale
        ? " · " + l("Показаны устаревшие данные.", "Showing stale data.")
        : "");
    return false;
  } finally {
    reading = false;
    renderServerInventory();
  }
}
export function loadInitialServers() {
  if (!snapshot && !busy() && !readDenied("servers")) loadServerInventory();
}
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
function resultState(result) {
  if (result?.ok === false) return "failed";
  const status = result?.state;
  if (status == null) return "legacy";
  if (!["queued", "running", "succeeded", "failed"].includes(status))
    throw invalid();
  return status;
}
function confirms(s, intent) {
  if (!intent) return true;
  const sel = hostSelection(s);
  return (
    !sel.pending &&
    sel.mode === intent.mode &&
    (intent.mode !== "manual" || sel.targetServerId === intent.serverId)
  );
}
async function reconcile(operation, result, transportError = "") {
  const failed = resultState(result) === "failed";
  const reason =
    text(result?.publicMessage) ??
    text(result?.error) ??
    l("Операция отклонена", "Operation rejected");
  const ping = operation.method === "checkServers";
  let confirmed = false;
  try {
    await read();
    if (failed) {
      notify(reason, { kind: "error" });
      return;
    }
    const route =
      operation.method === "setRoutingSettings" ? operation.args[0] : null;
    const auto =
      operation.method === "setServerAuto" ? operation.args[1] : null;
    const row = snapshot.items.find((r) => r.id === operation.rowId);
    if (operation.intent) {
      const legacy =
        operation.method === "activateServer" &&
        !snapshot.selection &&
        !transportError &&
        snapshot.activeServerId === operation.intent.serverId;
      confirmed = legacy || confirms(snapshot, operation.intent);
    } else if (route)
      confirmed = Object.entries(route).every(
        ([k, v]) => snapshot.routing?.[k] === v,
      );
    else if (auto)
      confirmed =
        !!row &&
        Object.entries(auto).every(([k, v]) => (row.auto?.[k] ?? null) === v);
    else if (ping)
      confirmed =
        result?.state === "succeeded" ||
        (!transportError &&
          operation.pingIds.size > 0 &&
          [...operation.pingIds].every((id) => {
            const check = snapshot.items.find((r) => r.id === id)?.check;
            return (
              check &&
              Number.isFinite(Date.parse(check.checkedAt)) &&
              check.checkedAt !== operation.before.get(id)
            );
          }));
  } catch (e) {
    loadError = true;
    stale = !!snapshot;
    reportRead("servers", e, loadServerInventory);
    feedback =
      l(
        "Не удалось обновить состояние серверов",
        "Could not refresh server state",
      ) + (stale ? l(" · устаревшие данные", " · stale data") : "");
  }
  if (failed) {
    notify(reason, { kind: "error" });
    return;
  }
  if (confirmed) {
    notify(
      ping
        ? l("Результаты Ping получены", "Ping results received")
        : operation.kind === "priority"
          ? l("Приоритет сохранён", "Priority saved")
          : l("Изменение подтверждено", "Change confirmed"),
    );
  } else
    notify(
      ping
        ? l("Результат Ping не подтверждён", "Ping result not confirmed")
        : l("Изменение не подтверждено", "Change not confirmed"),
      { kind: "notice" },
    );
}
async function pollJob(ping = false) {
  const active = ping ? pingJob : job;
  if (!active) return;
  if (!has("getServerOperation")) {
    notify(
      l("API статуса операции недоступен", "Operation status API unavailable"),
      { kind: "notice" },
    );
    return;
  }
  try {
    for (let i = 0; i < 40; i++) {
      const result = await api.getServerOperation(active.id),
        status = resultState(result);
      updatePingProgress(active.operation, result);
      if (status === "legacy") throw invalid();
      if (status === "succeeded" || status === "failed") {
        if (ping) pingJob = null;
        else job = null;
        await reconcile(active.operation, result);
        return;
      }
      await delay(750);
    }
  } catch {
    /* Keep the ID for a status-only retry. */
  }
  notify(
    l(
      "Результат не подтверждён. Проверьте ту же операцию",
      "Result not confirmed. Check the same operation",
    ),
    { kind: "notice" },
  );
}
async function mutate(method, args, { intent, kind, rowId } = {}) {
  const ping = method === "checkServers";
  if ((ping ? !!pingOperation() : busy()) || !snapshot || !has(method) || stale)
    return;
  const operation = { method, intent, kind, rowId, args };
  if (ping) {
    operation.pingIds = new Set(
      args[0] ??
        snapshot.items.filter((r) => r.present !== false).map((r) => r.id),
    );
    operation.before = new Map(
      snapshot.items.map((r) => [r.id, r.check?.checkedAt]),
    );
    operation.checks = new Map();
    pingRunning = operation;
  } else running = operation;
  feedback = "";
  renderServerInventory();
  try {
    const result = await api[method](...args),
      status = resultState(result);
    updatePingProgress(operation, result);
    if (status === "queued" || status === "running") {
      if (!id(result.id)) throw invalid();
      const active = { id: result.id, operation };
      if (ping) pingJob = active;
      else job = active;
      await pollJob(ping);
    } else await reconcile(operation, result);
  } catch (e) {
    await reconcile(operation, null, safeError(e));
  } finally {
    if (ping) pingRunning = null;
    else running = null;
    renderServerInventory();
  }
}
async function resume(ping = false) {
  const active = ping ? pingJob : job;
  if (!active || (ping ? pingRunning : running) || !has("getServerOperation"))
    return;
  if (ping) pingRunning = active.operation;
  else running = active.operation;
  renderServerInventory();
  try {
    await pollJob(ping);
  } finally {
    if (ping) pingRunning = null;
    else running = null;
    renderServerInventory();
  }
}
function demoSelect(intent) {
  state.serverSelectionMode = intent.mode;
  if (intent.mode === "manual") {
    state.demoServerId = intent.serverId;
    state.server = servers.findIndex((r) => r[0] === intent.serverId);
  } else {
    delete state.demoServerId;
    state.server = 0;
  }
  save();
  renderServerInventory();
  touch("serverSet", "server");
  announce("serverSet");
}
function requestSelection(intent) {
  if (readOnly || busy() || stale) return;
  if (!api) {
    demoSelect(intent);
    return;
  }
  if (has("setServerSelection"))
    mutate("setServerSelection", [intent], { intent });
  else if (intent.mode === "manual" && has("activateServer"))
    mutate("activateServer", [intent.serverId], { intent });
  else if (intent.mode === "auto" && has("returnServerToAuto"))
    mutate("returnServerToAuto", [], { intent });
}
export function setupServerInventory() {
  $("serverAutoReturn").disabled = false;
  $("serverAutoReturn").onclick = () => {
    if ($("serverAutoReturn").getAttribute("aria-disabled") !== "true")
      requestSelection({ mode: "auto" });
  };
  $("serverResume").onclick = () => resume();
  $("serverPingResume").onclick = () => resume(true);
  $("autolistRefresh").onclick = async () => {
    if (api) {
      const ok = await loadServerInventory();
      if (ok !== undefined)
        notify(
          ok
            ? l("Список серверов обновлён", "Server list refreshed")
            : serverFeedback(),
          { kind: ok ? "success" : "error" },
        );
    } else {
      renderServerInventory();
      announce("refreshed");
    }
  };
  $("autoServerTable").addEventListener("click", (e) => {
    if (readOnly) return;
    const switchEl = e.target.closest("[data-server-switch]");
    if (switchEl) {
      const row = view()?.items.find(
        (r) => r.id === switchEl.dataset.serverSwitch,
      );
      if (switchEl.disabled || busy() || stale || !row || !allowedAuto(row))
        return;
      const patch = { enabled: !row.auto.enabled };
      if (api)
        mutate("setServerAuto", [row.id, patch], {
          kind: "participation",
          rowId: row.id,
        });
      else {
        state.demoServerPrefs[row.id] = {
          enabled: patch.enabled,
          priority: row.auto.priority ?? null,
        };
        save();
        renderServerInventory();
        announce("saved");
      }
      return;
    }
  });
  const table = $("autoServerTable");
  function selectRow(key) {
    const s = view(),
      row = s?.items.find((r) => r.id === key);
    if (row && hasManual() && !selectionInFlight(s) && canSelect(row, s))
      requestSelection({ mode: "manual", serverId: key });
  }
  function changePriority(field, { blur = false } = {}) {
    const key = field.dataset.priority,
      row = view()?.items.find((r) => r.id === key);
    if (!allowPriority(row)) return;
    const n = field.value === "" ? null : Number(field.value);
    const error =
      priorityDrafts.get(key)?.badInput ||
      field.validity.badInput ||
      !field.validity.valid ||
      (n !== null && (!Number.isSafeInteger(n) || n < 0));
    const hint = field.parentElement?.querySelector(".priority-error");
    if (error) {
      const message = l(
        "Введите целое число от 0.",
        "Enter a whole number from 0.",
      );
      if (blur) field.value = priorityOf(row) ?? "";
      priorityDrafts.set(key, { value: field.value, error: message });
      if (hint) {
        hint.textContent = message;
        hint.hidden = false;
      }
      field.setAttribute("aria-invalid", "true");
      return;
    }
    priorityDrafts.delete(key);
    if (hint) hint.hidden = true;
    field.removeAttribute("aria-invalid");
    if (n === priorityOf(row)) {
      field.value = n ?? "";
      return;
    }
    if (api)
      mutate("setServerAuto", [key, { priority: n }], {
        kind: "priority",
        rowId: key,
      });
    else {
      state.demoServerPrefs[key] = {
        enabled: row.auto?.enabled ?? true,
        priority: n,
      };
      save();
      renderServerInventory();
      notify(l("Приоритет сохранён", "Priority saved"));
    }
  }
  table.addEventListener("dblclick", (e) => {
    if (
      e.target.closest("button,input,select,.priority-cell,.server-auto-cell")
    )
      return;
    const row = e.target.closest("tbody tr[data-row-id]");
    if (row) selectRow(row.dataset.rowId);
  });
  table.addEventListener("input", (e) => {
    if (readOnly) return;
    if (!e.target.matches("[data-priority]")) return;
    const field = e.target;
    priorityDrafts.set(field.dataset.priority, {
      value: field.value,
      badInput: field.validity.badInput,
    });
    field.removeAttribute("aria-invalid");
    field.parentElement.querySelector(".priority-error").hidden = true;
  });
  table.addEventListener("keydown", (e) => {
    if (readOnly) return;
    const f = e.target;
    if (f.matches("[data-priority]")) {
      if (e.key === "Enter") {
        e.preventDefault();
        changePriority(f);
      }
      if (e.key === "Escape") {
        e.preventDefault();
        const row = view()?.items.find((r) => r.id === f.dataset.priority);
        f.value = priorityOf(row) ?? "";
        priorityDrafts.delete(f.dataset.priority);
        f.removeAttribute("aria-invalid");
        f.parentElement.querySelector(".priority-error").hidden = true;
      }
      return;
    }
    if (
      (e.key === "Enter" || e.key === " ") &&
      f.matches("[data-server-trigger]")
    ) {
      e.preventDefault();
      selectRow(f.dataset.serverTrigger);
    }
  });
  table.addEventListener("focusout", (e) => {
    if (readOnly) return;
    const field = e.target;
    if (field.matches("[data-priority]") && field.isConnected) {
      // Let client navigation or a sort click run before re-rendering the table.
      setTimeout(() => {
        const next = [...table.querySelectorAll("[data-priority]")].find(
          (x) => x.dataset.priority === field.dataset.priority,
        );
        if (next && next !== document.activeElement)
          changePriority(next, { blur: true });
        else if (!next && field !== document.activeElement)
          changePriority(field, { blur: true });
      }, 0);
    }
  });
  $("autolistPing").onclick = () => {
    if (!readOnly && api) mutate("checkServers", [null]);
  };
  $("adminModeSeg").onclick = (e) => {
    const mode = routeMode(e.target.closest("[data-mode]")?.dataset.mode);
    if (readOnly || !mode || mode === view()?.routing?.mode) return;
    if (api) mutate("setRoutingSettings", [{ mode }]);
    else {
      state.mode = mode;
      save();
      renderServerInventory();
      touch("modeSet", "routing");
      announce("modeSet");
    }
  };
  $("selectiveDefault").onchange = (e) => {
    const fallback = e.target.value;
    if (readOnly) return;
    if (!["DIRECT", "VPN"].includes(fallback)) return;
    if (api) mutate("setRoutingSettings", [{ fallback }]);
    else {
      state.fallback = fallback;
      save();
      touch("modeSet", "routing");
      announce("saved");
    }
  };
  if (!api && !readOnly) {
    const fields = [...$("autoForm").querySelectorAll("input")];
    fields.forEach((el) => {
      if (el.id in state.auto) el.value = state.auto[el.id];
    });
    const tracker = watchForm($("autoForm"));
    tracker.update();
    $("autoForm").onsubmit = (e) => {
      e.preventDefault();
      if (!tracker.dirty()) return;
      state.auto = Object.fromEntries(fields.map((f) => [f.id, f.value]));
      save();
      tracker.commit();
      announce("saved");
    };
  }
}
