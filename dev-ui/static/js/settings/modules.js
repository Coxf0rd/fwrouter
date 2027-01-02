import { notify, raiseToasts } from "../core/activity.js";
import {
  showPending,
  showFieldError,
  watchForm,
  discardIfDirty,
  confirmAction,
  reportRead,
  restoreFocus,
} from "../core/interaction.js";
import { $, esc, icon } from "../core/dom.js";
import { t, tr as l } from "../core/i18n.js";
import { api, has, isObj, invalid, readOnly, requireComplete, recordRead } from "../core/backend.js";
import { na, stamp } from "../core/format.js";
import { badgeOf, facts } from "./components.js";
import {
  getModuleFields,
  renderModuleFields,
  readModuleFields,
  summarizeConfig,
  publicModuleConfig,
} from "./module-fields.js";

const statuses = {
  active: ["Активен", "Active", "green"],
  disabled: ["Отключён", "Disabled", "neutral"],
  unavailable: ["Недоступен", "Unavailable", "error"],
  partial: ["Частично работает", "Partially operational", "warn"],
  unconfigured: ["Не настроен", "Not configured", "neutral"],
  unknown: ["Неизвестно", "Unknown", "neutral"],
};
const configStates = {
  clean: ["Нет ожидающих изменений", "No pending changes", "neutral"],
  applying: ["Применяется", "Applying", "warn"],
  saved: ["Сохранена", "Saved", "neutral"],
  pending: ["Ожидает применения", "Pending application", "warn"],
  applied: ["Применена", "Applied", "green"],
  failed: ["Ошибка применения", "Application failed", "error"],
  unknown: statuses.unknown,
};
const checks = {
  ok: ["Подтверждено", "Confirmed", "green"],
  failed: ["Ошибка", "Failed", "error"],
  partial: statuses.partial,
  skipped: ["Не проверялось", "Not checked", "neutral"],
  unknown: statuses.unknown,
};
const opNames = {
  edit: ["Изменить", "Edit"],
  enable: ["Включить", "Enable"],
  disable: ["Отключить", "Disable"],
  check: ["Проверить модуль", "Check module"],
  apply: ["Применить конфигурацию", "Apply configuration"],
  remove: ["Удалить", "Remove"],
  checkCapability: ["Проверить функцию", "Check function"],
};
const title = (k) => l(...opNames[k]);
const list = (x) => (Array.isArray(x) ? x.filter(isObj) : []);
const label = (x) => (typeof x === "string" && x.trim() ? x : na());
const redact = (message, secrets = []) => {
  let value = typeof message === "string" ? message : "";
  for (const secret of [...secrets].sort((a, b) => b.length - a.length))
    if (secret) value = value.replaceAll(secret, "•••");
  return value
    .replace(/(https?:\/\/)[^\s/@]+:[^\s/@]+@/gi, "$1•••@")
    .replace(/\b(?:bearer)\s+[\w.+/=-]+/gi, "Bearer •••");
};
const safe = (value, secrets) => esc(label(redact(value, secrets)));
const bool = (v, positive, negative) =>
  v === true
    ? `<span class="badge green">${positive}</span>`
    : v === false
      ? `<span class="badge neutral">${negative}</span>`
      : `<span class="badge neutral">${na()}</span>`;
const id = (v) => typeof v === "string" && Boolean(v.trim());
let snapshot = null,
  selection = null,
  reading = false,
  working = false,
  needsRead = false,
  pending = null,
  readback = null,
  notice = "",
  dialog = null,
  focusBack = null;
let recentCheck = null,
  formTracker,
  dialogDraft = false;
const locked = () => reading || working || !!pending || !!readback || needsRead;
const types = () => snapshot?.types ?? [];
const items = () => snapshot?.items ?? [];
const typeFor = (id) => types().find((t) => t.id === id);
const itemFor = (id) => items().find((t) => t.id === id);
const selectedModule = () =>
  selection?.kind === "module" ? itemFor(selection.id) : null;
const selectedType = () =>
  selection?.kind === "type"
    ? typeFor(selection.id)
    : typeFor(selectedModule()?.typeId);
