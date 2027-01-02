// The host may supply its existing API bridge before app.js loads.
import { tr } from "./i18n.js";
import { reportRead } from "./interaction.js";
// The entry point, not the bridge, determines whether this page can write.
const readers = [
  "getServerInventory", "getInventory", "getSubscriptions", "getModules",
  "getEvents", "getHealth", "getRules", "getClientDetails", "getMonthlyTraffic",
];
function pageApi() {
  if (document.documentElement.dataset.readOnly !== "true")
    return window.FWRouterBackend;
  const unavailable = Object.freeze({ readOnly: true, unavailable: true });
  try {
    const bridge = window.FWRouterBackend;
    if (bridge?.readOnly !== true || bridge.unavailable) return unavailable;
    const result = { readOnly: true };
    for (const key of readers) {
      const reader = bridge[key];
      if (typeof reader !== "function") return unavailable;
      result[key] = reader.bind(bridge);
    }
    if (typeof bridge.getMeasuredTraffic === "function")
      result.getMeasuredTraffic = bridge.getMeasuredTraffic.bind(bridge);
    // Older read-only bridges can still serve the rest of the dashboard.
    if (typeof bridge.getClientTraffic === "function")
      result.getClientTraffic = bridge.getClientTraffic.bind(bridge);
    if (typeof bridge.getDomainTraffic === "function")
      result.getDomainTraffic = bridge.getDomainTraffic.bind(bridge);
    return Object.freeze(result);
  } catch {
    return unavailable;
  }
}
export const api = pageApi();
export const readOnly = api?.readOnly === true;
export const has = (k) => typeof api?.[k] === "function";
export const errorText = (e) =>
  e instanceof Error ? e.message : String(e ?? "");
export const invalid = () =>
  new Error(
    tr(
      "Backend вернул неполный или некорректный ответ.",
      "Backend returned an incomplete or invalid response.",
    ),
  );
export const isObj = (o) => !!o && typeof o === "object" && !Array.isArray(o);

// Only an accepted response can lift a denial. Client cards handle online
// recovery themselves and do not register a global retry.
const deniedReads = new Set();
export const readDenied = (key) => deniedReads.has(key);
export function recordRead(key, error, retry) {
  if (error === null) deniedReads.delete(key);
  else if (readOnly && (error?.status === 401 || error?.status === 403))
    deniedReads.add(key);
  const denied = readDenied(key);
  if (retry) reportRead(key, error, denied ? null : retry);
  return denied;
}

// Local sorting/pagination must never silently treat a partial response as a full snapshot.
export function requireComplete(snapshot, explicit = false) {
  if (snapshot?.complete === false)
    throw new Error(
      tr(
        "Backend вернул только часть записей. Для полной сортировки нужен полный снимок или серверная сортировка.",
        "The backend returned a partial result. Complete sorting requires a full snapshot or server-side sorting.",
      ),
    );
  if ((explicit || Object.hasOwn(snapshot ?? {}, "complete")) &&
      snapshot?.complete !== true)
    throw invalid();
  return snapshot;
}

// Require an unambiguous time zone. Date.parse alone normalizes some
// invalid calendar dates (for example 30 February) into the next month.
export function observationTime(value) {
  if (typeof value !== "string" ||
      !/^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value))
    return NaN;
  const instant = Date.parse(value);
  const day = value.slice(0, 10);
  return Number.isFinite(instant) && new Date(day).toISOString().startsWith(day)
    ? instant
    : NaN;
}

export function observationWindow(check, now = Date.now()) {
  const at = observationTime(check?.checkedAt), until = observationTime(check?.freshUntil);
  if (!(at <= now && at < until)) return "unknown";
  return now < until ? "current" : "expired";
}

// Only redraw at a server-supplied boundary. No probing or inferred local TTL.
export function redrawOnExpiry(checks, render) {
  const now = Date.now();
  let next = Infinity;
  for (const check of checks)
    if (observationWindow(check, now) === "current")
      next = Math.min(next, observationTime(check.freshUntil));
  if (Number.isFinite(next))
    return setTimeout(render, Math.min(next - now, 2147483647));
}
