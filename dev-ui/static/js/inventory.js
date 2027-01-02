import {
  setupClientDetails,
  openClientDetails,
  openedClientId,
  syncClientRow,
  clearClientDetails,
  clientGroupLabel,
} from "./settings/client-details.js";
import {
  watchForm,
  showPending,
  showFieldError,
  discardIfDirty,
} from "./core/interaction.js";
import { notify, raiseToasts } from "./core/activity.js";
import {
  loadModules,
  clearModuleSelection,
  moduleInventoryState,
  moduleInventoryStatus,
  selectModuleFromInventory,
  selectedInventoryModuleId,
} from "./settings/modules.js";
import { createTable, clipped } from "./core/table.js";
import { $, icon, esc } from "./core/dom.js";
import { t, tr as l } from "./core/i18n.js";
import { state, save } from "./core/state.js";
import {
  api,
  has,
  isObj,
  invalid,
  requireComplete,
  readOnly,
  readDenied,
  recordRead,
} from "./core/backend.js";
import { na, formatBytes } from "./core/format.js";
import { cats, clients, demoWeeklyTraffic } from "./demo/data.js";

const demo = clients.map(
  ([name, address, category, route, symbol, inactive]) => ({
    id: name,
    name,
    address,
    category,
    symbol,
    active: !inactive,
    ingress: null,
    egress: ["VPN", "DIRECT"].includes(route) ? route : null,
    editable: name !== "FWRouter",
    weeklyTraffic: demoWeeklyTraffic[name],
  }),
);
const deviceReadbacks = new Map();
let editor,
  readback = null;
let rows = null,
  busy = false,
  feedback = "",
  editing = null,
  editBusy = false,
  editTrigger,
  revision = null,
  readTask = null;
const categoryChoices = { admin: "lan", settings: "all" };
const direction = (v) => (v === "VPN" || v === "DIRECT" ? v : null);
const menu = ["lan", "network", "external", "services", "host", "connections"];
const modulesKey = "modules";
const inventoryMenu = [...menu, modulesKey];
const knownCategory = (k) =>
  k === "module" ? modulesKey : inventoryMenu.includes(k) ? k : "other";
function data() {
  return api
    ? (rows ?? [])
    : demo.map((row) => {
        const saved = state.devices[row.id];
        return {
          ...row,
          name: saved?.name ?? row.name,
          ingress: direction(saved?.ingress),
          egress: saved
            ? direction(saved.egress)
            : (direction(state.routes[row.id]) ?? row.egress),
        };
      });
}
const trafficValue = (bytes) => {
  const value = formatBytes(bytes);
  return value === "—"
    ? `<span class="dim" title="${na()}">—</span>`
    : `<span class="weekly-traffic">${value}</span>`;
};
// Keep the reason, not the translated text captured by the rejected request.
function inventoryFailure() {
  if (feedback === "denied") return t("inventoryDenied");
  const reason = feedback === "partial"
    ? t("inventoryPartial")
    : feedback === "older"
      ? t("inventoryOlder")
      : feedback === "invalid"
        ? t("inventoryInvalid")
        : t("inventoryFailed");
  return reason + (loaded ? " · " + t("inventoryStale") : "");
}
const currentText = () =>
  !api
    ? l(
        "Демо · все устройства, включая неактивные",
        "Demo · all devices, including inactive ones",
      )
    : !has("getInventory")
      ? t("inventoryDisconnected")
      : busy
        ? t("inventoryLoading") +
          (readOnly && loaded && feedback
            ? " · " + t("inventoryStale")
            : "")
        : feedback ? inventoryFailure() : !loaded ? na() : "";
function deviceEditable(row) {
  return (
    !readOnly && row.editable !== false && (!api || (row.id && has("updateInventoryDevice")))
  );
}
function canEdit(row) {
  return (
    deviceEditable(row) &&
    (!api || (!busy && !feedback) || deviceReadbacks.has(row.id))
  );
}
let loaded = false;
const byteCount = (v) =>
  typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : null;