const hiddenImpact = (m) =>
  Array.isArray(m?.disableImpact)
    ? m.disableImpact.filter((v) => typeof v === "string")
    : [];
const action = (v) => (v === true ? { allowed: true } : isObj(v) ? v : null);
const reasonMissing = () =>
  l(
    "API управления модулями не подключён.",
    "Module management API is not connected.",
  );
const initialMissing = () =>
  l(
    "Список модулей ещё не загружен.",
    "The module inventory has not been loaded.",
  );
function optionFor(t) {
  return getModuleFields(t).supported && t.canAdd === true;
}
function infoForKey(map, k) {
  return Object.hasOwn(map, k) ? map[k] : map.unknown;
}
// Canonical read-only registry references are display identities, not capabilities.
const isExternalRegistration = (m) => readOnly && typeof m.id === "string" &&
  m.id.length === 35 && /^connection:[0-9a-f]{24}$/.test(m.id);
const lifecycleOwners = {
  managed: ["FWRouter", "FWRouter"],
  external: ["Внешний оператор", "External operator"],
  none: ["Управление не настроено", "No lifecycle management configured"],
};
const connectionPurposes = {
  external_management: ["Внешнее управление", "External management"],
  external_vpn_module: ["Внешний VPN-модуль", "External VPN module"],
  external_network_source: ["Источник внешних устройств", "External network source"],
  display_only: ["Только отображение", "Display only"],
};
function moduleTypeLabel(m, type) {
  if (!isExternalRegistration(m)) return type?.name ?? m.typeName;
  const purpose = m.typeId === "external_network" ? "external_network_source" : m.typeId;
  return Object.hasOwn(connectionPurposes, purpose)
    ? l(...connectionPurposes[purpose])
    : l("Назначение не указано", "Purpose not reported");
}

