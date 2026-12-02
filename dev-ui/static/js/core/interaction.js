import { $ } from "./dom.js";
import { t, tr as l } from "./i18n.js";
import { notify, raiseToasts } from "./activity.js";

// Existing views control their own conflict groups. This only supplies shared styling/ARIA.
export function showPending(root, pending) {
  if (!root) return;
  root.toggleAttribute("data-pending", Boolean(pending));
  if (pending) root.setAttribute("aria-busy", "true");
  else root.removeAttribute("aria-busy");
}
export function showFieldError(field, message) {
  if (!field) return;
  const container = field.closest(".field") ?? field.parentElement;
  const key = `${field.id || "field"}-error`;
  let note = [...container.children].find((x) => x.id === key);
  const desc = (field.getAttribute("aria-describedby") ?? "")
    .split(" ")
    .filter((x) => x && x !== key);
  if (message) {
    if (!note) {
      note = document.createElement("small");
      note.id = key;
      note.className = "field-error";
      container.append(note);
    }
    note.textContent = message;
    field.setAttribute("aria-invalid", "true");
    desc.push(key);
  } else {
    note?.remove();
    field.removeAttribute("aria-invalid");
  }
  if (desc.length) field.setAttribute("aria-describedby", desc.join(" "));
  else field.removeAttribute("aria-describedby");
}
export function formValues(form) {
  return [
    ...form.querySelectorAll("input:not([type=hidden]),select,textarea"),
  ].map((el) =>
    el.type === "checkbox" || el.type === "radio" ? el.checked : el.value,
  );
}
export function watchForm(
  form,
  {
    button = form?.querySelector("button[type=submit],button:not([type])"),
    read = () => formValues(form),
    blocked = () => false,
    validate = false,
    onChange,
  } = {},
) {
  const encode = () => JSON.stringify(read());
  let baseline = encode();
  const dirty = () => baseline !== encode();
  const update = () => {
    if (button)
      button.disabled =
        blocked() ||
        !dirty() ||
        (validate &&
          [...form.elements].some((f) => f.willValidate && !f.validity.valid));
    onChange?.(dirty());
  };
  form.addEventListener("input", (e) => {
    if (e.target.matches("input,select,textarea")) showFieldError(e.target, "");
    update();
  });
  form.addEventListener("change", update);
  form.addEventListener(
    "invalid",
    (e) => {
      e.preventDefault();
      showFieldError(e.target, e.target.validationMessage);
      const first = [...form.elements].find(
        (x) => x.willValidate && !x.validity.valid,
      );
      if (first === e.target) first.focus({ preventScroll: true });
    },
    true,
  );
  return {
    dirty,
    update,
    commit() {
      baseline = encode();
      update();
    },
  };
}
let confirmation = null;
function confirmBusy(value) {
  const dialog = $("actionConfirm");
  showPending(dialog, value);
  $("actionConfirmCancel").disabled = $("actionConfirmRun").disabled = value;
}
export function confirmAction({
  object = "",
  description,
  action = l("Удалить", "Delete"),
  title = l("Подтвердите удаление", "Confirm deletion"),
  danger = true,
  perform,
  trigger = document.activeElement,
}) {
  if (confirmation) return;
  const dialog = $("actionConfirm");
  confirmation = { perform, trigger, action, busy: false };
  $("actionConfirmTitle").textContent = title;
  $("actionConfirmObject").textContent = object;
  $("actionConfirmObject").hidden = !object;
  $("actionConfirmDescription").textContent = description;
  $("actionConfirmCancel").textContent = t("cancel");
  const accept = $("actionConfirmRun");
  accept.textContent = action;
  accept.className = `btn ${danger ? "danger" : "primary"}`;
  confirmBusy(false);
  dialog.showModal();
  raiseToasts();
}
export function discardIfDirty({ dirty, discard, trigger }) {
  if (!dirty) {
    discard();
    return;
  }
  confirmAction({
    title: l("Несохранённые изменения", "Unsaved changes"),
    description: l(
      "Закрыть форму и отменить изменения?",
      "Close the form and discard your changes?",
    ),
    action: l("Не сохранять", "Discard changes"),
    danger: false,
    trigger,
    perform: () => {
      discard();
      return { status: "success" };
    },
  });
}
export function setupConfirmation() {
  const dialog = $("actionConfirm");
  $("actionConfirmCancel").onclick = () => {
    if (!confirmation?.busy) dialog.close();
  };
  dialog.oncancel = (e) => {
    if (confirmation?.busy) e.preventDefault();
  };
  $("actionConfirmRun").onclick = async () => {
    const task = confirmation;
    if (!task || task.busy) return;
    task.busy = true;
    confirmBusy(true);
    try {
      const reply = await task.perform();
      if (reply?.status === "success") {
        dialog.close();
        if (reply.message) notify(reply.message);
      } else {
        if (reply?.message)
          notify(reply.message, {
            error: reply.status !== "unknown",
            kind: reply.status === "unknown" ? "notice" : undefined,
          });
        else
          notify(l("Результат не подтверждён", "Result not confirmed"), {
            kind: "notice",
          });
        $("actionConfirmRun").textContent = reply?.retryLabel ?? task.action;
      }
    } catch (e) {
      notify(
        e?.publicMessage ??
          e?.message ??
          l("Не удалось выполнить действие", "Action failed"),
        { error: true },
      );
    } finally {
      task.busy = false;
      confirmBusy(false);
      if (dialog.open) $("actionConfirmRun").focus();
    }
  };
  dialog.onclose = () => {
    const previous = confirmation?.trigger;
    confirmation = null;
    if (previous?.isConnected) previous.focus({ preventScroll: true });
    else if (previous?.id) $(previous.id)?.focus({ preventScroll: true });
  };
}

