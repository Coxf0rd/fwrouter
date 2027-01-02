import { $, esc } from "./dom.js";
import { formatMessage, tr as l } from "./i18n.js";
import { invalid, isObj, observationTime, readOnly } from "./backend.js";
import { formatBytes, na, stamp, text } from "./format.js";
import { showPending } from "./interaction.js";
import { state } from "./state.js";

const DAY = 86400000;
export const weekOptions = Object.freeze(
  Array.from({ length: 12 }, (_, i) => i + 1),
);
export function weekLabel(n) {
  const form = new Intl.PluralRules(state.locale).select(n);
  return formatMessage("week_" + form, { n });
}
export const granularity = (weeks) => (weeks <= 4 ? "day" : "week");
export const bytes = (v) =>
  typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : null;
export const count = (v) => (Number.isSafeInteger(v) && v >= 0 ? v : null);
export const showCount = (v) =>
  count(v) === null ? na() : new Intl.NumberFormat(state.locale).format(v);
const ts = (v) => (typeof v === "string" ? Date.parse(v) : NaN);
export function validateReport(result, weeks) {
  if (result?.complete === false) throw invalid();
  return validatePeriod(result, weeks);
}
export function validatePeriod(result, weeks) {
  if (!isObj(result) || result.period?.weeks !== weeks) throw invalid();
  const start = ts(result.period.startAt),
    end = ts(result.period.endAt);
  if (!Number.isFinite(start) || end - start !== weeks * 7 * DAY)
    throw invalid();
  return result;
}
export const validDomain = (r) =>
  typeof r?.domain === "string" &&
  /^[\p{L}\p{N}_-]+(?:\.[\p{L}\p{N}_-]+)*\.?$/u.test(r.domain) &&
  r.domain.length <= 254;

export const domainLabel = (row) => row.domain ?? l("Домен не установлен", "Domain unknown");

export function dnsReport(result, id, weeks) {
  const { period, dns, clientId, complete } = validatePeriod(result, weeks);
  const items = dns?.items;
  const global = id === null;
  if ((global ? clientId !== undefined : clientId !== id) || !Array.isArray(items) || items.length > 500 ||
      !(complete === true && (dns.truncated === false || dns.truncated === undefined) ||
        complete === false && dns.truncated === true && items.length === 500))
    throw invalid();
  const start = observationTime(period.startAt), end = observationTime(period.endAt);
  if (!(start < end)) throw invalid();
  const keys = new Set();
  const rows = items.map((item) => {
    if (!isObj(item)) throw invalid();
    if (global) {
      if (typeof item.clientId !== "string" || !/^client:[0-9a-f]{24}$/.test(item.clientId) ||
          typeof item.clientName !== "string" || !item.clientName.trim()) throw invalid();
    } else if (item.clientId !== undefined && item.clientId !== id) throw invalid();
    const key = (global ? item.clientId : id) + "/" + (item.domain ?? "");
    if (keys.has(key)) throw invalid();
    keys.add(key);
    const seen = observationTime(item?.lastSeenAt);
    const measured = (item.trafficAttribution ?? dns.trafficAttribution) === "measured";
    const unknown = item.trafficScope === "unattributed_flows";
    const flow = (unknown || item.trafficScope === "observed_flows") && measured && count(item.trafficBytes) !== null;
    if ((measured && count(item.trafficBytes) === null) ||
        (unknown ? item.domain !== null || item.queries !== 0 || !flow : !validDomain(item)) ||
        count(item.queries) === null || (!item.queries && !flow) ||
        !(start <= seen && seen < end)) throw invalid();
    return { ...(global ? { clientId: item.clientId, clientName: item.clientName } : {}),
      domain: item.domain, queries: item.queries, lastSeenAt: item.lastSeenAt,
      trafficBytes: measured ? count(item.trafficBytes) : null };
  });
  return { period, dns: {
    items: rows, truncated: !complete, coverageLimited: dns.coverageLimited === true,
    hasMeasuredTraffic: dns.hasMeasuredTraffic === true,
    hasObservedFlows: dns.hasObservedFlows === true || rows.some((row) => row.domain === null),
    hasUnattributedFlows: dns.hasUnattributedFlows === true || rows.some((row) => row.domain === null),
  } };
}