// For modules, the facade reports runtime status separately from desired state.
export function moduleSnapshotState(m) {
  // A registration's disabled flag describes config, not the remote service.
  if (isExternalRegistration(m)) return { status: "unknown", active: null };
  const status = !readOnly && m.enabled === false
    ? "disabled"
    : typeof m.status === "string" && Object.hasOwn(statuses, m.status)
      ? m.status : "unknown";
  const inactive = readOnly
    ? status === "disabled"
    : m.enabled === false || m.available === false;
  return { status, active: status === "active" ? true : inactive ? false : null };
}
function operationButton(key, access, attr = "") {
  const p = action(access);
  if (!p) return "";
  return `<button type="button" class="btn ${key === "remove" ? "danger" : ""}" data-module-action="${key}" ${attr} ${p.allowed === true && !locked() && has("runModuleAction") ? "" : "disabled"} ${p.reason ? `title="${safe(p.reason)}"` : ""}>${title(key)}</button>`;
}
function reasonsFor(m) {
  const actions = Object.keys(opNames)
    .filter((k) => k !== "checkCapability")
    .map((k) => [k, action(m.actions?.[k])])
    .filter(([, p]) => p && p.allowed !== true);
  return actions.length
    ? `<ul class="module-reasons note">${actions.map(([k, p]) => `<li>${title(k)}: ${safe(p.reason ?? l("Недоступно.", "Unavailable."))}</li>`).join("")}</ul>`
    : "";
}
function checkBlock(check) {
  if (!isObj(check))
    return `<p class="note">${l("Результаты проверки не переданы.", "No check results reported.")}</p>`;
  return `<dl class="tool-facts">${facts([
    [l("Время проверки", "Checked at"), esc(stamp(check.checkedAt))],
    [
      l("Взаимодействие", "Interaction"),
      bool(
        check.connected,
        l("Установлено", "Established"),
        l("Не установлено", "Not established"),
      ),
    ],
    [
      l("Доступность", "Reachability"),
      bool(
        check.available,
        l("Доступен", "Reachable"),
        l("Недоступен", "Unreachable"),
      ),
    ],
  ])}</dl>${featureResults(check.features)}${issueView(check.issues)}`;
}
function issueView(items) {
  const rows = list(items);
  return rows.length
    ? `<ul class="reason-list">${rows.map((o) => `<li><div class="split"><strong>${safe(o.title ?? l("Диагностика", "Diagnostics"))}</strong><span class="badge ${o.severity === "error" ? "error" : o.severity === "warning" ? "warn" : "neutral"}">${o.severity === "error" ? l("Ошибка", "Error") : o.severity === "warning" ? l("Предупреждение", "Warning") : l("Сообщение", "Notice")}</span></div>${o.message ? `<p class="note">${safe(o.message)}</p>` : ""}</li>`).join("")}</ul>`
    : "";
}
function featureResults(items) {
  const rows = list(items);
  return rows.length
    ? `<div>${rows.map((f) => `<div class="module-feature"><strong>${safe(f.name ?? f.id)}</strong><div class="tool-right">${badgeOf(checks, f.status)}</div>${f.message ? `<p class="note">${safe(f.message)}</p>` : ""}</div>`).join("")}</div>`
    : "";
}
function capabilities(m) {
  const rows = list(m.capabilities);
  return rows.length
    ? `<div>${rows
        .map((c, i) => {
          const allowed = id(c.id) ? c.checkAction : null;
          return `<div class="module-feature"><strong>${safe(c.name)}</strong><div class="tool-right">${badgeOf(checks, c.status)}${bool(c.inUse, l("Используется", "In use"), l("Не используется", "Not in use"))}</div>${c.description ? `<p class="note">${safe(c.description)}</p>` : ""}${allowed ? `<div class="toolbar">${operationButton("checkCapability", allowed, `data-capability-index="${i}"`)}</div>` : ""}${action(allowed)?.allowed === false ? `<p class="note">${safe(action(allowed).reason ?? l("Проверка недоступна.", "Check unavailable."))}</p>` : ""}</div>`;
        })
        .join("")}</div>`
    : `<p class="note">${l("Список возможностей не передан.", "No capabilities reported.")}</p>`;
}
function detailView(m, type, wasOpen) {
  const moduleRecord = readOnly && m.id.startsWith("module:");
  const issues = list(m.issues),
    errors = issues.filter((i) => i.severity === "error").length,
    warnings = issues.filter((i) => i.severity === "warning").length;
  const config = summarizeConfig(type, m);
  const freshCheck = recentCheck?.moduleId === m.id ? recentCheck.data : null;
  const check =
    freshCheck &&
    (!m.lastCheck ||
      (Date.parse(freshCheck.checkedAt) || 0) >=
        (Date.parse(m.lastCheck.checkedAt) || 0))
      ? freshCheck
      : m.lastCheck;
  const details = (key, name, body) =>
    `<details class="tool-detail" data-module-detail="${key}" ${wasOpen.has(key) ? "open" : ""}><summary class="card-footer"><strong>${name}</strong>${icon("down", "chev")}</summary><div class="details-content stack">${body}</div></details>`;
  const controls = Object.keys(opNames)
    .filter(
      (k) =>
        k !== "checkCapability" &&
        (k !== "enable" || m.enabled !== true) &&
        (k !== "disable" || m.enabled !== false),
    )
    .map((k) =>
      operationButton(
        k,
        k === "edit" && canRun(m, k) && !canConfigure(m)
          ? { allowed: false, reason: schemaProblem() }
          : m.actions?.[k],
      ),
    )
    .join("");
  return `<div class="stack"><div class="split"><h4>${safe(m.name)}</h4>${badgeOf(statuses, moduleSnapshotState(m).status)}</div><p class="note">${safe(moduleTypeLabel(m, type))}${m.description || type?.description ? " · " + safe(m.description ?? type.description) : ""}</p><dl class="tool-facts">${facts(
    [
      [
        l("Регистрация", "Registration"),
        isExternalRegistration(m)
          ? l("Внешняя регистрация", "External registration")
          : moduleRecord
            ? l("Модуль FWRouter", "FWRouter module")
            : bool(true, l("Зарегистрирован", "Registered"), ""),
      ],
      ...(moduleRecord ? [[
        l("Кто управляет", "Lifecycle owner"),
        typeof m.lifecycleMode === "string" && Object.hasOwn(lifecycleOwners, m.lifecycleMode)
          ? l(...lifecycleOwners[m.lifecycleMode])
          : l("Неизвестно", "Unknown"),
      ]] : []),
      [
        readOnly ? l("Задано в настройках", "Configured state")
          : l("Использование модуля", "Module enabled"),
        bool(m.enabled, l("Включён", "Enabled"), l("Выключен", "Disabled")),
      ],
      ...(readOnly
        ? [[l("Связь и доступность", "Connection and reachability"),
            l("Не подтверждены", "Unconfirmed")]]
        : [
            [l("Подключение", "Connection"),
              bool(m.connected, l("Установлено", "Established"), l("Нет соединения", "Not connected"))],
            [l("Доступность", "Reachability"),
              bool(m.available, l("Доступен", "Reachable"), l("Недоступен", "Unreachable"))],
          ]),
      [
        l("Конфигурация", "Configuration"),
        badgeOf(configStates, m.configState),
      ],
      [
        l("Последняя успешная проверка", "Last successful check"),
        esc(stamp(m.lastSuccessAt)),
      ],
    ],
  )}</dl>${!readOnly && m.required === false && m.enabled === false ? `<p class="note">${l("Модуль отключён и не требуется для работы FWRouter.", "The module is disabled and not required by FWRouter.")}</p>` : ""}<div class="module-actions">${controls}</div>${reasonsFor(m)}${
    hiddenImpact(m).length
      ? `<p class="note">${l("При отключении станут недоступны:", "Disabling affects:")} ${hiddenImpact(
          m,
        )
          .map((v) => safe(v))
          .join(", ")}</p>`
      : ""
  }
 ${details("features", l("Возможности", "Capabilities"), capabilities(m))}
 ${details("check", l("Последняя проверка", "Latest check"), checkBlock(check))}
 ${details("config", l("Текущая конфигурация", "Current configuration"), config.length ? `<dl class="tool-facts">${facts(config)}</dl>` : `<p class="note">${l("Параметры не переданы.", "No parameters reported.")}</p>`)}
 ${details("issues", l("Ошибки и предупреждения", "Errors and warnings") + (issues.length ? ` · ${errors} / ${warnings}` : ""), issueView(issues) || `<p class="note">${Array.isArray(m.issues) ? l("Ошибок и предупреждений не передано.", "No errors or warnings reported.") : na()}</p>`)}
 </div>`;
}
export function renderModules() {
  const restore = restoreFocus($("moduleDetail"));
  const m = readOnly && (needsRead || reading) ? null : selectedModule(),
    type = selectedType();
  $("moduleSummary").textContent = !has("getModules")
    ? reasonMissing()
    : !snapshot
      ? initialMissing()
      : readOnly
        ? l("Сведения по данным API", "Details reported by the API")
        : `${items().length} · ${l("зарегистрировано", "registered")} / ${types().filter(optionFor).length} · ${l("доступно типов", "types available")}`;
  const canAdd = types().some(optionFor) && has("runModuleAction");
  $("moduleAdd").disabled = locked() || !canAdd;
  $("moduleAdd").title = !has("runModuleAction")
    ? reasonMissing()
    : !canAdd
      ? l(
          "Backend не сообщил о доступных для добавления типах.",
          "No addable module types reported.",
        )
      : locked()
        ? l("Дождитесь окончания операции.", "Wait for the current operation.")
        : "";
  showPending($("inventoryModulePanel"), working || reading);
  $("moduleFeedback").textContent =
    reading && (readOnly || !snapshot) ? t("modulesLoading")
      : readOnly && needsRead ? t("modulesFailed") : notice;
  $("moduleResumeRow").hidden =
    (!pending && !readback) ||
    working ||
    $("moduleDialog").open ||
    $("actionConfirm").open;
  $("moduleResume").disabled = !readback && !has("getModuleOperation");
  const open = new Set(
    [...$("moduleDetail").querySelectorAll("[data-module-detail][open]")].map(
      (x) => x.dataset.moduleDetail,
    ),
  );
  $("moduleDetail").hidden = !m;
  $("moduleDetail").innerHTML = m ? detailView(m, type, open) : "";
  restore();
}

