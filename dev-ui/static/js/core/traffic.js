import { tr as l } from "./i18n.js";
import { api, has, isObj } from "./backend.js";
import { reportRead } from "./interaction.js";
import { notify } from "./activity.js";
import { $, esc } from "./dom.js";
import { formatBytes, na, number, stamp } from "./format.js";
import {
  drawPeriod,
  weekOptions,
  weekLabel,
  granularity,
  validateReport,
  rangeLabel,
  metrics,
  chart,
  empty,
  ranking,
  routes,
  showCount,
} from "./traffic-report.js";

let snapshot = null,
  weeks = 1,
  busy = false,
  failed = false,
  monthlySnapshot = null,
  monthlyBusy = false,
  monthlyFailed = false;
const available = () => has("getTrafficReport");
const monthlyAvailable = () => has("getMonthlyTraffic");
const panel = (id, title, body) =>
  `<section class="card report-panel" id="${id}"><h3>${title}</h3>${body}</section>`;
export function renderTraffic() {
  drawPeriod({
    prefix: "traffic",
    weeks,
    pending: busy,
    available: available(),
  });
  const status = $("trafficStatus"),
    body = $("trafficMetrics");
  status.textContent = !available()
    ? l(
        "Статистика за выбранный период недоступна: API отчётов не подключён.",
        "Period statistics are unavailable: the reporting API is not connected.",
      )
    : failed
      ? snapshot
        ? l(
            "Последний подтверждённый снимок · данные могут быть устаревшими",
            "Last confirmed snapshot · data may be stale",
          )
        : l(
            "Не удалось загрузить статистику. Повторите обновление.",
            "Could not load statistics. Try refreshing.",
          )
      : !snapshot && busy
        ? l("Загрузка статистики…", "Loading statistics…")
        : "";
  $("trafficRange").textContent = snapshot
    ? `${weekLabel(weeks)} · ${rangeLabel(snapshot)}`
    : "";
  if (!snapshot) {
    body.innerHTML = "";
    renderMonthlyTraffic();
    return;
  }
  if (snapshot.empty === true) {
    body.innerHTML = panel(
      "trafficEmpty",
      l("Нет данных за период", "No data for this period"),
      empty(
        l(
          "FWRouter не зафиксировал статистику в этом интервале.",
          "FWRouter recorded no statistics in this interval.",
        ),
      ),
    );
    renderMonthlyTraffic();
    return;
  }
  const isOpen = body.querySelector("#trafficChart details")?.open;
  body.innerHTML =
    panel(
      "trafficTotals",
      l("Итоги периода", "Period totals"),
      metrics(snapshot.totals, [
        [
          l("Активные клиенты", "Active clients"),
          showCount(snapshot.activeClients),
        ],
      ]),
    ) +
    panel(
      "trafficChart",
      l("Динамика трафика", "Traffic over time"),
      chart(snapshot),
    ) +
    `<div class="report-pair">${panel("trafficDevices", l("Топ устройств", "Top devices"), ranking(snapshot.devices))}${panel("trafficCategories", l("Трафик по категориям", "Traffic by category"), ranking(snapshot.categories))}</div>` +
    (snapshot.routes
      ? panel(
          "trafficRoutes",
          l("Маршруты Direct / VPN", "Direct / VPN routes"),
          `<div class="traffic-metrics">${routes(snapshot.routes)}</div>`,
        )
      : "");
  const details = body.querySelector("#trafficChart details");
  if (details) details.open = !!isOpen;
  renderMonthlyTraffic();
}

const monthlyBytes = (value) =>
  Number.isSafeInteger(value) && value >= 0 ? formatBytes(value) : na();