export function drawPeriod({ prefix, weeks, pending = false, available }) {
  if (readOnly) {
    const enabled = prefix === "client" && available;
    $(prefix + "PeriodControls").hidden = !enabled;
    if (!enabled) return;
  }
  const select = $(prefix + "Period"),
    refresh = $(prefix + "Refresh");
  const label = l("Период", "Period");
  $(prefix + "PeriodLabel").textContent = label;
  const html = weekOptions
    .map((n) => `<option value="${n}">${weekLabel(n)}</option>`)
    .join("");
  if (select.innerHTML !== html) select.innerHTML = html;
  select.value = String(weeks);
  select.disabled = refresh.disabled = pending || !available;
  refresh.title = l("Обновить данные", "Refresh data");
  refresh.setAttribute("aria-label", refresh.title);
  showPending($(prefix + "PeriodControls"), pending);
  $(prefix + "Spinner").classList.toggle("is-spinning", pending);
}
export function rangeLabel(report) {
  if (!report) return "";
  const fmt = new Intl.DateTimeFormat(state.locale, {
    dateStyle: "medium",
    timeStyle: "short",
  });
  return (
    fmt.format(ts(report.period.startAt)) +
    " — " +
    fmt.format(ts(report.period.endAt))
  );
}
export const empty = (message = na()) =>
  `<p class="note report-empty">${esc(message)}</p>`;
export const totalOf = (o) =>
  bytes(o?.totalBytes) ??
  (bytes(o?.rxBytes) !== null && bytes(o?.txBytes) !== null
    ? bytes(o.rxBytes + o.txBytes)
    : null);
