import { tr as l } from "./i18n.js";
import { state } from "./state.js";
import { dateLocale } from "../locales/index.js";
import { esc } from "./dom.js";
export const na = () => l("Нет данных", "No data"),
  absent = () => l("Backend API не подключён", "Backend API is not connected");
export const stamp = (value) => {
  if (typeof value !== "string" || !value.trim()) return na();
  const d = new Date(value);
  return Number.isFinite(+d)
    ? d.toLocaleString(dateLocale(state.locale), {
        dateStyle: "short",
        timeStyle: "medium",
      })
    : na();
};
export const text = (v) =>
  typeof v === "string" && v.trim() ? esc(v) : esc(na());
export const number = (v) =>
  Number.isInteger(v) && v >= 0 ? String(v) : esc(na());

export function formatBytes(n) {
  if (typeof n !== "number" || !Number.isFinite(n) || n < 0) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i++;
  }
  const label = new Intl.NumberFormat(state.locale, {
    maximumFractionDigits: 1,
  }).format(n);
  return `${label} ${units[i]}`;
}