function renderMonthlyTraffic() {
  const panel = $("monthlyTrafficPanel");
  panel.hidden = !monthlyAvailable();
  if (!monthlyAvailable()) return;
  const status = $("monthlyTrafficStatus"),
    table = $("monthlyTrafficTable"),
    refresh = $("monthlyTrafficRefresh");
  refresh.setAttribute(
    "aria-label",
    l("Обновить месячную статистику", "Refresh monthly traffic"),
  );
  refresh.disabled = monthlyBusy;
  refresh.setAttribute("aria-busy", String(monthlyBusy));
  if (!monthlySnapshot) {
    status.textContent = monthlyBusy
      ? l("Загрузка месячных данных…", "Loading monthly data…")
      : monthlyFailed
        ? l("Не удалось загрузить месячные данные.", "Monthly data could not be loaded.")
        : l("Месячные данные ещё не загружены.", "Monthly data has not been loaded yet.");
    table.replaceChildren();
    return;
  }
  const { items, complete, retentionMonths, lastCollectedAt, signalAuthority } = monthlySnapshot;
  status.textContent = [
    l("Календарная агрегация", "Calendar-month aggregation"),
    Number.isInteger(retentionMonths) && retentionMonths > 0
      ? l(`Хранение до ${retentionMonths} мес.`, `Up to ${retentionMonths} months retained`)
      : "",
    lastCollectedAt ? l(`Последний сбор: ${stamp(lastCollectedAt)}`, `Last collection: ${stamp(lastCollectedAt)}`) : "",
    signalAuthority ? l(`Источник: ${signalAuthority}`, `Source: ${signalAuthority}`) : "",
    complete === false ? l("Показана только часть строк.", "Only part of the rows is shown.") : "",
    monthlyFailed ? l(" · не удалось обновить; показан предыдущий снимок", " · refresh failed; showing previous snapshot") : "",
  ].filter(Boolean).join(" · ");
  if (!items.length) {
    table.innerHTML = `<p class="note">${esc(l("За сохранённые месяцы нет записей трафика.", "No traffic records are available for retained months."))}</p>`;
    return;
  }
  const labels = {
    month: l("Месяц", "Month"),
    subject: l("Устройство", "Device"),
    direct: l("Direct", "Direct"),
    vpn: l("VPN", "VPN"),
    blocked: l("Заблокировано", "Blocked"),
    rx: l("Вход", "RX"),
    tx: l("Выход", "TX"),
    total: l("Итого", "Total"),
    updated: l("Обновлено", "Updated"),
  };
  const cell = (item, prefix, totalKey) =>
    `<td><strong>${esc(monthlyBytes(item[totalKey]))}</strong><small>${labels.rx}: ${esc(monthlyBytes(item[`${prefix}_rx_bytes`]))} · ${labels.tx}: ${esc(monthlyBytes(item[`${prefix}_tx_bytes`]))}</small></td>`;
  table.innerHTML = `<table class="device-table monthly-traffic-table"><thead><tr><th>${labels.month}</th><th>${labels.subject}</th><th>${labels.direct} · ${labels.total}</th><th>${labels.vpn} · ${labels.total}</th><th>${labels.blocked} · ${labels.total}</th><th>${labels.updated}</th></tr></thead><tbody>${items.map((item) => `<tr><td class="mono">${esc(item.period_month)}</td><td>${esc(item.subjectName || l("Нет отображаемого имени", "No display name available"))}</td>${cell(item, "direct", "total_direct_bytes")}${cell(item, "vpn", "total_vpn_bytes")}${cell(item, "blocked", "total_blocked_bytes")}<td class="mono">${esc(stamp(item.updated_at))}</td></tr>`).join("")}</tbody></table>`;
}

async function loadMonthlyTraffic({ manual = false } = {}) {
  if (!monthlyAvailable() || monthlyBusy) return;
  monthlyBusy = true;
  monthlyFailed = false;
  renderMonthlyTraffic();
  try {
    const data = await api.getMonthlyTraffic();
    if (
      !isObj(data) ||
      !Array.isArray(data.items) ||
      ![true, false].includes(data.complete) ||
      data.aggregation !== "subject-calendar-month" ||
      data.items.some(
        (item) =>
          !isObj(item) ||
          typeof item.period_month !== "string" ||
          !/^\d{4}-(0[1-9]|1[0-2])$/.test(item.period_month) ||
          typeof item.subject_id !== "string" ||
          [
            "direct_rx_bytes", "direct_tx_bytes", "vpn_rx_bytes", "vpn_tx_bytes",
            "blocked_rx_bytes", "blocked_tx_bytes", "total_direct_bytes",
            "total_vpn_bytes", "total_blocked_bytes",
          ].some((key) => item[key] != null && (!Number.isSafeInteger(item[key]) || item[key] < 0)),
      )
    )
      throw new Error(l("Ответ месячной статистики неполон или некорректен.", "Monthly traffic response is incomplete or invalid."));
    monthlySnapshot = data;
    monthlyFailed = false;
    reportRead("traffic-monthly", null);
    if (manual) notify(l("Месячные данные обновлены", "Monthly data refreshed"));
    return true;
  } catch (error) {
    monthlyFailed = true;
    reportRead("traffic-monthly", error, () => loadMonthlyTraffic());
    if (manual) notify(l("Не удалось обновить месячные данные", "Monthly data could not be refreshed"), { kind: "error" });
    return false;
  } finally {
    monthlyBusy = false;
    renderMonthlyTraffic();
  }
}
async function loadReport(requested = weeks, { manual = false } = {}) {
  if (!available() || busy || !weekOptions.includes(requested)) return;
  busy = true;
  // Keep the confirmed range, values, and graph visible while a new interval is requested.
  drawPeriod({ prefix: "traffic", weeks, pending: true, available: true });
  if (!snapshot) renderTraffic();
  try {
    const result = validateReport(
      await api.getTrafficReport({
        weeks: requested,
        granularity: granularity(requested),
      }),
      requested,
    );
    snapshot = result;
    weeks = requested;
    failed = false;
    reportRead("traffic-report", null);
    if (manual) notify(l("Статистика обновлена", "Statistics refreshed"));
    return true;
  } catch {
    failed = true;
    reportRead("traffic-report", true, () => loadReport(weeks));
    if (manual)
      notify(
        l("Не удалось обновить статистику", "Could not refresh statistics"),
        { kind: "error" },
      );
    return false;
  } finally {
    busy = false;
    renderTraffic();
  }
}
export function enterTraffic() {
  if (!snapshot || failed) loadReport(weeks);
  if (!monthlySnapshot || monthlyFailed) loadMonthlyTraffic();
}
export function setupTraffic() {
  $("trafficPeriod").onchange = (e) => {
    const next = Number(e.target.value);
    if (next !== weeks) loadReport(next, { manual: true });
  };
  $("trafficRefresh").onclick = () => loadReport(weeks, { manual: true });
  $("monthlyTrafficRefresh").onclick = () => loadMonthlyTraffic({ manual: true });
}
