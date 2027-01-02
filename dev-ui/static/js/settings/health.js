import { notify } from "../core/activity.js";
import { reportRead, showPending } from "../core/interaction.js";
import { $, esc } from "../core/dom.js";
import { formatMessage, tr as l } from "../core/i18n.js";
import {
  api, has, isObj, invalid, errorText, readOnly, observationWindow, observationTime,
  redrawOnExpiry,
} from "../core/backend.js";
import { na, absent, stamp, text, number } from "../core/format.js";
import { label, badgeOf, detail, updateDetails } from "./components.js";
let expiryTimer;
let health = null,
  healthBusy = false,
  healthError = "",
  stale = false,
  healthDenied = false,
  healthLoaded = false;
const healthKeys = {
  database: ["База данных", "Database"],
  routing: ["Маршрутизация", "Routing"],
  vpn: readOnly ? ["Состояние Mihomo", "Mihomo runtime"] : ["VPN", "VPN"],
  clients: readOnly ? ["Служба Xray", "Xray runtime"] : ["Клиенты и источники", "Clients and sources"],
  integrations: ["Внешние интеграции", "External integrations"],
  vpnWatchdog: ["Автоконтроль VPN", "VPN watchdog"],
};
const healthStates = {
  ok: ["Работает", "Operational", "green"],
  degraded: ["Частично нарушено", "Degraded", "warn"],
  failed: ["Не работает", "Down", "error"],
  unknown: ["Неизвестно", "Unknown", "neutral"],
  stale: ["Устаревшие данные", "Stale data", "warn"],
};
function issueList(items) {
  return Array.isArray(items) && items.length
    ? `<ul class="reason-list">${items.map((o) => `<li><div class="split"><strong>${text(o?.name)}</strong>${o?.severity === "error" ? `<span class="badge error">${l("Ошибка", "Error")}</span>` : o?.severity === "warning" ? `<span class="badge warn">${l("Предупреждение", "Warning")}</span>` : ""}</div><p class="note">${text(o?.reason)}</p>${o?.result ? `<p class="note">${text(o.result)}</p>` : ""}</li>`).join("")}</ul>`
    : `<p class="note">${l("Детали не переданы.", "No details reported.")}</p>`;
}
export function checkState(c, now = Date.now(), failedRead = false) {
  if (!readOnly && failedRead && c) return "stale";
  if (!isObj(c) || typeof c.state !== "string" || !Object.hasOwn(healthStates, c.state))
    return "unknown";
  if (readOnly)
    return !failedRead && c.state !== "stale" && observationWindow(c, now) === "current"
      ? c.state : "unknown";
  if (c.state === "unknown" || c.state === "stale") return c.state;
  if (
    typeof c.checkedAt !== "string" ||
    !Number.isFinite(Date.parse(c.checkedAt))
  )
    return "unknown";
  if (
    typeof c.freshUntil === "string" &&
    Date.parse(c.freshUntil) <= now
  )
    return "stale";
  return c.state;
}
export function renderHealth() {
  const components = health?.components ?? {};
  if (readOnly) {
    clearTimeout(expiryTimer);
    expiryTimer = stale || healthDenied
      ? undefined
      : redrawOnExpiry(Object.values(components), renderHealth);
  }
  const now = Date.now();
  const current = Object.keys(healthKeys).map((k) =>
    checkState(components[k], now, stale),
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
  if (readOnly && health)
    $("healthSummary").textContent += l(
      ". Показан снимок. «Обновить данные» перечитает его без запуска диагностики.",
      ". Snapshot shown. “Refresh data” reloads it without running diagnostics.",
    );
  if (!readOnly) {
    $("runDiagnostics").disabled = healthBusy || !has("runHealthCheck");
    $("runDiagnostics").title = !has("runHealthCheck")
      ? l("Проверка требует подключения API.", "The check requires an API connection.")
      : "";
    showPending($("runDiagnostics"), healthBusy);
  }
  $("healthProgress").textContent = healthDenied
    ? l("Сведения о состоянии недоступны.", "Health data unavailable.")
    : healthError
      ? (readOnly ? l("Не удалось получить данные.", "Could not obtain data.")
          : l("Не удалось получить данные: ", "Could not obtain data: ") + healthError) +
        (stale ? l(" · устаревшие данные", " · stale data") : "")
      : readOnly && healthBusy ? l("Чтение снимка…", "Reading snapshot…") : "";
  updateDetails(
    $("healthComponents"),
    Object.entries(healthKeys)
      .map(([k, name], i) => {
        const c = components[k];
        const caption = [
          `${l("Проверка", "Checked")}: ${!readOnly || observationTime(c?.checkedAt) <= now ? stamp(c?.checkedAt) : na()}`,
          `${l("Проблемы", "Issues")}: ${number(c?.issueCount)}`,
        ];
        if (Number.isInteger(c?.warningCount) && c.warningCount >= 0)
          caption.push(`${l("Предупреждения", "Warnings")}: ${c.warningCount}`);
        if (readOnly && current[i] === "unknown") {
          if (stale) caption.push(l("Обновить данные не удалось", "Refresh failed"));
          else if (c?.state === "stale" || observationWindow(c, now) === "expired")
            caption.push(label(healthStates.stale));
          else if (c) caption.push(l("Актуальность не подтверждена", "Freshness unconfirmed"));
          if (k === "database" && c?.summary)
            caption.push(l("В кэше: ", "Cached: ") + esc(c.summary));
          else if (["ok", "degraded", "failed"].includes(c?.state)) {
            const source = k === "vpn" ? "Mihomo" : k === "clients" ? "Xray" : null;
            const prefix = source
              ? formatMessage("cachedSource", { source })
              : l("В кэше: ", "Cached: ");
            caption.push(prefix + label(healthStates[c.state]));
          }
        } else if (c?.summary) caption.push(esc(c.summary));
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
  if (!readOnly || !stale) healthError = "";

  renderHealth();
  try {
    const data = await api[method]();
    if (!isObj(data?.components)) throw invalid();
    health = data;
    healthError = "";
    healthLoaded = true;
    healthDenied = false;
    stale = false;
    reportRead("health", null, loadHealth);
    if (run)
      notify(
        l("Результаты диагностики получены", "Diagnostic results received"),
      );
    return true;
  } catch (e) {
    if (readOnly && (e?.status === 401 || e?.status === 403)) {
      health = null;
      healthLoaded = false;
      healthDenied = true;
    }
    // A failed manual refresh must not re-enable background reads after denial.
    healthError = healthDenied ? "" : errorText(e);
    stale = !!health;
    reportRead("health", e, !healthDenied && has("getHealth") ? loadHealth : null);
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
  if (!healthLoaded && !healthDenied) loadHealth();
}
export function setupHealth(isVisible) {
  if (readOnly) {
    $("runDiagnostics").hidden = true;
    $("runDiagnostics").disabled = true;
    return;
  }
  $("runDiagnostics").onclick = () => loadHealth(true);
  // Recompute expiry even when the tab remains visible.
  setInterval(() => {
    if (isVisible() && health && !healthBusy) renderHealth();
  }, 30000);
}
