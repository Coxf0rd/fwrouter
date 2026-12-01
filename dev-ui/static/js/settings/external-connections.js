import {
  showPending,
  showFieldError,
  watchForm,
  discardIfDirty,
  reportRead,
} from "../core/interaction.js";
import { notify, raiseToasts } from "../core/activity.js";
import { $, esc, icon } from "../core/dom.js";
import { t, tr as l } from "../core/i18n.js";
import { api, has, invalid, isObj } from "../core/backend.js";
import {
  getModuleFields,
  renderModuleFields,
  readModuleFields,
} from "./module-fields.js";

const id = (v) => typeof v === "string" && Boolean(v.trim());
let tracker,
  staged = false,
  readback = false;
let types = null,
  typeId = null,
  name = "",
  fields = [],
  opening = false,
  working = false,
  pending = null,
  notice = "",
  opener = null,
  afterCreate;
const unavailable = () =>
  l(
    "Подключите API внешних подключений FWRouter, чтобы загрузить поддерживаемые типы и сохранить подключение.",
    "Connect the FWRouter external connections API to load supported types and save a connection.",
  );
const formTypes = () =>
  types?.filter((r) => r.canAdd !== false && getModuleFields(r).supported) ??
  [];
const delay = (ms) => new Promise((r) => setTimeout(r, ms));
const redact = (s, secrets = []) => {
  let out = typeof s === "string" ? s : "";
  for (const v of [...secrets].sort((a, b) => b.length - a.length))
    if (v) out = out.replaceAll(v, "•••");
  return out;
};
export function renderExternalConnectionButton() {
  const button = $("settingsConnectionsAddHeader");
  button.textContent =
    pending || readback
      ? l("Статус подключения", "Connection status")
      : t("addConnection");
}
function lockUi() {
  const blocked = working || opening || !!pending || readback;
  renderExternalConnectionButton();
  showPending($("externalConnectionDialog"), working || opening);
  $("externalConnectionClose").disabled = working;
  $("externalConnectionDialog")
    .querySelector("fieldset")
    ?.toggleAttribute("disabled", blocked);
  $("externalConnectionResumeRow").hidden = (!pending && !readback) || working;
  $("externalConnectionResume").disabled =
    !readback && !has("getExternalConnectionOperation");
  $("externalConnectionStatus").textContent = opening
    ? l("Загрузка типов…", "Loading connection types…")
    : notice;
  tracker?.update();
  const btn = $("externalConnectionSave");
  if (btn) {
    btn.classList.toggle("table-busy-icon", working);
    btn.toggleAttribute("aria-busy", working);
  }
}
function draw() {
  const body = $("externalConnectionBody"),
    eligible = formTypes(),
    type = eligible.find((x) => x.id === typeId);
  const supported =
    has("getExternalConnectionTypes") && has("createExternalConnection");
  fields = getModuleFields(type).fields;
  tracker = null;
  if (!supported) {
    body.innerHTML = `<div class="source-detail note">${unavailable()}</div>`;
    lockUi();
    return;
  }
  if (!types || !eligible.length) {
    body.innerHTML = types
      ? `<p class="note">${l("FWRouter не предоставил доступных для добавления типов.", "FWRouter supplied no addable connection types.")}</p>`
      : "";
    lockUi();
    return;
  }
  body.innerHTML = `<form id="externalConnectionForm"><fieldset class="form-grid module-form-fields"><label class="field wide"><span>${l("Тип подключения", "Connection type")}</span><select id="externalConnectionType" class="input" required><option value="">${l("Выберите тип", "Choose a type")}</option>${eligible.map((r, i) => `<option value="${i}" ${typeId === r.id ? "selected" : ""}>${esc(r.name)}</option>`).join("")}</select></label>${type?.description ? `<p class="wide note">${esc(type.description)}</p>` : ""}<label class="field wide"><span>${l("Название", "Name")}</span><input id="externalConnectionName" class="input" maxlength="128" value="${esc(name)}" autocomplete="off" required></label>${renderModuleFields(fields, null)}<div class="wide"><button class="btn primary" id="externalConnectionSave" type="submit" ${type ? "" : "disabled"}>${icon("refresh")}<span>${t("save")}</span></button> <button type="button" class="btn" id="externalConnectionCancel">${t("cancel")}</button></div></fieldset></form>`;
  tracker = watchForm($("externalConnectionForm"), {
    blocked: () =>
      opening ||
      working ||
      !!pending ||
      readback ||
      !type ||
      !$("externalConnectionName")?.value.trim(),
  });
  lockUi();
}
async function open(button) {
  const dialog = $("externalConnectionDialog");
  if (dialog.open) return;
  opener = button;
  if (!pending && !readback) {
    staged = false;
    notice = "";
    typeId = null;
    name = "";
  }
  dialog.showModal();
  raiseToasts();
  if (
    pending ||
    readback ||
    !has("getExternalConnectionTypes") ||
    !has("createExternalConnection")
  ) {
    draw();
    return;
  }
  if (opening) {
    draw();
    return;
  }
  opening = true;
  types = null;
  draw();
  try {
    const response = await api.getExternalConnectionTypes();
    if (
      !Array.isArray(response?.types) ||
      response.types.some((r) => !id(r?.id) || !id(r.name)) ||
      new Set(response.types.map((r) => r.id)).size !== response.types.length
    )
      throw invalid();
    types = response.types;
    reportRead("connection-types", null);
  } catch (e) {
    reportRead("connection-types", e);
    notice =
      redact(e?.publicMessage) ||
      l(
        "Не удалось загрузить типы подключения.",
        "Could not load connection types.",
      );
  } finally {
    opening = false;
    if (dialog.open) draw();
  }
}
const operationState = (r) => {
  if (
    !isObj(r) ||
    !["succeeded", "failed", "running", "queued"].includes(r.state)
  )
    throw invalid();
  return r.state;
};
async function finish(result, secrets) {
  if (result.state === "succeeded") {
    const loaded = await afterCreate();
    if (loaded === true) {
      readback = false;
      $("externalConnectionDialog").close();
      notify(l("Подключение добавлено", "Connection added"));
    } else {
      readback = true;
      notice = l(
        "Не удалось подтвердить актуальный список. Проверьте статус.",
        "Could not confirm the current list. Check status.",
      );
      notify(notice, { kind: "notice" });
    }
  } else {
    notice = "";
    notify(
      redact(result.publicMessage, secrets) ||
        l(
          "FWRouter отклонил создание подключения",
          "FWRouter rejected the connection",
        ),
      { kind: "error" },
    );
  }
}
async function poll(secrets = []) {
  if (!has("getExternalConnectionOperation")) {
    notice = l(
      "API статуса операции не подключён.",
      "Operation status API is not connected.",
    );
    return;
  }
  try {
    for (let i = 0; i < 40; i++) {
      const result = await api.getExternalConnectionOperation(pending),
        state = operationState(result);
      if (state === "succeeded" || state === "failed") {
        pending = null;
        await finish(result, secrets);
        return;
      }
      await delay(750);
    }
  } catch (e) {
    notice =
      redact(e?.publicMessage, secrets) ||
      l(
        "Не удалось прочитать статус. Проверьте ту же операцию повторно.",
        "Could not read the status. Check the same operation again.",
      );
    return;
  }
  notice = l(
    "Операция ещё не подтверждена. Проверьте её статус.",
    "The operation is not confirmed yet. Check its status.",
  );
}
async function submit(event) {
  event.preventDefault();
  if (
    opening ||
    working ||
    pending ||
    readback ||
    !event.target.reportValidity()
  )
    return;
  const type = formTypes().find((r) => r.id === typeId);
  if (!type) return;
  const input = $("externalConnectionName");
  name = input.value.trim();
  if (!name) {
    showFieldError(
      input,
      l("Укажите название подключения.", "Enter a connection name."),
    );
    return;
  }
  const values = readModuleFields(fields, event.target);
  if (!values) return;
  event.target
    .querySelectorAll("[type=password]")
    .forEach((el) => (el.value = ""));
  working = true;
  notice = "";
  lockUi();
  try {
    const result = await api.createExternalConnection({
      typeId: type.id,
      name,
      config: values.config,
    });
    const state = operationState(result);
    if (state === "queued" || state === "running") {
      if (!id(result.id)) throw invalid();
      pending = result.id;
      await poll(values.secrets);
    } else await finish(result, values.secrets);
  } catch (e) {
    notice =
      redact(e?.publicMessage, values.secrets) ||
      l(
        "Результат сохранения не подтверждён.",
        "The save result could not be confirmed.",
      );
    await afterCreate();
    notify(notice, { kind: "notice" });
  } finally {
    working = false;
    if (pending && notice) notify(notice, { kind: "notice" });
    lockUi();
  }
}
export function setupExternalConnections(refreshInventory) {
  afterCreate = refreshInventory;
  $("settingsConnectionsAddHeader").onclick = (e) => open(e.currentTarget);
  const close = () => {
    if (!working)
      discardIfDirty({
        dirty: !pending && !readback && (staged || tracker?.dirty()),
        discard: () => $("externalConnectionDialog").close(),
      });
  };
  $("externalConnectionClose").onclick = close;
  $("externalConnectionBody").onclick = (e) => {
    if (e.target.closest("#externalConnectionCancel")) close();
  };
  $("externalConnectionDialog").oncancel = (e) => {
    e.preventDefault();
    close();
  };
  $("externalConnectionDialog").onclose = () => {
    $("externalConnectionBody").replaceChildren();
    opener?.focus({ preventScroll: true });
  };
  $("externalConnectionBody").onchange = (e) => {
    if (e.target.id !== "externalConnectionType") return;
    staged = true;
    name = $("externalConnectionName").value;
    typeId =
      e.target.value === "" ? null : formTypes()[Number(e.target.value)]?.id;
    draw();
    $("externalConnectionType").focus();
  };
  $("externalConnectionBody").onsubmit = submit;
  $("externalConnectionResume").onclick = async () => {
    if (
      working ||
      (!readback && (!pending || !has("getExternalConnectionOperation")))
    )
      return;
    working = true;
    lockUi();
    try {
      if (readback) await finish({ state: "succeeded" }, []);
      else await poll();
    } finally {
      working = false;
      if (pending && notice) notify(notice, { kind: "notice" });
      lockUi();
    }
  };
}