function sync() {
  renderModules();
  inventoryChanged();
  const modal = $("moduleDialog");
  if (modal.open) {
    showPending(modal, working);
    $("moduleDialogStatus").textContent = notice;
    $("moduleDialogClose").disabled = working;
    modal.querySelector("fieldset")?.toggleAttribute("disabled", locked());
    $("moduleDialogResume").hidden = (!pending && !readback) || working;
    $("moduleDialogResume").disabled = !readback && !has("getModuleOperation");
    formTracker?.update();
  }
}
async function read() {
  const data = requireComplete(await api.getModules(), readOnly);
  const good = (rows, needed) =>
    Array.isArray(rows) &&
    rows.every(
      (r) => isObj(r) && id(r.id) && id(r.name) && (!needed || id(r.typeId)),
    ) &&
    new Set(rows.map((r) => r.id)).size === rows.length;
  if (!good(data?.types, false) || !good(data.items, true)) throw invalid();
  snapshot = {
    types: data.types,
    items: data.items.map((m) => ({
      ...m,
      config: publicModuleConfig(
        data.types.find((t) => t.id === m.typeId),
        m,
      ),
    })),
  };
  if (!selectedModule()) selection = null;
}
const publicError = (error, fallback, secrets) =>
  redact(error?.publicMessage, secrets) || fallback;
