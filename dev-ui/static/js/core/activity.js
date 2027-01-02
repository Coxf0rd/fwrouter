import { $ } from "./dom.js";
import { t } from "./i18n.js";
import { state } from "./state.js";
import { dateLocale } from "../locales/index.js";
let updated = document.documentElement.dataset.readOnly === "true" ? null : new Date();
const activity = new EventTarget();
const time = () =>
  updated.toLocaleTimeString(dateLocale(state.locale), {
    hour12: false,
  });
export const subscribeToActivity = (listener) =>
  activity.addEventListener("entry", (event) => listener(event.detail));
export function renderUpdated() {
  $("updatedAt").textContent = updated ? t("updated") + " " + time() : "";
}
export function touch(key, category) {
  updated = new Date();
  renderUpdated();
  if (category)
    activity.dispatchEvent(
      new CustomEvent("entry", {
        detail: [time(), category, "info", t(key, "ru"), t(key, "en")],
      }),
    );
}
const notices = [];
const recentlyShown = new Map();
export function raiseToasts() {
  const host = $("toast");
  if (typeof host.hidePopover === "function" && host.matches(":popover-open"))
    host.hidePopover();
  renderStack();
}
function renderStack() {
  const host = $("toast");
  if (!notices.length) {
    if (typeof host.hidePopover === "function" && host.matches(":popover-open"))
      host.hidePopover();
    host.classList.remove("toast-open");
    return;
  }
  if (typeof host.showPopover === "function" && !host.matches(":popover-open"))
    host.showPopover();
  host.classList.add("toast-open");
}
export function notify(
  message,
  { error = false, kind = error ? "error" : "success" } = {},
) {
  const msg = String(message ?? "").trim();
  if (!msg) return;
  const now = Date.now(),
    key = kind + ":" + msg;
  for (const [k, time] of recentlyShown)
    if (now - time > 7000) recentlyShown.delete(k);
  if (recentlyShown.has(key)) {
    if (notices.some((n) => n.textContent === msg)) raiseToasts();
    return;
  }
  recentlyShown.set(key, now);
  const host = $("toast"),
    node = document.createElement("div");
  node.className = "toast toast-" + kind;
  node.textContent = msg;
  notices.push(node);
  raiseToasts();
  host.append(node);
  if (notices.length > 4) notices.shift().remove();
  renderStack();
  setTimeout(
    () => {
      const i = notices.indexOf(node);
      if (i !== -1) notices.splice(i, 1);
      node.remove();
      renderStack();
    },
    kind === "success" ? 3000 : 4800,
  );
}
export function announce(key, detail = "") {
  notify(t(key) + (detail ? " " + detail : ""));
}