const address = (r) => (r.address === "—" ? null : r.address);
// Keep identities for a failed read, not activity or a link to cached module details.
const cachedRow = (row) => ({
  ...row, active: null, status: "unknown", moduleStatus: "unknown", managedModule: false,
});
export function combinedInventory(base, supplement) {
  // Inventory owns identity and category. A module response alone cannot
  // distinguish a module from an external connection.
  const joined = new Map(supplement.map((m) => [m.id, m]));
  const seen = new Set();
  const result = base.flatMap((row) => {
    if (row.category !== modulesKey && !(readOnly && row.category === "connections"))
      return [row];
    const moduleId = readOnly ? row.id : (row.moduleId ?? row.id);
    if (moduleId && seen.has(moduleId)) return [];
    const module = joined.get(moduleId);
    if (moduleId) seen.add(moduleId);
    if (readOnly && !module) return [cachedRow(row)];
    return [
      {
        ...row,
        moduleId,
        editable: false,
        ...(module
          ? {
              name: readOnly ? row.name : module.name,
              moduleType: module.typeName,
              moduleStatus: module.status,
              ...(readOnly ? { active: module.active } : {}),
              managedModule: true,
            }
          : {
              moduleType: row.typeName,
              moduleStatus: row.moduleStatus ?? row.status,
            }),
      },
    ];
  });
  if (readOnly) return result;
  for (const m of supplement)
    if (!seen.has(m.id))
      result.push({
        id: m.id,
        moduleId: m.id,
        category: modulesKey,
        symbol: "box",
        name: m.name,
        address: "—",
        moduleType: m.typeName,
        moduleStatus: m.status,
        editable: false,
        managedModule: true,
      });
  return result;
}
const isModule = (r) => r.category === modulesKey;
const hasClientCard = (r) => !isModule(r) && r.category !== "connections";
const hasModuleStatus = (r) => isModule(r) || (readOnly && r.category === "connections");
const rowModuleStatus = (r) =>
  moduleInventoryStatus({ status: r.moduleStatus });
const identityPrefix = (r) => (isModule(r) ? "module:" : "");
const statusText = (r) =>
  hasModuleStatus(r) ? rowModuleStatus(r).label : t(statusKey(r));
const statusKey = (r) =>
  r.active === true
    ? "deviceActive"
    : r.active === false
      ? "inactive"
      : "deviceUnknown";
const snapshotEgress = (r) =>
  busy || feedback || !hasClientCard(r) ? null : r.egress;