export async function loadModules() {
  if (!has("getModules") || reading || working || pending) return;
  reading = true;
  notice = "";
  sync();
  try {
    await read();
    needsRead = false;
    recordRead("modules", null, loadModules);
    return true;
  } catch (e) {
    if (recordRead("modules", e, loadModules)) {
      snapshot = null;
      selection = null;
    }
    needsRead = readOnly || !!snapshot;
    notice =
      publicError(
        e,
        l(
          "Не удалось загрузить состояние модулей.",
          "Could not read the module state.",
        ),
      ) +
      (snapshot
        ? " · " +
          l("Показан предыдущий снимок.", "Showing the previous snapshot.")
        : "");
    return false;
  } finally {
    reading = false;
    sync();
  }
}
function openDialog(meta, trigger) {
  dialog = meta;
  dialogDraft = false;
  focusBack = trigger;
  notice = "";
  renderDialog();
  $("moduleDialog").showModal();
  raiseToasts();
  sync();
}
function renderDialog() {
  const m = dialog.module,
    tId = dialog.typeId,
    type = typeFor(tId),
    adding = dialog.kind === "create",
    editing = dialog.kind === "edit";
  $("moduleDialogTitle").textContent = adding
    ? t("addModule")
    : editing
      ? l("Настроить модуль", "Configure module")
      : "";
  const options = types().filter(optionFor);
  const schema = getModuleFields(type, editing, m);
  dialog.fields = schema.fields;
  const kindField = adding
    ? `<label class="field wide"><span>${l("Тип модуля", "Module type")}</span><select class="input" id="moduleTypeInput" required><option value="">${l("Выберите тип", "Select a type")}</option>${options.map((row, index) => `<option value="${index}" ${tId === row.id ? "selected" : ""}>${safe(row.name)}</option>`).join("")}</select></label>`
    : `<p class="note wide">${safe(type?.name ?? m.typeName)}</p>`;
  const configNote = type?.description
    ? `<p class="note wide">${safe(type.description)}</p>`
    : "";
  $("moduleDialogBody").innerHTML =
    `<form id="moduleConfigForm" class="stack"><fieldset class="form-grid module-form-fields">${kindField}${configNote}<label class="field wide"><span>${l("Название или идентификатор", "Name or identifier")}</span><input class="input" id="moduleNameInput" value="${esc(dialog.name ?? m?.name ?? "")}" maxlength="128" autocomplete="off" required ${editing && m.nameEditable === false ? "readonly" : ""}></label>${dialog.fields.length ? `<p class="note module-form-divider wide">${l("Параметры модуля", "Module parameters")}</p>${renderModuleFields(dialog.fields, m)}` : ""}<div class="wide"><button type="submit" class="btn primary" ${type && schema.supported ? "" : "disabled"}>${t("save")}</button> <button type="button" class="btn" data-module-cancel>${t("cancel")}</button></div></fieldset></form>`;
  formTracker = watchForm($("moduleConfigForm"), {
    blocked: () =>
      locked() ||
      !type ||
      !schema.supported ||
      !$("moduleNameInput")?.value.trim(),
  });
  formTracker.update();
}
function canRun(m, key) {
  return Boolean(m) && action(m.actions?.[key])?.allowed === true;
}
const schemaProblem = () =>
  l(
    "Редактирование недоступно: нет поддерживаемого описания полей.",
    "Editing is unavailable: the field schema is missing or unsupported.",
  );
