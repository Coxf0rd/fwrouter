import { $, esc } from "../core/dom.js";
import { t, tr as l } from "../core/i18n.js";
import { api, has, invalid, isObj, readOnly, readDenied, recordRead } from "../core/backend.js";
import { notify, raiseToasts } from "../core/activity.js";
import { showPending } from "../core/interaction.js";
import { na, stamp, text } from "../core/format.js";
import { shortCats } from "../demo/data.js";
import {
  drawPeriod,
  weekOptions,
  weekLabel,
  granularity,
  validateReport,
  validDomain,
  dnsReport,
  domainLabel,
  rangeLabel,
  metrics,
  chart,
  empty,
  count,
  showCount,
  byteText,
  bytes,
  routes,
  validateMeasuredPeriod,
  renderMeasuredRange,
  measuredSummary,
} from "../core/traffic-report.js";
import { state } from "../core/state.js";

let current = null;
// A revoked inventory clears current before the dialog's close event.
let returnToOverview = false;
let returnToMonthly = false;
const dialog = () => $("clientDrawer");
const periodAvailable = () => !!current?.row.id && has("getClientTraffic") &&
  (!readOnly || current.profile?.dnsAvailable === true);
const profileAvailable = () => !!current?.row.id && has("getClientDetails");
const profileKey = (row) => "client/" + row.id;
const trafficKey = (row) => profileKey(row) + "/traffic";
function clearPeriod(entry) {
  entry.trafficRevision++;
  entry.trafficBusy = entry.trafficError = false;
  entry.report = null;
}
function clearMeasured(entry) {
  entry.measuredRevision++;
  entry.measuredBusy = entry.measuredError = false;
  entry.measuredReport = null;
}
const visibleRow = (row) => readDenied(profileKey(row)) ? { id: row.id } : row;
const profileVal = (profile, row, key) =>
  profile && (readOnly || Object.hasOwn(profile, key)) ? profile[key] : row[key];