const snapshotEgressLabel = () => l("Политика выхода", "Egress policy");
const deviceColumns = (settings) => [
  { key: "device", label: () => t("device"), sort: (r) => r.name },
  { key: "address", label: () => t("address"), sort: address },
  ...(readOnly ? [] : [
    {
      key: "ingress",
      label: () => t("ingress"),
      sort: (r) => byteCount(r.weeklyTraffic?.ingressBytes),
      type: "number",
      numeric: true,
    },
    {
      key: "egress",
      label: () => t("egress"),
      sort: (r) => byteCount(r.weeklyTraffic?.egressBytes),
      type: "number",
      numeric: true,
    },
  ]),
  ...(readOnly && settings
    ? [{ key: "snapshot-egress", label: snapshotEgressLabel, sort: snapshotEgress }]
    : []),
  ...(settings || readOnly
    ? [
        {
          key: "status",
          label: () => t("status"),
          sort: (r) =>
            hasModuleStatus(r)
              ? !r.moduleStatus || r.moduleStatus === "unknown"
                ? null
                : statusText(r)
              : r.active == null
                ? null
                : statusText(r),
        },
        ...(settings ? [{
          key: "edit",
          label: () => readOnly ? l("Сведения", "Details") : t("editing"),
        }] : []),
      ]
    : []),
];
const clientKeys = new WeakMap();
let nextClientKey = 0;
function clientKey(row) {
  if (typeof row.id === "string") return `id:${row.id}`;
  if (!clientKeys.has(row)) clientKeys.set(row, `anon:${++nextClientKey}`);
  return clientKeys.get(row);
}
function deviceRow(row, settings) {
  const key = typeof row.id === "string" ? esc(row.id) : null,
    status = statusKey(row),
    changing = editBusy && editing?.id === row.id && !isModule(row);
  const selected =
    hasModuleStatus(row) &&
    row.managedModule &&
    selectedInventoryModuleId() === row.moduleId;
  const edit = row.managedModule
    ? `<button type="button" class="btn icon-btn" data-inventory-module="${esc(row.moduleId)}" data-focus-key="module:${esc(row.moduleId)}" aria-pressed="${selected}" title="${esc(readOnly ? l("Сведения", "Details") : l("Управление модулем", "Manage module"))}" aria-label="${esc(l("Открыть: ", "Open: ") + row.name)}">${icon("sliders")}</button>`
    : deviceEditable(row)
      ? `<button type="button" class="btn icon-btn" data-edit-device="${key}" data-focus-key="edit:${key}" title="${esc(feedback && !deviceReadbacks.has(row.id) ? l("Сначала обновите инвентарь", "Refresh inventory first") : t("editDevice"))}" aria-label="${esc(t("editDevice") + ": " + row.name)}" ${changing || !canEdit(row) ? "disabled" : ""}>${icon(changing ? "refresh" : "sliders")}</button>`
      : "—";
  const client =
    (settings || readOnly) && hasClientCard(row)
      ? clientKey(row)
      : null;
  const deviceName = `${clipped(row.name)}${row.moduleType ? `<small class="inventory-module-type">${clipped(row.moduleType)}</small>` : ""}`;
  const name = client
    ? `<button type="button" class="client-row-name" data-client-open="${esc(client)}" data-focus-key="client:${esc(client)}" aria-label="${esc(l("Карточка клиента: ", "Client details: ") + row.name)}">${deviceName}</button>`
    : `<strong>${deviceName}</strong>`;
  const traffic = readOnly ? "" :
    `<td class="table-number">${trafficValue(row.weeklyTraffic?.ingressBytes)}</td><td class="table-number">${trafficValue(row.weeklyTraffic?.egressBytes)}</td>`;
  const badge = hasModuleStatus(row)
    ? rowModuleStatus(row).html
    : `<span class="badge ${status === "deviceActive" ? "green" : "neutral"}">${t(status)}</span>`;
  const egress = readOnly && settings ? `<td>${snapshotEgress(row) ?? "—"}</td>` : "";
  return `<tr ${key === null ? "" : `data-row-id="${identityPrefix(row)}${key}"`} ${selected ? 'class="selected"' : ""} ${client ? `data-client-row="${esc(client)}"` : ""} ${changing ? 'aria-busy="true"' : ""}><td><div class="id-cell"><span class="device-symbol">${icon(row.symbol)}</span>${name}</div></td><td class="mono address">${clipped(address(row))}</td>${traffic}${egress}${settings || readOnly ? `<td>${badge}</td>` : ""}${settings ? `<td>${edit}</td>` : ""}</tr>`;
}
const filters = [
  {
    key: "status",
    label: () => l("Все состояния", "All statuses"),
    options: () => [
      ["deviceActive", t("deviceActive")],
      ["inactive", t("inactive")],
      ["deviceUnknown", t("deviceUnknown")],
      ...[
        "active",
        "disabled",
        "unavailable",
        "partial",
        "unconfigured",
        "unknown",
      ].map((status) => [
        "module:" + status,
        l("Модуль: ", "Module: ") + moduleInventoryStatus({ status }).label,
      ]),
    ],
    test: (r, v) =>
      hasModuleStatus(r)
        ? v === "module:" + (r.moduleStatus ?? "unknown")
        : statusKey(r) === v,
  },
  ...(readOnly ? [{
    key: "snapshot-egress",
    label: snapshotEgressLabel,
    options: () => [["DIRECT", "DIRECT"], ["VPN", "VPN"]],
    test: (r, value) => snapshotEgress(r) === value,
  }] : []),
];
const countsKnown = () => !readDenied("inventory") && (!readOnly || (loaded && !busy && !feedback));
const deviceTables = Object.fromEntries(
  [false, true].map((settings) => [
    settings ? "settings" : "admin",
    createTable({
      id: settings ? "settingsClientsWrap" : "adminDevicesWrap",
      label: () => t(settings ? "inventory" : "devices"),
      columns: deviceColumns(settings),
      renderRow: (r) => deviceRow(r, settings),
      search: (r) => [
        r.name,
        r.address,
        r.id,
        statusText(r),
        r.category,
        r.moduleType,
      ],
      filters: settings ? filters : [],
      minRowsForControls: settings ? 0 : 12,
      onRender: settings
        ? undefined
        : ({ count }) =>
            ($("deviceCount").textContent = t("shown") + " " + (countsKnown() ? count : "—")),
    }),
  ]),
);
export function renderDevices(settings = false) {
  const modules = moduleInventoryState();
  const base = settings
    ? data()
    : data().filter((row) => !isModule(row) && row.active !== false);
  const rows = readOnly && (busy || feedback)
    ? base.map(cachedRow)
    : settings ? combinedInventory(base, modules.items) : base;
  const current = categoryChoices[settings ? "settings" : "admin"];
  const list = rows.filter(
    (row) => current === "all" || row.category === current,
  );
  const known = countsKnown();
  const tabs = $(settings ? "settingsClientTabs" : "deviceTabs");
  tabs.innerHTML = (settings ? ["all", ...inventoryMenu] : menu.slice(0, -1))
    .map(
      (k) =>
        `<button type="button" class="${k === current ? "is-active" : ""}" aria-pressed="${k === current}" data-cat="${k}">${icon(cats[k] ?? "box")}${k === modulesKey ? t("modules") : clientGroupLabel(k)}<span class="seg__count">${known ? rows.filter((r) => k === "all" || r.category === k).length : "—"}</span></button>`,
    )
    .join("");
  const table = $(settings ? "settingsClientsWrap" : "adminDevicesWrap");
  const withModules = settings && ["all", "connections", modulesKey].includes(current);
  if (settings) {
    $("settingsConnectionsAddHeader").hidden = readOnly || current !== "connections";
    $("moduleAdd").hidden = readOnly || current !== modulesKey;
    $("inventoryActions").hidden =
      readOnly || (current !== "connections" && current !== modulesKey);
    const selected = modules.selectedId && list.some((r) =>
      r.managedModule && r.moduleId === modules.selectedId);
    $("inventoryModulePanel").hidden = readOnly
      ? !selected
      : current !== modulesKey && !(current === "all" && modules.selectedId);
  }
  deviceTables[settings ? "settings" : "admin"].update({
    rows: list,
    phase:
      !readOnly && settings && current === modulesKey
        ? modules.loading
          ? "loading"
          : modules.failed
            ? "error"
            : !modules.available && !list.length
              ? "unavailable"
              : "ready"
        : busy
          ? "loading"
          : feedback
            ? "error"
            : api && !has("getInventory")
              ? "unavailable"
              : api && !loaded
                ? "loading"
                : "ready",
    stale: !!feedback && !!loaded,
    preservePage: readOnly && loaded && (busy || !!feedback),
  });
  if (settings)
    $("inventoryStatus").textContent =
      readOnly && withModules && modules.failed
        ? currentText() || t("modulesUnavailable")
        : !readOnly && current === modulesKey ? "" : currentText();
  else
    $("adminInventorySource").textContent = api
      ? currentText() || t("inventorySource")
      : t("inventoryDemo");
  if (!settings)
    $("adminInventorySource")
      .closest(".table-status")
      .classList.toggle("active", !api || (loaded && !busy && !feedback));
  for (const button of ["adminDevicesRefresh", "settingsClientsRefresh"]) {
    $(button).disabled =
      busy ||
      editBusy || (button === "settingsClientsRefresh" && modules.loading) ||
      (!!api &&
        !has("getInventory") &&
        !(button === "settingsClientsRefresh" && modules.available));
    $(button).title =
      api && !has("getInventory") && !modules.available
        ? t("inventoryDisconnected")
        : t("refresh");
    $(button).setAttribute("aria-label", $(button).title);
    showPending(
      $(button),
      busy || (button === "settingsClientsRefresh" && modules.loading),
    );
    $(button).classList.toggle(
      "table-busy-icon",
      busy || (button === "settingsClientsRefresh" && modules.loading),
    );
  }
  if (settings || readOnly)
    table.onclick = (e) => {
      const opener = e.target.closest("[data-client-open]");
      if (!settings && !opener) return;
      const moduleButton = e.target.closest("[data-inventory-module]");
      if (moduleButton) {
        selectModuleFromInventory(moduleButton.dataset.inventoryModule);
        return;
      }
      const b = e.target.closest("[data-edit-device]");
      if (b) {
        const row = list.find((r) => r.id === b.dataset.editDevice);
        if (row && canEdit(row) && !editBusy) openEditor(row, b);
        return;
      }
      if (!opener && e.target.closest("button,input,select,a,summary")) return;
      const tr = e.target.closest("[data-client-row]");
      if (!tr) return;
      const row = list.find(
        (r) => hasClientCard(r) && clientKey(r) === tr.dataset.clientRow,
      );
      if (row)
        openClientDetails(
          row,
          opener ?? tr.querySelector("[data-client-open]"),
          !!feedback && !!loaded,
          !settings,
          readOnly && busy,
        );
    };
}
function renderBoth(confirmedInventory = false) {
  renderDevices();
  renderDevices(true);
  const opened = openedClientId();
  if (opened !== undefined) {
    const row = opened === null ? undefined : data().find((r) =>
      r.id === opened && (!readOnly || hasClientCard(r)));
    syncClientRow(row, !!feedback && loaded, {
      confirmedAbsent: confirmedInventory && !!opened && !row,
      pending: readOnly && busy,
    });
  }
}
export async function loadCurrentClientRow(id) {
  if (!readOnly || readDenied("inventory") || readDenied("client/" + id)) return null;
  // loadInventory accepts only complete snapshots with unique IDs, never a cached fallback.
  if (!(await loadInventory())) return null;
  return rows.find((row) => row.id === id && hasClientCard(row));
}
export function loadInitialInventory() {
  if (!loaded && !feedback && !readDenied("inventory")) return loadInventory();
}
export function loadInventory(internal = false) {
  if (!has("getInventory") || (editBusy && !internal))
    return Promise.resolve(false);
  if (readTask) return readTask;
  busy = true;
  if (!readOnly) feedback = "";
  renderBoth();
  readTask = (async () => {
    let confirmedInventory = false, failure = "unavailable";
    try {
      const result = await api.getInventory({ includeInactive: true });
      failure = result?.complete === false ? "partial" : "invalid";
      requireComplete(result, readOnly);
      if (
        !Array.isArray(result?.items) ||
        result.items.some((r) => !isObj(r) || typeof r.name !== "string" ||
          (readOnly && (!r.name.trim() || (r.active != null && typeof r.active !== "boolean"))))
      )
        throw invalid();
      const ids = result.items
        .map((r) => r.id)
        .filter((id) => typeof id === "string" && id.trim());
      if (new Set(ids).size !== ids.length || (readOnly && ids.length !== result.items.length))
        throw invalid();
      if (readOnly && Object.hasOwn(result, "revision") &&
          (!Number.isSafeInteger(result.revision) || result.revision < 0)) throw invalid();
      if (Number.isSafeInteger(result.revision) && revision !== null && result.revision < revision) {
        failure = "older";
        throw invalid();
      }
      if (Number.isSafeInteger(result.revision)) revision = result.revision;
      rows = result.items.map((row) => ({
        ...row,
        id: typeof row.id === "string" && row.id.trim() ? row.id : null,
        category: knownCategory(row.category),
        symbol: cats[knownCategory(row.category)] ?? "box",
        address:
          typeof row.address === "string" && row.address.trim()
            ? row.address
            : "—",
        ingress: direction(row.ingress),
        egress: direction(
          readOnly || Object.hasOwn(row, "egress") ? row.egress : row.route,
        ),
      }));
      loaded = true;
      feedback = "";
      recordRead("inventory", null, loadInventory);
      confirmedInventory = readOnly;
      return true;
    } catch (e) {
      if (recordRead("inventory", e, loadInventory)) {
        rows = null;
        loaded = false;
        revision = null;
        feedback = "denied";
        if (e?.status === 401 || e?.status === 403) {
          deviceTables.admin.clearSearch();
          deviceTables.settings.clearSearch();
        }
        clearClientDetails();
        clearModuleSelection();
        return false;
      }
      feedback = failure;
      return false;
    } finally {
      busy = false;
      renderBoth(confirmedInventory);
    }
  })().finally(() => {
    readTask = null;
  });
  return readTask;
}
function openEditor(row, trigger) {
  editing = row;
  readback = deviceReadbacks.get(row.id) ?? null;
  showFieldError($("deviceEditorName"), "");
  editTrigger = trigger;
  $("deviceEditorName").value = readback?.name ?? row.name;
  $("deviceEditorIngress").value = (readback ?? row).ingress ?? "";
  $("deviceEditorEgress").value = (readback ?? row).egress ?? "";
  $("deviceEditorNote").textContent = !api
    ? l(
        "Изменения сохраняются только в демо.",
        "Changes are saved only in demo mode.",
      )
    : l(
        "Маршруты входа и выхода задаются независимо. «—» сбрасывает переопределение направления.",
        "Ingress and egress routes are set independently. “—” clears the override for that direction.",
      );
  editor.commit();
  lockEditor(false);
  $("deviceEditor").showModal();
  raiseToasts();
}
function lockEditor(value) {
  editBusy = value;
  showPending($("deviceEditor"), value);
  for (const id of [
    "deviceEditorName",
    "deviceEditorIngress",
    "deviceEditorEgress",
    "deviceEditorSave",
    "deviceEditorClose",
    "deviceEditorCancel",
  ])
    $(id).disabled =
      value ||
      (!!readback &&
        ![
          "deviceEditorSave",
          "deviceEditorCancel",
          "deviceEditorClose",
        ].includes(id));
  $("deviceEditorSave").textContent = readback
    ? l("Проверить статус", "Check status")
    : t("save");
  editor.update();
}
async function submitDevice(e) {
  e.preventDefault();
  if (readOnly || !editing || editBusy) return;
  if (!editor.dirty() && !readback) return;
  const id = editing.id,
    name = $("deviceEditorName").value.trim();
  if (!name) {
    showFieldError(
      $("deviceEditorName"),
      l("Имя не может быть пустым.", "Name cannot be empty."),
    );
    return;
  }
  const patch = readback ?? {
    name,
    ingress: direction($("deviceEditorIngress").value),
    egress: direction($("deviceEditorEgress").value),
  };
  lockEditor(true);
  renderBoth();
  let rejected = "",
    ok = false;
  try {
    if (api) {
      if (!readback) {
        if (readTask) await readTask;
        try {
          const reply = await api.updateInventoryDevice(id, patch);
          if (reply?.ok === false || reply?.state === "failed")
            rejected =
              reply.publicMessage ??
              reply.error ??
              l("Изменение отклонено", "Update rejected");
        } catch {
          /* A lost response does not imply a rejection. Re-read first. */
        }
      }
      const loaded = await loadInventory(true),
        row = rows?.find((r) => r.id === id);
      ok =
        !rejected &&
        loaded &&
        !!row &&
        Object.keys(patch).every((k) => patch[k] === row[k]);
      readback = !ok && !rejected && !loaded ? patch : null;
      if (readback) deviceReadbacks.set(id, readback);
      else deviceReadbacks.delete(id);
    } else {
      state.devices[id] = patch;
      save();
      ok = true;
    }
    if (ok) {
      $("deviceEditor").close();
      notify(
        l("Изменения устройства подтверждены", "Device changes confirmed"),
      );
    } else if (rejected) notify(rejected, { kind: "error" });
    else
      notify(
        l(
          "Изменения устройства не подтверждены",
          "Device changes not confirmed",
        ),
        { kind: "notice" },
      );
  } finally {
    lockEditor(false);
    renderBoth();
  }
}
export function setupInventory() {
  setupClientDetails();
  for (const [id, settings] of [
    ["deviceTabs", false],
    ["settingsClientTabs", true],
  ])
    $(id).onclick = (e) => {
      const b = e.target.closest("[data-cat]");
      if (!b) return;
      const k = b.dataset.cat;
      categoryChoices[settings ? "settings" : "admin"] = k;
      deviceTables[settings ? "settings" : "admin"].firstPage();
      renderDevices(settings);
      if (settings && (k === modulesKey || k === "all") && !readDenied("modules"))
        loadModules();
      $(id).querySelector(`[data-cat="${k}"]`)?.focus();
    };
  for (const id of ["settingsClientsRefresh", "adminDevicesRefresh"])
    $(id).addEventListener("click", async () => {
      if (!api) {
        renderBoth();
        notify(t("refreshed"));
        return;
      }
      const calls = [];
      if (id === "settingsClientsRefresh" && has("getModules"))
        calls.push(loadModules());
      if (has("getInventory")) calls.push(loadInventory());
      const outcome = await Promise.allSettled(calls);
      const failure = outcome.some(
        (r) => r.status === "rejected" || r.value === false,
      );
      if (failure)
        notify(
          l("Не удалось обновить инвентарь", "Could not refresh inventory"),
          { kind: "error" },
        );
      else if (outcome.some((r) => r.value === true))
        notify(l("Инвентарь обновлён", "Inventory refreshed"));
    });
  editor = watchForm($("deviceEditorForm"), {
    button: $("deviceEditorSave"),
    read: () => [
      $("deviceEditorName").value.trim(),
      $("deviceEditorIngress").value,
      $("deviceEditorEgress").value,
    ],
    blocked: () => editBusy,
    onChange: () => {
      if (readback && !editBusy) $("deviceEditorSave").disabled = false;
    },
  });
  const close = () => {
    if (!editBusy)
      discardIfDirty({
        dirty: editor.dirty() && !readback,
        discard: () => $("deviceEditor").close(),
      });
  };
  $("deviceEditorClose").onclick = $("deviceEditorCancel").onclick = close;
  $("deviceEditor").oncancel = (e) => {
    e.preventDefault();
    close();
  };
  $("deviceEditor").onclose = () => {
    (editTrigger?.isConnected
      ? editTrigger
      : $("settingsClientsRefresh")
    ).focus();
    editing = null;
  };
  $("deviceEditorForm").onsubmit = submitDevice;
}
