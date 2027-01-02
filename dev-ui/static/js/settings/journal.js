import { reportRead, showPending } from "../core/interaction.js";
import { loadSubscriptions } from "./subscriptions.js";
import { $, esc } from "../core/dom.js";
import { t, formatMessage, tr as l } from "../core/i18n.js";
import {
  api,
  has,
  invalid,
  errorText,
  requireComplete,
  readOnly,
  readDenied,
  observationTime,
} from "../core/backend.js";
import { createTable, orderRows, searchable } from "../core/table.js";
import { stamp } from "../core/format.js";
import { subscribeToActivity, notify } from "../core/activity.js";
import { initialEvents } from "../demo/data.js";
import { renderContext } from "./context.js";
import { loadInitialHealth, renderHealth } from "./health.js";
import { loadInitialPolicy } from "./rules.js";

let journalTab = "all",
  journalScope = 0,
  demoId = initialEvents.length;
const emptyJournalWindow = () => ({
  liveEvents: null, receivedAt: null, journalBusy: false, journalError: "", revision: null,
});
const journalWindows = { general: emptyJournalWindow(), audit: emptyJournalWindow() };
const auditSelected = () => readOnly && journalTab === "audit";
const currentJournalWindow = () => journalWindows[auditSelected() ? "audit" : "general"];
const tools = ["rules", "diagnostics", "controls"];
const eventClasses = readOnly
  ? ["audit", "operational", "diagnostic"]
  : ["watchdog", "routing", "server", "host", "diagnostic"];
const categories = ["all", "error", ...eventClasses, ...tools];
function demoEvent(e, index) {
  const date = new Date();
  const [h, m, s] = e[0].split(":").map(Number);
  date.setHours(h, m, s, 0);
  return {
    id: `demo-${index}`,
    time: date.toISOString(),
    shortTime: e[0],
    category: e[1],
    level: e[2],
    messageRu: e[3],
    messageEn: e[4],
  };
}
const demo = initialEvents.map(demoEvent);
const message = (e) => e.message ?? l(e.messageRu, e.messageEn) ?? "—";
const levels = {
  info: ["INFO", "green", 0],
  warning: ["WARN", "warn", 1],
  error: ["ERROR", "error", 2],
};
const levelFor = (e) =>
  Object.hasOwn(levels, e.level) ? levels[e.level] : ["—", "neutral", null];