function canConfigure(m) {
  const type = typeFor(m?.typeId);
  return !!type && getModuleFields(type, true, m).supported;
}
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
function stateOf(r) {
  if (
    !isObj(r) ||
    !["succeeded", "failed", "queued", "running"].includes(r.state)
  )
    throw invalid();
  return r.state;
}
async function finish(result, command, secrets) {
  const ok = result.state === "succeeded";
  const moduleId = command.moduleId ?? result.moduleId;
  if (id(moduleId) && isObj(result.check)) {
    recentCheck = { moduleId, data: result.check };
  }
  if (ok && id(result.moduleId) && command.action === "create")
    selection = { kind: "module", id: result.moduleId };
  let refreshed = false;
  try {
    await read();
    needsRead = false;
    refreshed = true;
    reportRead("modules", null, loadModules);
  } catch (e) {
    needsRead = true;
    reportRead("modules", e, loadModules);
  }
  const checkAction = ["check", "checkCapability"].includes(command.action);
  const canonical =
    refreshed &&
    (command.action !== "remove" || !itemFor(moduleId)) &&
    (command.action !== "disable" || itemFor(moduleId)?.enabled === false) &&
    (command.action !== "enable" || itemFor(moduleId)?.enabled === true) &&
    (command.action !== "create" || !id(moduleId) || !!itemFor(moduleId));
  // The terminal reply was already received. Retrying checks the inventory, not the mutation.
  readback =
    ok && !canonical
      ? {
          result: { state: "succeeded", moduleId: result.moduleId },
          command: { action: command.action, moduleId: command.moduleId },
        }
      : null;
  notice = needsRead
    ? l(
        "Состояние модулей устарело. Обновите список.",
        "Module state is stale. Refresh the list.",
      )
    : "";
  const outcome = !ok
    ? {
        status: "error",
        message:
          redact(result.publicMessage, secrets) ||
          l("FWRouter отклонил действие", "FWRouter rejected the action"),
      }
    : !canonical
      ? {
          status: "unknown",
          message: l(
            "Актуальное состояние не подтверждено",
            "The current state is not confirmed",
          ),
        }
      : {
          status: "success",
          message: checkAction
            ? l("Результаты проверки получены", "Check results received")
            : command.action === "remove"
              ? l("Модуль удалён", "Module deleted")
              : l("Изменения модуля подтверждены", "Module changes confirmed"),
        };
  if (outcome.status === "success" && $("moduleDialog").open)
    $("moduleDialog").close();
  if (checkAction && moduleId === selectedModule()?.id) {
    renderModules();
    $("moduleDetail")
      .querySelector('[data-module-detail="check"]')
      ?.setAttribute("open", "");
  }
  return readback
    ? { ...outcome, retryLabel: l("Проверить статус", "Check status") }
    : outcome;
}
async function poll(secrets = []) {
  if (!pending) return;
  if (!has("getModuleOperation")) {
    notice = l(
      "Операция запущена, но API чтения её статуса не подключён.",
      "The operation started, but its status API is not connected.",
    );
    return;
  }
  try {
    for (let i = 0; i < 40; i++) {
      const result = await api.getModuleOperation(pending.id);
      if (["succeeded", "failed"].includes(stateOf(result))) {
        const command = pending.command;
        pending = null;
        return finish(result, command, secrets);
      }
      await sleep(750);
    }
    notice = l(
      "Подтверждение ещё не получено. Проверьте статус той же операции.",
      "Confirmation is still pending. Check the same operation again.",
    );
  } catch (e) {
    notice = publicError(
      e,
      l(
        "Не удалось считать статус. Повторите проверку той же операции.",
        "Could not read the status. Check the same operation again.",
      ),
      secrets,
    );
  }
}
const unknown = () => ({
  status: "unknown",
  message:
    notice ||
    l("Результат операции не подтверждён", "Operation result not confirmed"),
  ...(pending ? { retryLabel: l("Проверить статус", "Check status") } : {}),
});
function emit(outcome, quiet) {
  if (!quiet)
    notify(outcome.message, {
      kind:
        outcome.status === "success"
          ? "success"
          : outcome.status === "error"
            ? "error"
            : "notice",
    });
  return outcome;
}
async function run(command, secrets = [], quiet = false) {
  if (locked() || !has("runModuleAction")) return emit(unknown(), quiet);
  working = true;
  notice = "";
  sync();
  try {
    const response = await api.runModuleAction(command);
    if (["failed", "succeeded"].includes(stateOf(response)))
      return emit(await finish(response, command, secrets), quiet);
    if (!id(response.id)) throw invalid();
    pending = {
      id: response.id,
      command: { action: command.action, moduleId: command.moduleId },
    };
    return emit((await poll(secrets)) ?? unknown(), quiet);
  } catch (e) {
    notice = publicError(
      e,
      l("Результат операции не подтверждён", "Operation result not confirmed"),
      secrets,
    );
    try {
      await read();
      needsRead = false;
      reportRead("modules", null, loadModules);
      if (command.action === "remove" && !itemFor(command.moduleId)) {
        notice = "";
        return emit(
          { status: "success", message: l("Модуль удалён", "Module deleted") },
          quiet,
        );
      }
    } catch (e) {
      needsRead = true;
      reportRead("modules", e, loadModules);
    }
    return emit(unknown(), quiet);
  } finally {
    working = false;
    sync();
  }
}
async function resume(quiet = false) {
  if (working || (!readback && (!pending || !has("getModuleOperation"))))
    return emit(unknown(), quiet);
  working = true;
  sync();
  try {
    return emit(
      (readback
        ? await finish(readback.result, readback.command, [])
        : await poll()) ?? unknown(),
      quiet,
    );
  } finally {
    working = false;
    sync();
  }
}
let inventoryChanged = () => {};
export function selectedInventoryModuleId() {
  return selectedModule()?.id ?? null;
}
export function moduleInventoryState() {
  return {
    items: readOnly && (needsRead || reading) ? [] : items().map((m) => ({
      id: m.id,
      name: m.name,
      typeName: moduleTypeLabel(m, typeFor(m.typeId)),
      ...moduleSnapshotState(m),
    })),
    loading: reading,
    failed: readOnly ? needsRead : !!notice && (!snapshot || needsRead),
    available: has("getModules"),
    selectedId: selectedModule()?.id ?? null,
  };
}
export function moduleInventoryStatus(m) {
  const status = infoForKey(statuses, m.status);
  return { label: l(status[0], status[1]), html: badgeOf(statuses, m.status) };
}
export function clearModuleSelection() {
  selection = null;
  renderModules();
}
export function selectModuleFromInventory(moduleId) {
  if (!itemFor(moduleId)) return;
  selection =
    selection?.id === moduleId ? null : { kind: "module", id: moduleId };
  $("moduleDetail").replaceChildren();
  sync();
}
export function setupModules(onInventoryChange) {
  inventoryChanged = onInventoryChange;
  $("moduleResume").onclick = $("moduleDialogResume").onclick = () => resume();
  $("actionConfirm").addEventListener("close", renderModules);
  $("moduleAdd").onclick = (e) => {
    if (!locked() && types().some(optionFor) && has("runModuleAction"))
      openDialog({ kind: "create", typeId: null }, e.currentTarget);
  };
  $("moduleDetail").onclick = (e) => {
    if (locked() || !has("runModuleAction")) return;
    const b = e.target.closest("[data-module-action]");
    if (!b || b.disabled) return;
    const m = selectedModule();
    const k = b.dataset.moduleAction;
    if (k === "checkCapability") {
      const f = list(m?.capabilities)[Number(b.dataset.capabilityIndex)];
      if (id(f?.id) && action(f.checkAction)?.allowed === true)
        run({ action: k, moduleId: m.id, capabilityId: f.id });
      return;
    }
    if (!canRun(m, k)) return;
    if (k === "edit") {
      if (canConfigure(m))
        openDialog({ kind: k, module: m, typeId: m.typeId }, b);
      return;
    }
    if (k === "remove" || k === "disable") {
      const remove = k === "remove";
      const description = remove
        ? l(
            "FWRouter удалит этот модуль. Другие объекты не входят в запрос.",
            "FWRouter will delete this module. No other objects are included in the request.",
          )
        : l(
            "FWRouter отключит модуль, но сохранит его конфигурацию.",
            "FWRouter will disable the module without removing its configuration.",
          ) +
          (hiddenImpact(m).length
            ? " " +
              hiddenImpact(m)
                .map((x) => redact(x))
                .join(" · ")
            : "");
      confirmAction({
        object: redact(m.name),
        description,
        trigger: b,
        ...(!remove
          ? {
              title: l("Отключить модуль?", "Disable module?"),
              action: title(k),
            }
          : {}),
        perform: async () => {
          if (pending || readback) return resume(true);
          if (needsRead) {
            await loadModules();
            if (needsRead) return unknown();
          }
          if (remove && !itemFor(m.id))
            return {
              status: "success",
              message: l("Модуль удалён", "Module deleted"),
            };
          if (!canRun(itemFor(m.id), k))
            return {
              status: "error",
              message: l(
                "Действие больше недоступно",
                "Action is no longer available",
              ),
            };
          return run({ action: k, moduleId: m.id }, [], true);
        },
      });
      return;
    }
    if (Object.hasOwn(opNames, k)) run({ action: k, moduleId: m.id });
  };
  const close = () => {
    if (!working)
      discardIfDirty({
        dirty: !pending && !readback && (dialogDraft || formTracker?.dirty()),
        discard: () => $("moduleDialog").close(),
      });
  };
  $("moduleDialogClose").onclick = close;
  $("moduleDialog").oncancel = (e) => {
    e.preventDefault();
    close();
  };
  $("moduleDialog").onclose = () => {
    dialog = null;
    formTracker = null;
    $("moduleDialogBody").replaceChildren();
    renderModules();
    (focusBack?.isConnected
      ? focusBack
      : $("moduleAdd").hidden
        ? $("settingsClientsRefresh")
        : $("moduleAdd")
    ).focus();
    focusBack = null;
  };
  $("moduleDialogBody").onchange = (e) => {
    if (e.target.id !== "moduleTypeInput" || !dialog || locked()) return;
    dialogDraft = true;
    dialog.name = $("moduleNameInput").value;
    dialog.typeId =
      e.target.value === ""
        ? null
        : types().filter(optionFor)[Number(e.target.value)]?.id;
    renderDialog();
    $("moduleTypeInput").focus();
  };
  $("moduleDialogBody").onclick = (e) => {
    if (e.target.closest("[data-module-cancel]")) close();
  };
  $("moduleDialogBody").onsubmit = (e) => {
    if (e.target.id !== "moduleConfigForm") return;
    e.preventDefault();
    if (!dialog || locked() || !e.target.reportValidity()) return;
    const name = $("moduleNameInput").value.trim();
    if (!name) {
      showFieldError(
        $("moduleNameInput"),
        l("Укажите имя модуля.", "Enter a module name."),
      );
      return;
    }
    const current = dialog.module ? itemFor(dialog.module.id) : null,
      type = typeFor(dialog.typeId);
    if (dialog.kind === "create" && (!type || !optionFor(type))) return;
    if (
      dialog.kind === "edit" &&
      (!canRun(current, "edit") || !canConfigure(current))
    )
      return;
    const values = readModuleFields(dialog.fields, e.target);
    if (!values) return;
    e.target
      .querySelectorAll("[type=password]")
      .forEach((el) => (el.value = ""));
    const command =
      dialog.kind === "create"
        ? { action: "create", typeId: type.id, name, config: values.config }
        : {
            action: "edit",
            moduleId: current.id,
            config: values.config,
            ...(current.nameEditable === false ? {} : { name }),
          };
    run(command, values.secrets);
  };
}
