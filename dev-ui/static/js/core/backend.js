// The host may supply its existing API bridge before app.js loads.
import { tr } from "./i18n.js";
// The production secondary entry fails closed if its adapter did not load.
export const api =
  window.FWRouterBackend ??
  (document.documentElement.dataset.readOnly === "true"
    ? Object.freeze({ readOnly: true, unavailable: true })
    : undefined);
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

// Local sorting/pagination must never silently treat a partial response as a full snapshot.
export function requireComplete(snapshot) {
  if (snapshot?.complete === false)
    throw new Error(
      tr(
        "Backend вернул только часть записей. Для полной сортировки нужен полный снимок или серверная сортировка.",
        "The backend returned a partial result. Complete sorting requires a full snapshot or server-side sorting.",
      ),
    );
  return snapshot;
}