export function clientGroupLabel(group) {
  // The facade also assigns network to roles it cannot classify.
  if (readOnly && group === "network") return l("Сети и прочие", "Networks and other entries");
  return Object.hasOwn(shortCats, group) ? l(...shortCats[group]) : na();
}
export function clientProfile(profile, id) {
  if (!isObj(profile) || ((readOnly || profile.id !== undefined) && profile.id !== id))
    throw invalid();
  if (!readOnly) return profile;
  const { name, address, category, active, egress, desiredMode, appliedMode, applyState } = profile;
  if (typeof name !== "string" || !name.trim() || (active != null && typeof active !== "boolean"))
    throw invalid();
  // A new projection replaces the old one; omitted fields stay unknown.
  return { id, name, address, category, active, egress, desiredMode, appliedMode, applyState,
    dnsAvailable: profile.dnsAvailable === true };
}
function readOnlyPolicy(get) {
  const unknown = l("Неизвестно", "Unknown");
  const mode = (value) => text(
    ["GLOBAL", "DIRECT", "SELECTIVE", "VPN", "DISABLED", "ENABLED", "FORCED_VPN", "MIXED"].includes(value)
      ? value : unknown,
  );
  const states = {
    pending: l("Ожидает применения", "Pending"),
    applying: l("Применяется", "Applying"),
    failed: l("Ошибка применения", "Apply failed"),
    clean: l("Нет ожидающих изменений", "No pending changes"),
  };
  const state = get("applyState");
  return [
    [l("Сохранённый режим", "Saved mode"), mode(get("desiredMode"))],
    [l("Политика выхода", "Egress policy"),
      text(["DIRECT", "VPN"].includes(get("egress")) ? get("egress") : null)],
    [l("Последний применённый режим", "Last applied mode"), mode(get("appliedMode"))],
    [l("Применение", "Apply status"),
      text(typeof state === "string" && Object.hasOwn(states, state) ? states[state] : unknown)],
    // Neither policy nor the apply record is per-client traffic evidence.
    [l("Наблюдаемый выход", "Observed egress"), text(unknown)],
  ];
}
function facts(entries) {
  return `<dl class="client-facts">${entries.map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${v}</dd></div>`).join("")}</dl>`;
}
const caption = {
  domain: () => l("Домен", "Domain"),
  queries: () => l("Запросы", "Queries"),
  lastSeenAt: () => l("Последнее наблюдение", "Last observed"),
  trafficBytes: () => l("Измеренный трафик", "Measured traffic"),
};
function domainRows(report) {
  const data = report?.dns;
  if (!Array.isArray(data?.items)) return null;
  const rows = readOnly ? data.items : data.items.filter(validDomain);
  return {
    rows,
    hasTraffic: (readOnly && data.truncated && data.hasMeasuredTraffic) ||
      ((readOnly || data.trafficAttribution === "measured") &&
        rows.some((r) => bytes(r.trafficBytes) !== null)),
  };
}
function domainView() {
  const { report, sort, limit, dir } = current;
  const data = domainRows(report);
  const toolbar = $("clientDnsTools");
  toolbar.hidden = !data?.rows.length;
  $("clientDnsLimitLabel").textContent = l("Показать", "Show");
  if (!data?.rows.length) {
    $("clientDomainRows").innerHTML = empty(
      data
        ? l(
            "За этот период DNS-запросы не зафиксированы.",
            "No DNS queries were recorded for this period.",
          )
        : readOnly
          ? l("Статистика DNS для этого клиента недоступна.", "DNS statistics are unavailable for this client.")
          : l(
              "Статистика DNS за этот период недоступна.",
              "DNS statistics are unavailable for this period.",
            ),
    );
    return;
  }
  const { rows, hasTraffic } = data,
    keys = [
      "domain",
      "queries",
      "lastSeenAt",
      ...(hasTraffic ? ["trafficBytes"] : []),
    ];
  const k = keys.includes(sort) ? sort : "queries";
  const keyValue = (r) =>
    k === "domain"
      ? r.domain
      : k === "lastSeenAt"
        ? Number.isFinite(Date.parse(r[k]))
          ? Date.parse(r[k])
          : null
        : k === "queries"
          ? count(r[k])
          : bytes(r[k]);
  // A bounded page already carries the server's global ordering.
  const shown = (readOnly && report.dns.truncated ? rows : [...rows]
    .sort((a, b) => {
      const x = keyValue(a),
        y = keyValue(b);
      if (x === null || y === null) return x === y ? 0 : x === null ? 1 : -1;
      return (
        (typeof x === "number" ? x - y : x.localeCompare(y, state.locale)) * dir
      );
    }))
    .slice(0, limit);
  const host = $("clientDomainRows"),
    active = host.contains(document.activeElement)
      ? document.activeElement.dataset.dnsSort
      : null,
    scroll = host.scrollLeft;
  host.innerHTML = `<table class="device-table dns-table" aria-label="${esc(l("DNS-запросы", "DNS queries"))}"><thead><tr>${keys.map((key) => `<th scope="col"${key === k ? ` aria-sort="${dir === 1 ? "ascending" : "descending"}"` : ""}><button type="button" class="sort-header" data-dns-sort="${key}">${caption[key]()} <span aria-hidden="true">${key === k ? (dir === 1 ? "↑" : "↓") : "↕"}</span></button></th>`).join("")}</tr></thead><tbody>${shown.map((r) => `<tr><td>${esc(domainLabel(r))}</td><td>${r.domain === null ? "—" : esc(showCount(r.queries))}</td><td>${esc(stamp(r.lastSeenAt))}</td>${hasTraffic ? `<td>${esc(byteText(r.trafficBytes))}</td>` : ""}</tr>`).join("")}</tbody></table>`;
  host.scrollLeft = scroll;
  if (active)
    host
      .querySelector(`[data-dns-sort="${active}"]`)
      ?.focus({ preventScroll: true });
}
export function renderClientDetails() {
  if (!current || !dialog().open) return;
  const {
    row: inventoryRow,
    profile,
    profileBusy,
    profileError,
    inventoryStale,
    inventoryPending,
    weeks,
    trafficBusy,
    trafficError,
    report,
  } = current;
  // A monthly ID can be reused. Only a confirmed, current profile may populate this drawer.
  const row = returnToMonthly ? { id: inventoryRow.id } : inventoryRow;
  const denied = readDenied(profileKey(row));
  const get = (k) => profileVal(profile, row, k);
  const getTime = (k) => esc(stamp(get(k)));
  $("clientDetailName").textContent = denied ? na() : get("name") || row.name || na();
  $("clientDetailLabel").textContent = returnToMonthly
    ? l("Текущая карточка", "Current profile")
    : l("Карточка клиента", "Client details");
  $("clientClose").title = l("Закрыть", "Close");
  $("clientClose").setAttribute("aria-label", $("clientClose").title);
  $("clientOverviewTitle").textContent = l("Устройство", "Device");
  $("clientTrafficTitle").textContent = readOnly && periodAvailable()
    ? t("trafficDnsPeriod")
    : l("Трафик", "Traffic");
  $("clientDnsTitle").textContent = report?.dns?.hasObservedFlows
    ? l("Домены и трафик", "Domains and traffic")
    : l(
    "Частые DNS-запросы",
    "Frequent DNS queries",
  );
  $("clientDnsNote").textContent = l(
    "DNS-запрос показывает обращение к домену, а не посещение страницы.",
    "A DNS query records a domain lookup, not a page visit.",
  );
  if (readOnly && report?.dns?.hasObservedFlows)
    $("clientDnsNote").textContent += l(
      " Короткие соединения могут пропускаться.",
      " Short connections may be missed.",
    );
  if (readOnly && report?.dns?.hasUnattributedFlows)
    $("clientDnsNote").textContent += l(
      " Байты без достоверной привязки к сайту показаны отдельно.",
      " Bytes without a verified site are shown separately.",
    );
  if (readOnly && report?.dns?.coverageLimited)
    $("clientDnsNote").textContent += l(
      " Наблюдения охватывают только часть выбранного периода.",
      " Observations cover only part of the selected period.",
    );
  if (readOnly && report?.dns?.truncated)
    $("clientDnsNote").textContent += l(
      " Показана часть доменов. Сортировка применяется ко всему списку.",
      " Only some domains are shown. Sorting applies to the full list.",
    );
  $("clientMoreTitle").textContent = l(
    "Дополнительные сведения",
    "More details",
  );
  const unconfirmed = readOnly && (inventoryPending || inventoryStale || profileError);
  const activity = unconfirmed ? null : get("active");
  const mode =
    typeof get("routingMode") === "string"
      ? get("routingMode").toUpperCase()
      : "";
  const routing = {
    GLOBAL: "Global",
    DIRECT: "Direct",
    SELECTIVE: "Selective",
    VPN: "VPN",
  };
  const category = clientGroupLabel(get("category"));
  const normalizedMode = Object.hasOwn(routing, mode) ? routing[mode] : null;
  $("clientOverview").innerHTML = facts([
    [readOnly ? l("Группа в API", "API group") : l("Тип клиента", "Client type"),
      text(get("deviceType") ?? category)],
    [
      l("Адрес", "Address"),
      text(get("address") === "—" ? null : get("address")),
    ],
    [
      l("Активность", "Activity"),
      `<span class="badge ${activity === true && !profileError && !inventoryStale ? "green" : "neutral"}">${esc(activity === true ? l("Активен", "Active") : activity === false ? l("Неактивен", "Inactive") : na())}</span>`,
    ],
    ...(readOnly ? readOnlyPolicy(unconfirmed ? () => null : get) : [
      [l("Первое обнаружение", "First seen"), getTime("firstSeenAt")],
      [l("Последнее обнаружение", "Last seen"), getTime("lastSeenAt")],
      [l("Сетевая активность", "Network activity"), getTime("lastActivityAt")],
      [l("Маршрутизация", "Routing"), text(normalizedMode)],
      ...(normalizedMode === "Direct"
        ? []
        : [[l("VPN-сервер", "VPN server"), text(get("vpnServerName"))]]),
    ]),
  ]);
  $("clientProfileStatus").textContent = denied || (returnToMonthly && profileError)
    ? l("Сведения о клиенте недоступны.", "Client details unavailable.")
    : inventoryPending
      ? l("Инвентарь обновляется. Текущие данные не подтверждены.", "Refreshing inventory. Current data is unconfirmed.")
      : profileError
        ? l(
            "Сведения не обновились. Показанные данные могут быть устаревшими.",
            "Refresh failed. Displayed details may be stale.",
          )
        : inventoryStale
          ? l("Снимок инвентаря устарел.", "The inventory snapshot is stale.")
          : profileBusy && !profile
            ? l("Загрузка сведений…", "Loading details…")
            : "";
  const refresh = $("clientProfileRefresh");
  refresh.title = l(
    "Обновить сведения об устройстве",
    "Refresh device details",
  );
  refresh.setAttribute("aria-label", refresh.title);
  refresh.hidden = !profileAvailable();
  refresh.disabled = profileBusy;
  refresh.classList.toggle("table-busy-icon", profileBusy);
  showPending(refresh, profileBusy);
  drawPeriod({
    prefix: "client",
    weeks,
    pending: trafficBusy,
    available: periodAvailable(),
  });
  if (periodAvailable()) {
    $("clientRefresh").onclick = () => loadPeriod(current?.weeks, true);
    $("clientPeriod").onchange = (e) => loadPeriod(Number(e.target.value), true);
  }
  const inventoryTotals =
    api && !readOnly &&
    !periodAvailable() &&
    (bytes(row.weeklyTraffic?.ingressBytes) !== null ||
      bytes(row.weeklyTraffic?.egressBytes) !== null)
      ? {
          rxBytes: row.weeklyTraffic.ingressBytes,
          txBytes: row.weeklyTraffic.egressBytes,
        }
      : null;
  $("clientRange").textContent = report
    ? `${weekLabel(weeks)} · ${rangeLabel(report)}`
    : "";
  $("clientTrafficStatus").textContent = !periodAvailable()
    ? inventoryTotals
      ? l(
          "Снимок инвентаря за 7 дней · детализация и выбор периода недоступны.",
          "7-day inventory snapshot · breakdown and period selection unavailable.",
        )
      : readOnly
        ? l("Детализация трафика для этого клиента недоступна.", "Traffic details are unavailable for this client.")
        : l(
            "Статистика за выбранный период для этого клиента недоступна.",
            "Period statistics are unavailable for this client.",
          )
    : readDenied(trafficKey(row))
      ? l("Нет доступа к статистике DNS.", "Access to DNS statistics denied.")
    : trafficError
      ? report
        ? l(
            "Предыдущий снимок · данные могут быть устаревшими",
            "Previous snapshot · data may be stale",
          )
        : l(
            "Не удалось загрузить статистику. Повторите обновление.",
            "Could not load statistics. Try refreshing.",
          )
      : !report && trafficBusy
        ? l("Загрузка статистики…", "Loading statistics…")
        : "";
  const traffic = $("clientTrafficBody"),
    chartOpen = traffic.querySelector("details")?.open;
  traffic.innerHTML =
    readOnly ? "" : report?.empty === true
      ? empty(
          l(
            "Нет данных о трафике за этот период.",
            "No traffic data for this period.",
          ),
        )
      : report
        ? metrics(report.totals, [
            [
              l("Последний трафик", "Last recorded traffic"),
              stamp(report.lastTrafficAt),
            ],
            ...(bytes(report.peak?.bytes) !== null &&
            count(report.peak?.durationSeconds) > 0
              ? [
                  [
                    l("Пик за интервал", "Peak per interval"),
                    byteText(report.peak.bytes) +
                      " / " +
                      showCount(report.peak.durationSeconds) +
                      " " +
                      l("с", "s"),
                  ],
                ]
              : []),
          ]) + chart(report)
        : inventoryTotals
          ? metrics(inventoryTotals)
          : "";
  const measured = $("clientMeasuredTraffic");
  const measuredAvailable = !denied && readOnly && has("getMeasuredTraffic") &&
    current.profile?.active === true && !current.profileError;
  $("clientMeasuredPanel").hidden = !measuredAvailable;
  if (measuredAvailable) {
    $("clientMeasuredTitle").textContent = t("trafficClient");
    renderMeasuredRange("client", current.measuredRange, current.measuredBusy,
      (range) => loadMeasuredClient(current, range));
    const mr = current.measuredReport;
    if (mr) {
      const shown = measured.querySelector("details")?.open;
      measured.innerHTML = `<p class="note">${esc(rangeLabel(mr))}</p>` +
        measuredSummary(mr) + chart(mr);
      const details = measured.querySelector("details");
      if (details) details.open = !!shown;
    } else {
      measured.textContent = current.measuredError
        ? t("trafficLoadFailed")
        : t("trafficLoading");
    }
    if (!periodAvailable()) {
      $("clientTrafficTitle").textContent = t("trafficDnsPeriod");
      $("clientTrafficStatus").textContent = t("trafficDnsMissing");
    }
  } else measured.replaceChildren();
  const chartDetails = traffic.querySelector("details");
  if (chartDetails) chartDetails.open = !!chartOpen;
  domainView();
  const identifiers = get("identifiers");
  const idRows = Array.isArray(identifiers)
    ? identifiers
        .filter(
          (x) => typeof x?.label === "string" && typeof x.value === "string",
        )
        .slice(0, 12)
        .map((x) => [x.label, text(x.value)])
    : [];
  const connections = report?.connectionCount;
  const routePrefs = [
    ["ingress", l("Маршрут входа", "Ingress route")],
    ["egress", l("Маршрут выхода", "Egress route")],
  ]
    .filter(([k]) => ["DIRECT", "VPN"].includes(get(k)))
    .map(([k, label]) => [label, text(get(k))]);
  const extra = [
    ...idRows,
    ...(readOnly ? [] : routePrefs),
    ...(count(connections) === null
      ? []
      : [
          [
            l("Соединения за период", "Connections in this period"),
            esc(showCount(connections)),
          ],
        ]),
  ];
  const events = Array.isArray(profile?.events)
    ? profile.events.filter((e) => typeof e?.message === "string").slice(0, 8)
    : [];
  $("clientMore").hidden = !extra.length && !events.length && !report?.routes;
  $("clientExtras").innerHTML =
    (extra.length ? facts(extra) : "") +
    (report?.routes
      ? `<h4>${l("Трафик по маршрутам за период", "Traffic by route in this period")}</h4><div class="traffic-metrics">${routes(report.routes)}</div>`
      : "") +
    (events.length
      ? `<h4>${l("Последние сетевые события", "Recent network events")}</h4><ul class="client-events">${events.map((e) => `<li><span>${esc(stamp(e.time))}</span> ${esc(e.message)}</li>`).join("")}</ul>`
      : "");
}
async function loadProfile(manual = false) {
  const entry = current;
  if (!entry || !profileAvailable() || entry.profileBusy) return;
  const key = profileKey(entry.row);
  if (!manual && readDenied(key)) return;
  const revision = entry.profileRevision;
  entry.profileBusy = true;
  renderClientDetails();
  try {
    const profile = await api.getClientDetails(entry.row.id);
    if (current !== entry || !dialog().open || revision !== entry.profileRevision) return;
    entry.profile = clientProfile(profile, entry.row.id);
    recordRead(key, null);
    entry.profileError = false;
    if (readOnly) {
      if (periodAvailable()) loadPeriod(entry.weeks);
      else clearPeriod(entry);
      if (entry.profile.active === true && has("getMeasuredTraffic"))
        loadMeasuredClient(entry, entry.measuredRange);
      else clearMeasured(entry);
    }
    if (current === entry && manual)
      notify(l("Сведения о клиенте обновлены", "Client details refreshed"));
  } catch (e) {
    // A row refresh may race the denial. Revoke this ID even if the drawer changed.
    if (recordRead(key, e)) {
      if (current?.row.id === entry.row.id) {
        current.profileRevision++;
        current.profile = null;
        clearMeasured(current);
        clearPeriod(current);
        current.row = visibleRow(current.row);
        current.profileError = false;
        if (current !== entry) renderClientDetails();
      }
      return;
    }
    if (revision !== entry.profileRevision) return;
    if (readOnly) {
      clearMeasured(entry);
      clearPeriod(entry);
      if (entry.profile) entry.profile.dnsAvailable = false;
    }
    if (current === entry && returnToMonthly) entry.profile = null;
    entry.profileError = true;
    if (current === entry && manual)
      notify(
        l(
          "Не удалось обновить сведения о клиенте",
          "Could not refresh client details",
        ),
        { kind: "error" },
      );
  } finally {
    entry.profileBusy = false;
    if (current === entry) renderClientDetails();
  }
}
async function loadPeriod(weeks, manual = false, sort = current?.sort, dir = current?.dir) {
  const entry = current;
  if (
    !entry ||
    !periodAvailable() ||
    !weekOptions.includes(weeks) ||
    entry.trafficBusy
  )
    return;
  const key = trafficKey(entry.row);
  if (!manual && readDenied(key)) return;
  const revision = entry.trafficRevision;
  entry.trafficBusy = true;
  drawPeriod({
    prefix: "client",
    weeks: entry.weeks,
    pending: true,
    available: true,
  });
  if (!entry.report) renderClientDetails();
  try {
    const options = readOnly
      ? { weeks, sort: { lastSeenAt: "last_seen_at", trafficBytes: "traffic_bytes" }[sort] ?? sort,
          direction: dir === 1 ? "asc" : "desc" }
      : { weeks, granularity: granularity(weeks) };
    const response = await api.getClientTraffic(entry.row.id, options);
    if (entry !== current || !dialog().open || revision !== entry.trafficRevision) return;
    const result = readOnly ? dnsReport(response, entry.row.id, weeks) : validateReport(response, weeks);
    if (result.clientId !== undefined && result.clientId !== entry.row.id) throw invalid();
    recordRead(key, null);
    entry.report = result;
    entry.sort = sort;
    entry.dir = dir;
    entry.weeks = weeks;
    entry.trafficError = false;
    if (!readOnly && manual)
      notify(l("Трафик клиента обновлён", "Client traffic refreshed"));
  } catch (error) {
    if (recordRead(key, error) && current?.row.id === entry.row.id) {
      clearPeriod(current);
      renderClientDetails();
      return;
    }
    if (revision !== entry.trafficRevision) return;
    if (readOnly) entry.report = null;
    entry.trafficError = true;
    if (!readOnly && current === entry && manual)
      notify(
        l(
          "Не удалось обновить трафик клиента",
          "Could not refresh client traffic",
        ),
        { kind: "error" },
      );
  } finally {
    if (revision === entry.trafficRevision) entry.trafficBusy = false;
    if (current === entry) renderClientDetails();
  }
}
async function loadMeasuredClient(entry, range) {
  if (!entry || entry !== current || !has("getMeasuredTraffic")) return;
  const revision = ++entry.measuredRevision;
  entry.measuredBusy = true;
  entry.measuredError = false;
  entry.measuredRange = range;
  entry.measuredReport = null;
  renderClientDetails();
  try {
    const options = { ...range, subjectId: entry.row.id };
    const response = await api.getMeasuredTraffic(options);
    if (entry !== current || !dialog().open || revision !== entry.measuredRevision) return;
    entry.measuredReport = validateMeasuredPeriod(response, options);
    entry.measuredError = false;
  } catch {
    if (entry !== current || !dialog().open || revision !== entry.measuredRevision) return;
    entry.measuredReport = null;
    entry.measuredError = true;
  } finally {
    if (entry === current && dialog().open && revision === entry.measuredRevision) {
      entry.measuredBusy = false;
      renderClientDetails();
    }
  }
}
export function syncClientRow(row, stale, { confirmedAbsent = false, pending = false } = {}) {
  if (!current || !dialog().open) return;
  // Only a successful, complete read can confirm that this ID is no longer available.
  if (readOnly && confirmedAbsent) {
    dialog().close();
    return;
  }
  if (readOnly && row !== current.row) {
    current.profileRevision++;
    clearMeasured(current);
    clearPeriod(current);
    current.profile = null;
    current.profileError = returnToMonthly;
  }
  if (row) current.row = visibleRow(row);
  current.inventoryStale = !!stale || (!row && !!current.row.id);
  current.inventoryPending = pending;
  renderClientDetails();
}
export function clearClientDetails() {
  current = null;
  if (dialog().open) dialog().close();
  $("clientDetailName").textContent = "";
  $("clientOverview").innerHTML = "";
  $("clientExtras").innerHTML = "";
  $("clientProfileStatus").textContent = "";
  $("clientDomainRows").innerHTML = "";
  $("clientRange").textContent = "";
  $("clientMeasuredTraffic").replaceChildren();
  $("clientMeasuredPanel").hidden = true;
  $("clientMeasuredPeriod").dataset.editing = "false";
  $("clientMeasuredStart").value = $("clientMeasuredEnd").value = "";
}
export function openClientDetails(row, trigger, stale, fromOverview = false, pending = false) {
  if (dialog().open || readDenied("inventory")) return;
  returnToOverview = fromOverview;
  returnToMonthly = readOnly && trigger?.dataset?.monthlyCard !== undefined;
  current = {
    row: visibleRow(row),
    profileRevision: 0,
    trafficRevision: 0,
    measuredRevision: 0,
    measuredBusy: false,
    measuredReport: null,
    measuredError: false,
    measuredRange: { weeks: 1 },
    scrollY: window.scrollY,
    trigger,
    inventoryStale: stale,
    inventoryPending: pending,
    weeks: 1,
    sort: "queries",
    dir: -1,
    limit: 10,
  };
  $("clientDnsLimit").value = "10";
  $("clientMore").open = false;
  $("clientTrafficBody").replaceChildren();
  dialog().showModal();
  raiseToasts();
  dialog().scrollTop = 0;
  renderClientDetails();
  loadProfile();
  if (!readOnly) loadPeriod(1);
}
export function openedClientId() {
  return current?.row.id;
}
export function setupClientDetails() {
  $("clientClose").onclick = () => dialog().close();
  dialog().addEventListener("close", () => {
    const entry = current;
    if (dialog().open) return;
    if (readOnly) { if (entry) entry.measuredRevision++; clearClientDetails(); }
    else current = null;
    if (entry && window.scrollY !== entry.scrollY)
      window.scrollTo({ top: entry.scrollY, behavior: "instant" });
    if (returnToMonthly && document.documentElement.dataset.view !== "statistics") return;
    if (entry?.trigger?.isConnected)
      entry.trigger.focus({ preventScroll: true });
    else if (returnToMonthly) $("monthlyTrafficRefresh").focus({ preventScroll: true });
    else {
      const table = $(returnToOverview ? "adminDevicesWrap" : "settingsClientsWrap");
      const refresh = $(returnToOverview ? "adminDevicesRefresh" : "settingsClientsRefresh");
      const key = entry?.trigger?.dataset.clientOpen;
      const replacement = key && [...table.querySelectorAll("[data-client-open]")]
        .find((el) => el.dataset.clientOpen === key);
      (replacement || refresh).focus({
        preventScroll: true,
      });
    }
  });
  window.addEventListener("hashchange", () => {
    if (returnToMonthly && dialog().open && location.hash !== "#statistics") clearClientDetails();
  });
  window.addEventListener("online", () => {
    if (current && dialog().open) {
      if (current.profileError && !returnToMonthly) loadProfile();
      if (current.trafficError) loadPeriod(current.weeks);
    }
  });
  $("clientProfileRefresh").onclick = () => loadProfile(true);
  $("clientDnsLimit").onchange = (e) => {
    if (current) {
      current.limit = Number(e.target.value);
      domainView();
    }
  };
  $("clientDomainRows").onclick = (e) => {
    const sort = e.target.closest("[data-dns-sort]")?.dataset.dnsSort;
    if (!sort || !current || current.trafficBusy) return;
    const dir = sort === current.sort ? -current.dir : sort === "domain" ? 1 : -1;
    if (readOnly && current.report?.dns?.truncated)
      return loadPeriod(current.weeks, true, sort, dir);
    current.dir = dir;
    current.sort = sort;
    domainView();
  };
}