// Restore focus when replacing a small view's dynamic markup. Don't move it on background renders.
export function restoreFocus(scope) {
  const previous = document.activeElement;
  if (!previous || !scope?.contains(previous)) return () => {};
  const id = previous.id,
    key =
      previous.getAttribute("data-source") ??
      previous.getAttribute("data-module-action");
  const attr = previous.hasAttribute("data-source")
    ? "data-source"
    : "data-module-action";
  const start = previous.selectionStart,
    end = previous.selectionEnd;
  return () => {
    if (previous.isConnected) return;
    const next =
      (id ? $(id) : null) ??
      (key !== null
        ? [...scope.querySelectorAll(`[${attr}]`)].find(
            (e) => e.getAttribute(attr) === key,
          )
        : null);
    if (next && !next.disabled && !next.closest("[hidden]")) {
      next.focus({ preventScroll: true });
      if (start != null && typeof next.setSelectionRange === "function")
        next.setSelectionRange(start, end);
    }
  };
}

const failures = new Map();
export function reportRead(key, error, refresh) {
  if (error) failures.set(key, refresh);
  else failures.delete(key);
  renderConnection();
}
export function renderConnection() {
  const badge = $("connectionWarning");
  if (!badge) return;
  const offline = navigator.onLine === false;
  badge.hidden = !offline && !failures.size;
  const message = offline
    ? l("Нет соединения", "Offline")
    : l("Данные могут быть устаревшими", "Data may be stale");
  if (badge.textContent !== message) badge.textContent = message;
  badge.title = offline
    ? l("Проверьте подключение к сети", "Check your network connection")
    : l(
        "Не удалось получить часть актуальных данных FWRouter",
        "Some FWRouter data could not be refreshed",
      );
}
export function setupRecovery() {
  let refreshing = false;
  async function retry() {
    if (
      refreshing ||
      document.visibilityState === "hidden" ||
      navigator.onLine === false
    )
      return;
    refreshing = true;
    try {
      await Promise.allSettled(
        [...failures.values()]
          .filter((f) => typeof f === "function")
          .map((f) => Promise.resolve().then(f)),
      );
    } finally {
      refreshing = false;
      renderConnection();
    }
  }
  window.addEventListener("offline", renderConnection);
  window.addEventListener("online", () => {
    renderConnection();
    retry();
  });
  setInterval(retry, 30000);
  renderConnection();
}