export const byteText = (v) => (bytes(v) === null ? na() : formatBytes(v));
export function metrics(totals, extra = []) {
  const entries = [
    [l("Входящий трафик", "Received"), byteText(totals?.rxBytes)],
    [l("Исходящий трафик", "Sent"), byteText(totals?.txBytes)],
    [l("Всего", "Total"), byteText(totalOf(totals))],
    ...extra,
  ];
  return `<dl class="report-metrics">${entries.map(([name, value]) => `<div><dt>${esc(name)}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl>`;
}
const short = (v) =>
  new Intl.DateTimeFormat(state.locale, {
    month: "short",
    day: "numeric",
  }).format(v);
export function chart(report) {
  const emptyChart = () =>
    empty(
      l(
        "Нет измерений для графика за этот период.",
        "No chart measurements for this period.",
      ),
    );
  if (!report || !Array.isArray(report.buckets) || !report.buckets.length)
    return emptyChart();
  const { startAt, endAt, weeks } = report.period,
    start = ts(startAt),
    end = ts(endAt),
    days = weeks * 7;
  // A bar is emitted only when the time window has exact, non-overlapping coverage for that direction.
  const step = (granularity(weeks) === "week" ? 7 : 1) * DAY;
  const buckets = report.buckets
    .map((b) => ({
      a: ts(b?.startAt),
      z: ts(b?.endAt),
      rx: bytes(b?.rxBytes),
      tx: bytes(b?.txBytes),
    }))
    .filter((b) => b.a >= start && b.z <= end && b.z > b.a)
    .sort((a, b) => a.a - b.a);
  const groups = [];
  if (buckets.some((b) => b.z - b.a > step)) {
    // Keep genuinely coarse backend buckets; don't split measured bytes proportionally.
    for (const [i, b] of buckets.entries())
      if (!(buckets[i - 1]?.z > b.a) && !(buckets[i + 1]?.a < b.z))
        groups.push(b);
  } else {
    for (let a = start; a < end; a += step) {
      const z = a + step,
        inRange = buckets.filter((b) => b.a < z && b.z > a);
      if (
        !inRange.length ||
        inRange[0].a !== a ||
        inRange.at(-1).z !== z ||
        inRange.some((b, i) => i > 0 && inRange[i - 1].z !== b.a)
      )
        continue;
      const sum = (k) =>
        inRange.some((b) => b[k] === null)
          ? null
          : bytes(inRange.reduce((s, b) => s + b[k], 0));
      groups.push({ a, z, rx: sum("rx"), tx: sum("tx") });
    }
  }
  if (!groups.some((g) => g.rx !== null || g.tx !== null)) return emptyChart();
  const max = Math.max(...groups.flatMap((b) => [b.rx ?? 0, b.tx ?? 0])),
    w = 720,
    h = 130;
  const axis = max ? byteText(max) : "0 B";
  const svg = groups
    .map((g) => {
      const x = ((g.a - start) / (end - start)) * w,
        width = ((g.z - g.a) / (end - start)) * w;
      return ["rx", "tx"]
        .map((key, i) => {
          if (g[key] === null) return "";
          const bar = g[key] === 0 ? 1 : Math.max(2, (g[key] / max) * (h - 4));
          const label = `${short(g.a)} — ${short(g.z)} · ${key === "rx" ? l("Вход", "Received") : l("Выход", "Sent")} ${byteText(g[key])}`;
          return `<rect class="chart-${key}" x="${x + width * (0.1 + i * 0.42)}" y="${h - bar}" width="${width * 0.37}" height="${bar}" rx="1"><title>${esc(label)}</title></rect>`;
        })
        .join("");
    })
    .join("");
  const incomplete =
    groups.reduce(
      (s, b) => s + (b.rx !== null && b.tx !== null ? b.z - b.a : 0),
      0,
    ) <
    end - start;
  const gaps = incomplete
    ? `<p class="note">${l("Пробелы на графике — интервалы без полных измерений, а не нулевой трафик.", "Gaps show intervals without complete measurements, not zero traffic.")}</p>`
    : "";
  return `<div class="traffic-chart"><div class="chart-scale note"><span>${esc(axis)}</span><span>0 B</span></div><div class="chart-canvas"><svg class="chart-plot" role="img" aria-label="${esc(l("Входящий и исходящий трафик по интервалам", "Received and sent traffic by interval"))}" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none"><path class="chart-grid" d="M0 1h${w} M0 ${h / 2}h${w} M0 ${h - 1}h${w}"/>${svg}</svg><div class="chart-dates note"><span>${esc(short(start))}</span><span>${esc(short(start + (days * DAY) / 2))}</span><span>${esc(short(end))}</span></div></div></div><div class="chart-legend note"><span class="chart-key chart-rx">${l("Входящий", "Received")}</span><span class="chart-key chart-tx">${l("Исходящий", "Sent")}</span></div>${gaps}<details class="report-details"><summary>${l("Значения графика", "Chart values")}</summary><div class="table-scroll"><table class="device-table"><thead><tr><th scope="col">${l("Интервал", "Interval")}</th><th scope="col">${l("Вход", "Received")}</th><th scope="col">${l("Выход", "Sent")}</th></tr></thead><tbody>${groups.map((g) => `<tr><td>${esc(short(g.a) + " — " + short(g.z))}</td><td>${esc(byteText(g.rx))}</td><td>${esc(byteText(g.tx))}</td></tr>`).join("")}</tbody></table></div></details>`;
}
export function ranking(
  rows,
  {
    nameKey = "name",
    limit = 10,
    missing = l(
      "Эти данные не собираются или не переданы.",
      "These data are not collected or were not supplied.",
    ),
  } = {},
) {
  if (!Array.isArray(rows)) return empty(missing);
  const entries = rows
    .filter(
      (r) => isObj(r) && typeof r[nameKey] === "string" && totalOf(r) !== null,
    )
    .sort((a, b) => totalOf(b) - totalOf(a))
    .slice(0, limit);
  if (!entries.length)
    return empty(
      rows.length
        ? missing
        : l("За этот период записей нет.", "No records for this period."),
    );
  const max = totalOf(entries[0]);
  return `<ol class="report-ranking">${entries.map((r) => `<li><div><span>${text(r[nameKey])}</span><strong>${esc(byteText(totalOf(r)))}</strong></div><span class="rank-track" aria-hidden="true"><i style="width:${max ? (totalOf(r) / max) * 100 : 0}%"></i></span></li>`).join("")}</ol>`;
}
export function routes(r) {
  return [
    ["DIRECT", r?.direct],
    ["VPN", r?.vpn],
  ]
    .map(
      ([key, row]) =>
        `<section class="traffic-row"><span class="badge ${key === "DIRECT" ? "green" : ""}">${key}</span><dl><div><dt>↓ ${l("Получено", "Received")}</dt><dd>${esc(byteText(row?.rxBytes))}</dd></div><div><dt>↑ ${l("Отправлено", "Sent")}</dt><dd>${esc(byteText(row?.txBytes))}</dd></div></dl></section>`,
    )
    .join("");
}