export const eventTimeColumn = {
  key: "time", label: () => t("time"), sort: (e) => e.time, type: "date",
};
export function eventWindow(rows) {
  // Only audit and operational events are known to originate in SQLite UTC.
  // Diagnostic events can also come from a technical log with no time zone.
  const events = rows.map(({ id, category, level, message, time }) => {
    if (["audit", "operational"].includes(category) && typeof time === "string" &&
        /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(time))
      time = time.replace(" ", "T") + "Z";
    const instant = observationTime(time);
    return {
      id, category, level, message,
      time: Number.isFinite(instant) ? new Date(instant).toISOString() : null,
    };
  });
  // The facade sorts strings. Order the bounded window before the first page.
  return orderRows(events, eventTimeColumn, "desc");
}
export function eventTimeLabel(e) {
  if (!readOnly)
    return e.shortTime ?? (e.time && Number.isFinite(Date.parse(e.time)) ? stamp(e.time) : "—");
  // eventWindow already normalized the instant to ISO UTC. The facade supplies no server zone.
  return utcLabel(e.time);
}
function utcLabel(iso) {
  if (iso?.length !== 24) return l("Неизвестно", "Unknown");
  return `${iso.slice(8, 10)}.${iso.slice(5, 7)}.${iso.slice(2, 4)} ${iso.slice(11, 19)} UTC`;
}
const journalTable = createTable({
  id: "adminEventsList",
  label: () => t("journal"),
  columns: [
    eventTimeColumn,
    {
      key: "level",
      label: () => t("level"),
      sort: (e) => levelFor(e)[2],
      type: "number",
    },
    {
      key: "message",
      label: () => t("message"),
      sort: (e) => (message(e) === "—" ? null : message(e)),
    },
  ],
  renderRow: (e) =>
    `<tr data-row-id="${esc(e.id)}"><td class="mono address">${esc(eventTimeLabel(e))}</td><td><span class="badge ${levelFor(e)[1]}">${levelFor(e)[0]}</span></td><td class="journal-message">${readOnly && eventClasses.includes(e.category) ? `<small>${esc(t(e.category))} · </small>` : ""}${esc(message(e))}</td></tr>`,
});
function eventMatchesTab(e, tab) {
  // Technical diagnostics are available only in their own read-only view.
  if (readOnly && e.category === "diagnostic") return tab === "diagnostic";
  if (tab === "all") return true;
  return tab === "error" ? e.level === "error" : e.category === tab;
}
export function filterEvents(events, tab, level, query) {
  return events.filter(
    (e) =>
      eventMatchesTab(e, tab) &&
      (!level || e.level === level) &&
      searchable(
        [e.id, e.time, e.shortTime, readOnly ? eventTimeLabel(e) : null, e.category, t(e.category ?? ""),
          levelFor(e)[0], e.level, message(e)],
        query,
      ),
  );
}
function journalFailure(view) {
  if (!view.journalError) return "";
  if (view.journalError === "denied") return l("Журнал недоступен.", "Journal unavailable.");
  const reason = view.journalError === "unsupported"
    ? l("Эта версия API не поддерживает отдельную выборку аудита.",
        "This API version does not support a separate audit window.")
    : readOnly ? l("Не удалось обновить журнал.", "Could not refresh the journal.")
      : l("Не удалось обновить журнал: ", "Could not refresh the journal: ") + view.journalError;
  return reason + (view.liveEvents ? " · " + t("inventoryStale") : "");
}
function renderJournalTable() {
  const { liveEvents, receivedAt, journalBusy, journalError } = currentJournalWindow();
  const q = $("adminEventsSearch").value,
    level = $("adminEventsLevel").value;
  const rows = filterEvents(api ? (liveEvents ?? []) : demo, journalTab, level, q);
  const scoped = readOnly && liveEvents !== null && rows.length < liveEvents.length;
  const filtered = !!q.trim() || !!level || journalTab !== "all" || scoped;
  $("journalReset").disabled = !q && !level && journalTab === "all";
  $("adminLogsRefresh").disabled = journalBusy || (!!api && !has("getEvents"));
  $("adminLogsRefresh").classList.toggle("table-busy-icon", journalBusy);
  showPending($("adminLogsRefresh"), journalBusy);
  const status = !api
    ? l("Демонстрационный журнал", "Demo journal")
    : !has("getEvents")
      ? l("API журнала не подключён.", "The journal API is not connected.")
      : journalBusy
        ? l("Чтение журнала…", "Loading the journal…") +
          (readOnly && journalError && liveEvents
            ? " · " + l("Показаны устаревшие данные.", "Showing stale data.")
            : "")
        : journalFailure(currentJournalWindow());
  const counts = readOnly && liveEvents
    ? formatMessage("journalCounts", { total: liveEvents.length, shown: rows.length })
    : "";
  const receipt = readOnly && receivedAt !== null
    ? l("Выборка получена: ", "Snapshot received: ") + utcLabel(new Date(receivedAt).toISOString())
    : "";
  $("journalTableStatus").textContent = [status, receipt, counts].filter(Boolean).join(" · ");
  journalTable.update({
    rows,
    phase: journalBusy
      ? "loading"
      : journalError
        ? "error"
        : !api
          ? "ready"
          : !has("getEvents")
            ? "unavailable"
            : liveEvents
              ? "ready"
              : "loading",
    stale: !!journalError && !!liveEvents,
    externalFiltered: filtered && !(readOnly && liveEvents?.length === 0),
    className: "device-table wrap-cells",
  });
}
export function renderEvents() {
  const isTool = tools.includes(journalTab);
  $("settingsSectionTitle").textContent = t(isTool ? journalTab : "journal");
  $("settingsSourceTabs").innerHTML = categories
    .map(
      (k) =>
        `<button type="button" class="${k === journalTab ? "is-active" : ""}" aria-pressed="${k === journalTab}" data-event-tab="${k}">${esc(readOnly && k === "all" ? l("Основные события", "Main events") : t(k))}</button>`,
    )
    .join("");
  $("adminEventsList").hidden =
    $("journalFilters").hidden =
    $("journalTableStatus").hidden =
      isTool;
  for (const k of tools)
    $("settings" + k[0].toUpperCase() + k.slice(1) + "Pane").hidden =
      k !== journalTab;
  renderJournalTable();
  renderContext(journalTab);
}
export async function loadJournal() {
  const audit = auditSelected(), view = currentJournalWindow();
  if (!has("getEvents") || view.journalBusy) return;
  const scope = journalScope;
  let failure = "failed";
  view.journalBusy = true;
  if (!readOnly) view.journalError = "";
  renderJournalTable();
  try {
    const result = requireComplete(await (audit ? api.getEvents({ window: "audit" }) : api.getEvents()), readOnly);
    if (scope !== journalScope) return false;
    if (audit && result.window !== "audit") {
      failure = "unsupported";
      throw invalid();
    }
    const rows = result?.items;
    if (
      !Array.isArray(rows) ||
      (audit && (rows.length > 100 || rows.some((e) => e?.category !== "audit"))) ||
      rows.some((e) => typeof e?.id !== "string" || !e.id.trim()) ||
      new Set(rows.map((e) => e.id)).size !== rows.length
    )
      throw invalid();
    if (
      Number.isSafeInteger(result.revision) &&
      view.revision !== null &&
      result.revision < view.revision
    )
      throw new Error(
        l("Получен более старый снимок.", "An older snapshot was received."),
      );
    view.liveEvents = readOnly ? eventWindow(rows) : rows;
    // Browser receipt only: the facade exposes no source freshness or expiry.
    if (readOnly) view.receivedAt = Date.now();
    if (Number.isSafeInteger(result.revision)) view.revision = result.revision;
    view.journalError = "";
    reportRead("journal", null, loadJournal);
    return true;
  } catch (e) {
    if (scope !== journalScope) return false;
    reportRead("journal", e, readOnly ? null : loadJournal);
    if (readOnly && (e?.status === 401 || e?.status === 403)) {
      // Discard both windows and reject responses already in flight.
      journalScope++;
      for (const cached of Object.values(journalWindows)) {
        cached.liveEvents = null;
        cached.receivedAt = null;
        cached.revision = null;
        cached.journalError = "denied";
      }
      const search = $("adminEventsSearch");
      search.value = search.defaultValue = "";
      journalTable.firstPage();
      return false;
    }
    view.journalError = readOnly ? failure : errorText(e);
    return false;
  } finally {
    view.journalBusy = false;
    renderJournalTable();
  }
}
export function loadVisibleJournal() {
  // Changing views or filters is not an explicit retry.
  if (readOnly && journalTab === "diagnostics") return renderHealth();
  const { journalError, liveEvents } = currentJournalWindow();
  if (readOnly && journalError) return;
  if (!tools.includes(journalTab) && !liveEvents) return loadJournal();
}
export const isHealthTab = () => journalTab === "diagnostics";
export function setupJournal() {
  subscribeToActivity((entry) => {
    if (!api) {
      demo.unshift(demoEvent(entry, demoId++));
      renderJournalTable();
    }
  });
  $("settingsSourceTabs").onclick = (e) => {
    const b = e.target.closest("[data-event-tab]");
    if (!b) return;
    journalTab = b.dataset.eventTab;
    journalTable.firstPage();
    renderEvents();
    if (journalTab === "diagnostics") {
      if (readOnly) loadVisibleJournal();
      loadInitialHealth();
    } else if (journalTab === "rules") loadInitialPolicy();
    else if (journalTab === "controls") {
      if (!readDenied("subscriptions")) loadSubscriptions();
    } else loadVisibleJournal();
    $("settingsSourceTabs")
      .querySelector(`[data-event-tab="${journalTab}"]`)
      ?.focus();
  };
  $("adminEventsSearch").oninput = $("adminEventsLevel").onchange = () => {
    journalTable.firstPage();
    renderJournalTable();
  };
  $("journalReset").onclick = () => {
    $("adminEventsSearch").value = "";
    $("adminEventsLevel").value = "";
    journalTab = "all";
    journalTable.firstPage();
    renderEvents();
    $("adminEventsSearch").focus();
  };
  $("adminLogsRefresh").onclick = async () => {
    if (!api) {
      renderJournalTable();
      notify(t("refreshed"));
      return;
    }
    const view = currentJournalWindow();
    const ok = await loadJournal();
    if (ok !== undefined)
      notify(ok ? l("Журнал обновлён", "Journal refreshed") : journalFailure(view), {
        kind: ok ? "success" : "error",
      });
  };
}
