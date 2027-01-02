import { defaultLocale, supported } from "../locales/index.js";

const storageKey = "fwrouter-demo";
const readOnly = document.documentElement.dataset.readOnly === "true";
export const state = {
  locale: defaultLocale,
  mode: readOnly ? null : "SELECTIVE",
  server: 0,
  serverSelectionMode: null,
  demoServerPrefs: {},
  fallback: readOnly ? null : "DIRECT",
  routes: {},
  auto: {},
  devices: {},
  proxies: [],
};
try {
  const saved = JSON.parse(localStorage.getItem(storageKey)) || {};
  if (!readOnly) Object.assign(state, saved);
  state.locale = supported(saved.locale) ? saved.locale : defaultLocale;
} catch {
  /* Storage may be unavailable in an embedded preview. */
}
// Remove legacy demo URL fields; subscriptions now live only in the backend.
if (!readOnly && Object.hasOwn(state, "subscriptions")) {
  delete state.subscriptions;
  save();
}
export function save() {
  if (readOnly) return;
  try {
    localStorage.setItem(storageKey, JSON.stringify(state));
  } catch {
    /* Continue in memory. */
  }
}
