import { notify } from "../core/activity.js";
import { reportRead, showPending } from "../core/interaction.js";
import { $, esc } from "../core/dom.js";
import { tr as l } from "../core/i18n.js";
import { api, has, isObj, invalid, errorText } from "../core/backend.js";
import { na, absent, stamp, text, number } from "../core/format.js";
import { label, badgeOf, detail, updateDetails } from "./components.js";
let health = null,
  healthBusy = false,
  healthError = "",
  stale = false,
  healthLoaded = false;
const healthKeys = {
  database: ["База данных", "Database"],
  routing: ["Маршрутизация", "Routing"],
  vpn: ["VPN", "VPN"],
  clients: ["Клиенты и источники", "Clients and sources"],
  integrations: ["Внешние интеграции", "External integrations"],
  vpnWatchdog: ["Автоконтроль VPN", "VPN watchdog"],
};
const healthStates = {
  ok: ["Работает", "Operational", "green"],
  degraded: ["Частично нарушено", "Degraded", "warn"],
  failed: ["Не работает", "Down", "error"],
  unknown: ["Нет данных", "No data", "neutral"],
  stale: ["Устаревшие данные", "Stale data", "warn"],
};
function issueList(items) {
  return Array.isArray(items) && items.length
    ? `<ul class="reason-list">${items.map((o) => `<li><div class="split"><strong>${text(o?.name)}</strong>${o?.severity === "error" ? `<span class="badge error">${l("Ошибка", "Error")}</span>` : o?.severity === "warning" ? `<span class="badge warn">${l("Предупреждение", "Warning")}</span>` : ""}</div><p class="note">${text(o?.reason)}</p>${o?.result ? `<p class="note">${text(o.result)}</p>` : ""}</li>`).join("")}</ul>`
    : `<p class="note">${l("Детали не переданы.", "No details reported.")}</p>`;
}
function checkState(c) {
  if (!isObj(c)) return "unknown";
  if (c.state === "unknown" || c.state === "stale") return c.state;
  if (
    typeof c.checkedAt !== "string" ||
    !Number.isFinite(Date.parse(c.checkedAt))
  )
    return "unknown";
  if (
    typeof c.freshUntil === "string" &&
    Date.parse(c.freshUntil) <= Date.now()
  )
    return "stale";
  return Object.hasOwn(healthStates, c.state) ? c.state : "unknown";
}
export function renderHealth() {
  const components = health?.components ?? {};
  const current = Object.keys(healthKeys).map((k) =>
    stale && components[k] ? "stale" : checkState(components[k]),
  );
  const overall =
    ["failed", "degraded", "stale", "unknown"].find((k) =>
      current.includes(k),
    ) || "ok";
  $("healthTitle").textContent = label(healthStates[overall]);
  $("healthSummary").textContent =
    !has("getHealth") && !has("runHealthCheck")
      ? absent()
      : `${l("Компонентов с актуальным состоянием", "Components with current status")}: ${current.filter((x) => ["ok", "degraded", "failed"].includes(x)).length} / ${current.length}`;
  $("runDiagnostics").disabled = healthBusy || !has("runHealthCheck");
  $("runDiagnostics").title = !has("runHealthCheck")
    ? l(
        "Проверка требует подключения API.",
        "The check requires an API connection.",
      )
    : "";
  showPending($("runDiagnostics"), healthBusy);
  $("healthProgress").textContent = healthError
    ? l("Не удалось получить данные: ", "Could not obtain data: ") +
      healthError +
      (stale ? l(" · устаревшие данные", " · stale data") : "")
    : "";
  updateDetails(
    $("healthComponents"),
    Object.entries(healthKeys)
      .map(([k, name], i) => {
        const c = components[k];
        const caption = [
          `${l("Проверка", "Checked")}: ${stamp(c?.checkedAt)}`,
          `${l("Проблемы", "Issues")}: ${number(c?.issueCount)}`,
        ];
        if (Number.isInteger(c?.warningCount) && c.warningCount >= 0)
          caption.push(`${l("Предупреждения", "Warnings")}: ${c.warningCount}`);
        if (c?.summary) caption.push(esc(c.summary));
        return detail(
          k,
          label(name),
          caption.join(" · "),
          badgeOf(healthStates, current[i]),
          issueList(c?.issues) +
            (c?.result ? `<p class="note">${text(c.result)}</p>` : ""),
        );
      })
      .join(""),
  );
  $("healthTechnical").textContent =
    health?.technical == null
      ? na()
      : typeof health.technical === "string"
        ? health.technical
        : JSON.stringify(health.technical, null, 2);
}
export async function loadHealth(run = false) {
  const method = run ? "runHealthCheck" : "getHealth";
  if (!has(method) || healthBusy) return;
  healthBusy = true;
  healthError = "";

  renderHealth();
  try {
    const data = await api[method]();
    if (!isObj(data?.components)) throw invalid();
    health = data;
    healthLoaded = true;
    stale = false;
    reportRead("health", null, loadHealth);
    if (run)
      notify(
        l("Результаты диагностики получены", "Diagnostic results received"),
      );
    return true;
  } catch (e) {
    healthError = errorText(e);
    stale = !!health;
    reportRead("health", e, has("getHealth") ? loadHealth : null);
    if (run)
      notify(
        l(
          "Новый результат диагностики не подтверждён: ",
          "New diagnostic result not confirmed: ",
        ) + healthError,
        { kind: "notice" },
      );
    return false;
  } finally {
    healthBusy = false;
    renderHealth();
  }
}
export function loadInitialHealth() {
  if (!healthLoaded) loadHealth();
}
export function setupHealth(isVisible) {
  $("runDiagnostics").onclick = () => loadHealth(true);
  // Recompute expiry even when the tab remains visible.
  setInterval(() => {
    if (isVisible() && health && !healthBusy) renderHealth();
  }, 30000);
}
