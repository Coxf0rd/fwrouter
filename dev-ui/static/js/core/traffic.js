import { formatMessage, t, tr as l } from "./i18n.js";
import { api, has, isObj, observationTime, readOnly, recordRead, readDenied } from "./backend.js";
import { reportRead } from "./interaction.js";
import { notify } from "./activity.js";
import { $, esc } from "./dom.js";
import { formatBytes, na, number, stamp } from "./format.js";
import { loadCurrentClientRow } from "../inventory.js";
import { openClientDetails } from "../settings/client-details.js";
import {
  drawPeriod,
  dnsReport,
  domainLabel,
  byteText,
  weekOptions,
  weekLabel,
  granularity,
  validateReport,
  validateMeasuredPeriod,
  renderMeasuredRange,
  measuredSummary,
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
const measuredAvailable = () => readOnly && has("getMeasuredTraffic") && !!$("trafficMeasuredControls");
let customRange = null;
let reportRevision = 0;
const available = () => measuredAvailable() || has("getTrafficReport");
const monthlyAvailable = () => has("getMonthlyTraffic");
const panel = (id, title, body) =>
  `<section class="card report-panel" id="${id}"><h3>${title}</h3>${body}</section>`;
export function renderTraffic() {
  renderDomains();
  const controls = $("trafficMeasuredControls");
  if (controls) controls.hidden = !measuredAvailable();
  if (measuredAvailable()) {
    $("trafficPeriodControls").hidden = true;
    renderMeasuredRange("traffic", customRange || { weeks }, busy,
      (range) => loadReport(range.weeks || weeks, { manual: true, range }));
  } else {
    drawPeriod({ prefix: "traffic", weeks, pending: busy, available: available() });
  }
  const status = $("trafficStatus"),
    body = $("trafficMetrics");
  status.textContent = !available()
    ? readOnly
      ? monthlyAvailable() ? "" : l("Источник данных недоступен", "Data source unavailable")
      : l(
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
    ? `${snapshot.measuredPeriod && customRange ? "" : weekLabel(weeks) + " · "}${rangeLabel(snapshot)}`
    : "";
  if (!snapshot) {
    body.innerHTML = "";
    renderMonthlyTraffic();
    return;
  }
  if (measuredAvailable()) {
    const detailsOpen = body.querySelector("details")?.open;
    body.innerHTML = panel("trafficTotals", t("trafficWan"), measuredSummary(snapshot)) +
      panel("trafficChart", t("trafficChartTitle"), chart(snapshot));
    const details = body.querySelector("details");
    if (details) details.open = !!detailsOpen;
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
      t("trafficChartTitle"),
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

const validMonthlyBytes = (value) => Number.isSafeInteger(value) && value >= 0;
export const monthlyBytes = (value) => validMonthlyBytes(value) ? formatBytes(value) : na();
function monthlyTotal(total, rx, tx) {
  // A measure for only one direction never becomes a total.
  if (total != null) return total;
  if (!validMonthlyBytes(rx) || !validMonthlyBytes(tx)) return null;
  const sum = rx + tx;
  return validMonthlyBytes(sum) ? sum : null;
}
export function monthlyStamp(value) {
  if (!readOnly || Number.isFinite(observationTime(value))) return stamp(value);
  // A row timestamp may lack a zone even when the calendar period uses UTC.
  // Validate the calendar fields only, never convert a wall time to browser time.
  if (typeof value === "string" &&
      /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?$/.test(value) &&
      Number.isFinite(observationTime(value.replace(" ", "T") + "Z")))
    return value + l(" (пояс не указан)", " (zone unspecified)");
  return na();
}
export function monthlyStatus(data) {
  const { complete, lastCollectedAt, retentionMonths, signalAuthority,
    source, sampledAt, coverageStartedAt, periodTimezone, freshness } = data;
  const limit = complete === false
    ? readOnly
      ? l("Достигнут лимит выборки, возможны другие строки.", "Row limit reached. More rows may exist.")
      : l("Показана только часть строк.", "Only part of the rows is shown.")
    : "";
  if (readOnly && [source, sampledAt, coverageStartedAt, periodTimezone, freshness, data.accountingEpoch]
    .some((value) => value !== undefined)) {
    return [
      l("Источник: ", "Source: ") + (source === "fwrouter" ? "FWRouter" : source || na()),
      freshness === "stale"
        ? l("Кэш, данные могут быть устаревшими.", "Cached data may be stale.")
        : l("Актуальность не подтверждена.", "Freshness is unconfirmed."),
      sampledAt && l("Снимок (местное время): ", "Sampled (local time): ") + stamp(sampledAt),
      coverageStartedAt && l("Начало покрытия (местное время): ", "Coverage starts (local time): ") + stamp(coverageStartedAt),
      periodTimezone && l("Часовой пояс месяца: UTC", "Month time zone: UTC"),
      l("Полнота данных за месяц не подтверждена.", "Full month coverage is unconfirmed."),
      limit,
    ].filter(Boolean).join(" · ");
  }
  const signal = {
    authoritative: l("подтверждён", "authoritative"),
    best_effort: l("оценочный", "best effort"),
    unavailable: l("недоступен", "unavailable"),
  };
  return [
    readOnly
      ? l("Источник, актуальность и полнота данных по строкам не подтверждены.",
          "Row source, freshness and coverage are unconfirmed.")
      : l("Источник и актуальность строк не подтверждены.",
          "Row source and freshness are unconfirmed."),
    l("Сигнал учёта: ", "Accounting signal: ") +
      (Object.hasOwn(signal, signalAuthority) ? signal[signalAuthority] : na()),
    lastCollectedAt
      ? (readOnly
          ? l("Последний сбор в системе учёта (не дата строк): ",
              "Last accounting collection (not row time): ")
          : l("Последний сбор: ", "Last collection: ")) + monthlyStamp(lastCollectedAt)
      : "",
    Number.isSafeInteger(retentionMonths) && retentionMonths > 0
      ? formatMessage("accountingRetention", { months: retentionMonths }) : "",
    limit,
  ].filter(Boolean).join(" · ");
}

function filterMonthlyRows(items) {
  const select = $("monthlyTrafficMonth");
  const months = [...new Set(items.map((item) => item.period_month))].sort().reverse();
  const enabled = months.length >= 2;
  const month = enabled && months.includes(select.value) ? select.value : "";
  $("monthlyTrafficFilter").hidden = !enabled;
  $("monthlyTrafficMonthLabel").textContent = l("Месяц в выборке", "Month in snapshot");
  select.innerHTML = enabled
    ? `<option value="">${l("Все месяцы", "All months")}</option>` +
      months.map((m) => `<option value="${esc(m)}">${esc(m)}</option>`).join("")
    : "";
  select.value = month;
  return month ? items.filter((item) => item.period_month === month) : items;
}

function renderMonthlyTraffic() {
  const panel = $("monthlyTrafficPanel");
  panel.hidden = !monthlyAvailable();
  if (!monthlyAvailable()) return;
  const status = $("monthlyTrafficStatus"),
    table = $("monthlyTrafficTable"),
    refresh = $("monthlyTrafficRefresh");
  table.onclick = null;
  refresh.setAttribute(
    "aria-label",
    l("Обновить месячную статистику", "Refresh monthly traffic"),
  );
  refresh.disabled = monthlyBusy;
  refresh.setAttribute("aria-busy", String(monthlyBusy));
  if (monthlyBusy || !monthlySnapshot) {
    status.textContent = monthlyBusy
      ? l("Загрузка месячных данных…", "Loading monthly data…")
      : monthlyFailed
        ? l("Не удалось загрузить месячные данные.", "Monthly data could not be loaded.")
        : l("Месячные данные ещё не загружены.", "Monthly data has not been loaded yet.");
    if (readOnly) filterMonthlyRows([]);
    table.replaceChildren();
    return;
  }
  const rows = monthlySnapshot.items;
  const items = readOnly ? filterMonthlyRows(rows) : rows;
  status.textContent = monthlyStatus(monthlySnapshot);
  if (readOnly)
    status.textContent += " · " + formatMessage("rowsShown", { shown: items.length, total: rows.length });
  if (!items.length) {
    table.innerHTML = empty(l("В этой выборке нет строк.", "No rows in this snapshot."));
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
  const cell = (item, prefix) => {
    const rx = item[prefix + "_rx_bytes"];
    const tx = item[prefix + "_tx_bytes"];
    const provided = item["total_" + prefix + "_bytes"];
    const total = readOnly ? monthlyTotal(provided, rx, tx) : provided;
    return `<td><strong>${esc(monthlyBytes(total))}</strong><small>${labels.rx}: ${esc(monthlyBytes(rx))} · ${labels.tx}: ${esc(monthlyBytes(tx))}</small></td>`;
  };
  const subject = (item, index) => {
    const name = esc(item.subjectName || l("Нет отображаемого имени", "No display name available"));
    if (!readOnly) return name;
    return `${name}<small><button type="button" class="btn" data-monthly-card="${index}">${l("Текущая карточка", "Current profile")}</button></small>`;
  };
  table.innerHTML = `<table class="device-table monthly-traffic-table"><thead><tr><th>${labels.month}</th><th>${labels.subject}</th><th>${labels.direct} · ${labels.total}</th><th>${labels.vpn} · ${labels.total}</th><th>${labels.blocked} · ${labels.total}</th><th>${labels.updated}</th></tr></thead><tbody>${items.map((item, index) => `<tr><td class="mono">${esc(item.period_month)}</td><td>${subject(item, index)}</td>${cell(item, "direct")}${cell(item, "vpn")}${cell(item, "blocked")}<td class="mono">${esc(monthlyStamp(item.updated_at))}</td></tr>`).join("")}</tbody></table>`;
  if (!readOnly) return;
  status.textContent += l(
    " · Карточка показывает текущую запись. В выбранном месяце устройство могло быть другим.",
    " · Profiles show current records. The device may have been different in the selected month.",
  );
  let requested;
  table.onclick = async (event) => {
    const button = event.target.closest("[data-monthly-card]");
    if (!button || button.disabled) return;
    const item = items[button.dataset.monthlyCard];
    if (!item) return;
    requested = button;
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    const row = await loadCurrentClientRow(item.subject_id);
    button.disabled = false;
    button.removeAttribute("aria-busy");
    if (requested !== button || !button.isConnected || document.documentElement.dataset.view !== "statistics") return;
    if (row) openClientDetails(row, button, false);
    else notify(l("Текущая карточка недоступна.", "Current profile unavailable."), { kind: "notice" });
  };
}

function validMonthlyMetadata({ source, accountingEpoch, sampledAt, coverageStartedAt, periodTimezone, freshness }) {
  const sample = observationTime(sampledAt);
  const start = observationTime(coverageStartedAt);
  return (source == null || (typeof source === "string" && /^[a-z][a-z0-9_]{0,63}$/.test(source))) &&
    (accountingEpoch == null || (typeof accountingEpoch === "string" && accountingEpoch.trim() !== "")) &&
    (periodTimezone == null || periodTimezone === "UTC") &&
    (freshness === undefined || freshness === "unknown" || freshness === "stale") &&
    (sampledAt == null || Number.isFinite(sample)) &&
    (coverageStartedAt == null || Number.isFinite(start)) &&
    (sampledAt == null || coverageStartedAt == null || start <= sample);
}


export function validateMonthlyTraffic(data) {
  if (
    !isObj(data) ||
    !Array.isArray(data.items) ||
    typeof data.complete !== "boolean" ||
    data.aggregation !== "subject-calendar-month" ||
    (readOnly && !validMonthlyMetadata(data)) ||
    data.items.some(
      (item) =>
        !isObj(item) ||
        typeof item.period_month !== "string" ||
        !/^\d{4}-(0[1-9]|1[0-2])$/.test(item.period_month) ||
        typeof item.subject_id !== "string" || !item.subject_id.trim() ||
        [
          "direct_rx_bytes", "direct_tx_bytes", "vpn_rx_bytes", "vpn_tx_bytes",
          "blocked_rx_bytes", "blocked_tx_bytes", "total_direct_bytes",
          "total_vpn_bytes", "total_blocked_bytes",
        ].some((key) => item[key] != null && (!validMonthlyBytes(item[key]))),
    ) ||
    new Set(data.items.map((r) => r.period_month + ":" + r.subject_id)).size !== data.items.length
  )
    throw new Error(l("Ответ месячной статистики неполон или некорректен.", "Monthly traffic response is incomplete or invalid."));
  return data;
}

async function loadMonthlyTraffic({ manual = false } = {}) {
  if (!monthlyAvailable() || monthlyBusy) return;
  monthlyBusy = true;
  monthlyFailed = false;
  // A new read can select a different owner. Drop the entire previous snapshot.
  if (readOnly) monthlySnapshot = null;
  renderMonthlyTraffic();
  try {
    monthlySnapshot = validateMonthlyTraffic(await api.getMonthlyTraffic());
    reportRead("traffic-monthly", null);
    if (manual) notify(l("Получена месячная выборка", "Monthly snapshot received"));
    return true;
  } catch (error) {
    monthlySnapshot = null;
    monthlyFailed = true;
    // A cache miss can make the facade read external metrics. Retry only on explicit entry or refresh.
    reportRead("traffic-monthly", error, readOnly ? null : () => loadMonthlyTraffic());
    if (manual) notify(l("Не удалось обновить месячные данные", "Monthly data could not be refreshed"), { kind: "error" });
    return false;
  } finally {
    monthlyBusy = false;
    renderMonthlyTraffic();
  }
}
async function loadReport(requested = weeks, { manual = false, range = customRange } = {}) {
  if (!available() || busy || (!range && !weekOptions.includes(requested))) return;
  const revision = ++reportRevision;
  busy = true;
  if (measuredAvailable()) {
    // Don't display the old WAN values under a new range or accounting source.
    weeks = requested;
    customRange = range?.start !== undefined ? range : null;
    snapshot = null;
    failed = false;
  }
  renderTraffic();
  try {
    const result = measuredAvailable()
      ? validateMeasuredPeriod(await api.getMeasuredTraffic(range || { weeks: requested }), range || { weeks: requested })
      : validateReport(await api.getTrafficReport({ weeks: requested, granularity: granularity(requested) }), requested);
    if (revision !== reportRevision) return false;
    snapshot = result;
    weeks = requested;
    failed = false;
    reportRead("traffic-report", null);
    if (manual) notify(l("Статистика обновлена", "Statistics refreshed"));
    return true;
  } catch (error) {
    if (revision !== reportRevision) return false;
    failed = true;
    if (measuredAvailable()) snapshot = null;
    reportRead("traffic-report", error, readOnly ? null : () => loadReport(weeks));
    if (manual)
      notify(
        l("Не удалось обновить статистику", "Could not refresh statistics"),
        { kind: "error" },
      );
    return false;
  } finally {
    if (revision === reportRevision) busy = false;
    renderTraffic();
  }
}
export function enterTraffic() {
  if ((measuredAvailable() || !snapshot || failed) && !busy) loadReport(weeks);
  if (readOnly || !monthlySnapshot || monthlyFailed) return loadMonthlyTraffic();
}
export function setupTraffic() {
  $("monthlyTrafficRefresh").onclick = () => loadMonthlyTraffic({ manual: true });
  if (readOnly) {
    setupDomains();
    $("monthlyTrafficMonth").onchange = renderMonthlyTraffic;
    return;
  }
  $("trafficPeriod").onchange = (e) => {
    const next = Number(e.target.value);
    if (next !== weeks) loadReport(next, { manual: true });
  };
  $("trafficRefresh").onclick = () => loadReport(weeks, { manual: true });
}

// DNS history is sensitive. Request it only on explicit expansion, and
// invalidate pending reads whenever the panel or the statistics view closes.
let domains = null;
export function closeDomains() {
  if (busy) { reportRevision++; busy = false; }
  domains = null;
  renderDomains();
}

function renderDomains() {
  const panel = $("domainsPanel");
  if (!panel || !readOnly || !has("getDomainTraffic")) return;
  panel.hidden = false;
  const toggle = $("domainsToggle"), table = $("domainsTable"),
    status = $("domainsStatus"), select = $("domainsPeriod");
  $("domainsTitle").textContent = l("Домены по клиентам", "Domains by client");
  toggle.textContent = domains ? l("Скрыть", "Hide") : l("Показать домены", "Show domains");
  toggle.setAttribute("aria-expanded", String(!!domains));
  $("domainsContent").hidden = !domains;
  table.innerHTML = "";
  status.textContent = "";
  if (!domains) return;
  const { weeks, sort, direction, report, busy } = domains;
  $("domainsPeriodLabel").textContent = t("trafficPeriod");
  $("domainsRefresh").textContent = t("refresh");
  select.disabled = $("domainsRefresh").disabled = busy;
  const options = weekOptions.map((n) => `<option value="${n}">${esc(weekLabel(n))}</option>`).join("");
  if (select.innerHTML !== options) select.innerHTML = options;
  select.value = String(weeks);
  if (!report) {
    status.textContent = busy ? l("Загрузка…", "Loading…")
      : readDenied("domains") ? l("Нет доступа к доменам.", "Access to domains denied.")
      : l("Не удалось загрузить домены. Повторите запрос.", "Could not load domains. Try again.");
    return;
  }
  const { items, truncated, coverageLimited, hasObservedFlows } = report.dns;
  status.textContent = [
    rangeLabel(report),
    !items.length && l("Нет наблюдений.", "No observations."),
    truncated && l("Показаны первые 500 строк после сортировки.", "Showing the first 500 rows after sorting."),
    coverageLimited && l("История охватывает часть периода.", "History covers part of this period."),
    l("Запрос DNS не подтверждает посещение сайта.", "A DNS query does not confirm a visit."),
    hasObservedFlows && l("Короткие соединения могут пропускаться.", "Short connections may be missed."),
    report.dns.hasUnattributedFlows && l(
      "Если имя сайта скрыто или соединение общее, байты показаны отдельно по клиенту.",
      "Bytes for hidden names or shared connections are shown separately per client."),
    l("Прочерк означает отсутствие измерения.", "A dash indicates no measurement."),
  ].filter(Boolean).join(" ");
  if (!items.length) return;
  const columns = [
    ["client", l("Клиент", "Client")],
    ["domain", l("Домен", "Domain")],
    ["queries", l("Запросы DNS", "DNS queries")],
    ["last_seen_at", l("Последнее наблюдение", "Last observed")],
    ["traffic_bytes", l("Измеренный трафик", "Measured traffic")],
  ];
  const head = columns.map(([key, label]) => {
    const active = sort === key, asc = direction === "asc";
    const order = active ? ` aria-sort="${asc ? "ascending" : "descending"}"` : "";
    return `<th scope="col"${order}><button type="button" class="sort-header" data-domain-sort="${key}">${label} <span aria-hidden="true">${active ? (asc ? "↑" : "↓") : "↕"}</span></button></th>`;
  }).join("");
  // Different clients can share a label, including the unnamed-device fallback.
  const owners = new Map();
  for (const { clientName, clientId } of items) {
    if (!owners.has(clientName)) owners.set(clientName, clientId);
    else if (owners.get(clientName) !== clientId) owners.set(clientName, null);
  }
  const rows = items.map((item) => {
    const name = owners.get(item.clientName) ? item.clientName
      : item.clientName + " · " + item.clientId.slice(-8);
    const cells = [name, domainLabel(item), item.domain === null ? "—" : showCount(item.queries),
      stamp(item.lastSeenAt), item.trafficBytes === null ? "—" : byteText(item.trafficBytes)];
    return `<tr>${cells.map((v) => `<td>${esc(v)}</td>`).join("")}</tr>`;
  }).join("");
  table.innerHTML = `<table class="device-table dns-table" aria-labelledby="domainsTitle"><thead><tr>${head}</tr></thead><tbody>${rows}</tbody></table>`;
}

async function loadDomains({ weeks = 1, sort = "queries", direction = "desc" } = {}) {
  const entry = domains = { weeks, sort, direction, busy: true };
  renderDomains();
  try {
    const result = await api.getDomainTraffic({ weeks, sort, direction });
    if (domains !== entry) return;
    entry.report = dnsReport(result, null, weeks);
    recordRead("domains", null);
  } catch (error) {
    if (domains === entry) recordRead("domains", error);
  } finally {
    if (domains === entry) {
      entry.busy = false;
      renderDomains();
    }
  }
}

function setupDomains() {
  if (!$("domainsPanel") || !has("getDomainTraffic")) return;
  $("domainsToggle").onclick = () => domains ? closeDomains() : loadDomains();
  $("domainsRefresh").onclick = () => loadDomains(domains);
  $("domainsPeriod").onchange = (e) => loadDomains({ ...domains, weeks: Number(e.target.value) });
  $("domainsTable").onclick = async (e) => {
    const sort = e.target.closest("[data-domain-sort]")?.dataset.domainSort;
    if (!sort || !domains || domains.busy) return;
    const direction = domains.sort === sort
      ? (domains.direction === "asc" ? "desc" : "asc")
      : (["client", "domain"].includes(sort) ? "asc" : "desc");
    const table = $("domainsTable"), left = table.scrollLeft;
    const pending = loadDomains({ ...domains, sort, direction });
    const request = domains;
    await pending;
    if (domains !== request) return;
    table.scrollLeft = left;
    if (document.activeElement === document.body)
      table.querySelector("[aria-sort] button")?.focus({ preventScroll: true });
  };
  renderDomains();
}
