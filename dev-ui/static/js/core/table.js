import { $, esc, icon } from "./dom.js";
import { tr as l } from "./i18n.js";
import { state } from "./state.js";

const collators = new Map();
function collator(locale) {
  if (!collators.has(locale))
    collators.set(
      locale,
      new Intl.Collator(locale, { numeric: true, sensitivity: "base" }),
    );
  return collators.get(locale);
}
const valueText = (x) => (typeof x === "string" && x.trim() ? x : null);
const normalize = (value, type) => {
  if (type === "number")
    return typeof value === "number" && Number.isFinite(value) ? value : null;
  if (type === "date") {
    const n =
      typeof value === "number"
        ? value
        : typeof value === "string" && value.trim()
          ? Date.parse(value)
          : NaN;
    return Number.isFinite(n) ? n : null;
  }
  return valueText(value);
};
export function orderRows(rows, column, direction, locale = state.locale) {
  if (!column?.sort || !direction) return rows;
  const cmp = collator(locale);
  return rows
    .map((row, index) => ({
      row,
      index,
      key: normalize(column.sort(row), column.type),
    }))
    .sort((a, b) => {
      if (a.key === null || b.key === null)
        return a.key === b.key ? a.index - b.index : a.key === null ? 1 : -1;
      const difference =
        typeof a.key === "number" ? a.key - b.key : cmp.compare(a.key, b.key);
      return difference * (direction === "desc" ? -1 : 1) || a.index - b.index;
    })
    .map((x) => x.row);
}
export const searchable = (fields, query, locale = state.locale) => {
  const canonical = (v) =>
    String(v ?? "")
      .normalize("NFKC")
      .toLocaleLowerCase(locale);
  const text = fields.map(canonical).join(" ");
  return canonical(query)
    .trim()
    .split(/\s+/)
    .every((part) => text.includes(part));
};
export const clipped = (value, cls = "") =>
  typeof value === "string" && value.trim()
    ? `<span class="table-clip ${cls}" title="${esc(value)}">${esc(value)}</span>`
    : "—";
const caption = (value) => (typeof value === "function" ? value() : value);
const textFor = (phase) =>
  phase === "loading"
    ? l("Загрузка данных…", "Loading data…")
    : phase === "error"
      ? l("Не удалось загрузить данные", "Could not load data")
      : phase === "unavailable"
        ? l("Источник данных не подключён", "Data source is not connected")
        : l("Нет записей", "No records");

// One controller per logical table. Its query, filters and sort outlive replacement snapshots.
export function createTable({
  id,
  label,
  columns,
  renderRow,
  search,
  filters = [],
  pageSize = 20,
  minRowsForControls = 0,
  onRender,
}) {
  let options = { rows: [], phase: "idle" },
    sort = null,
    query = "",
    page = 0,
    shownPage = 0;
  const activeFilters = Object.create(null);
  let host, bar, pager;
  function init() {
    host = $(id);
    pager = document.createElement("div");
    pager.className = "table-pagination";
    host.after(pager);
    if (search || filters.length) {
      bar = document.createElement("div");
      bar.className = "data-table-tools";
      host.before(bar);
    }
    host.addEventListener("click", (e) => {
      const button = e.target.closest("[data-table-sort]");
      if (!button) return;
      const key = button.dataset.tableSort;
      sort =
        sort?.key === key
          ? sort.dir === "asc"
            ? { key, dir: "desc" }
            : null
          : { key, dir: "asc" };
      page = 0;
      draw();
    });
    pager.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-table-page]");
      if (!btn) return;
      page = shownPage + Number(btn.dataset.tablePage);
      draw();
    });
    if (bar) {
      bar.addEventListener("input", (e) => {
        if (e.target.matches("[data-table-search]")) {
          query = e.target.value;
          page = 0;
          draw();
        }
      });
      bar.addEventListener("change", (e) => {
        if (Object.hasOwn(e.target.dataset, "tableFilter")) {
          activeFilters[e.target.dataset.tableFilter] = e.target.value;
          page = 0;
          draw();
        }
      });
      bar.addEventListener("click", (e) => {
        if (!e.target.closest("[data-table-reset]")) return;
        query = "";
        for (const f of filters) delete activeFilters[f.key];
        page = 0;
        draw();
        bar.querySelector("[data-table-search]")?.focus();
      });
    }
  }
  function draw() {
    const {
      rows = [],
      phase = "idle",
      stale = false,
      externalFiltered = false,
    } = options;
    const cols = typeof columns === "function" ? columns() : columns;
    const filtered = Boolean(
      query.trim() ||
      Object.values(activeFilters).some(Boolean) ||
      externalFiltered,
    );
    const matching = rows.filter(
      (row) =>
        (!search || searchable(search(row), query)) &&
        filters.every(
          (f) => !activeFilters[f.key] || f.test(row, activeFilters[f.key]),
        ),
    );
    const ordered = orderRows(
      matching,
      cols.find((c) => c.key === sort?.key),
      sort?.dir,
    );
    const count = Math.ceil(ordered.length / pageSize);
    // A pending snapshot may temporarily hide every match for an activity filter.
    shownPage = Math.max(0, Math.min(page, Math.max(0, count - 1)));
    if (!options.preservePage) page = shownPage;
    const showing = ordered.slice(shownPage * pageSize, (shownPage + 1) * pageSize);
    if (bar) {
      bar.hidden =
        rows.length < minRowsForControls &&
        !query &&
        !Object.values(activeFilters).some(Boolean);
      // Keep input nodes intact on every keystroke and snapshot refresh.
      if (bar.dataset.locale !== state.locale) {
        bar.dataset.locale = state.locale;
        bar.innerHTML = `${search ? `<label class="table-search">${icon("sliders")}<input type="search" class="input" data-table-search aria-label="${l("Поиск в таблице", "Search table")}" placeholder="${l("Поиск…", "Search…")}" value="${esc(query)}"></label>` : ""}${filters
          .map(
            (f) =>
              `<select class="input table-filter" data-table-filter="${f.key}" aria-label="${esc(caption(f.label))}"><option value="">${esc(caption(f.label))}</option>${f
                .options()
                .map(
                  ([key, title]) =>
                    `<option value="${esc(key)}" ${key === activeFilters[f.key] ? "selected" : ""}>${esc(title)}</option>`,
                )
                .join("")}</select>`,
          )
          .join(
            "",
          )}<button type="button" class="btn table-reset" data-table-reset>${l("Сбросить", "Reset")}</button>`;
      } else if (
        search &&
        bar.querySelector("[data-table-search]").value !== query
      )
        bar.querySelector("[data-table-search]").value = query;
      for (const f of filters)
        bar.querySelector(`[data-table-filter="${f.key}"]`).value =
          activeFilters[f.key] || "";
      bar.querySelector("[data-table-reset]").disabled =
        !query && !Object.values(activeFilters).some(Boolean);
    }
    const focus = document.activeElement;
    const focusKey = host.contains(focus)
      ? focus.dataset.tableSort !== undefined
        ? `sort:${focus.dataset.tableSort}`
        : focus.dataset.focusKey
      : null;
    const pageKey = pager.contains(focus) ? focus.dataset.tablePage : undefined;
    const scroll = host.scrollLeft;
    const thead = cols
      .map((col) => {
        const active = sort?.key === col.key,
          name = esc(caption(col.label));
        return `<th scope="col"${active ? ` aria-sort="${sort.dir === "asc" ? "ascending" : "descending"}"` : ""}${col.numeric ? ' class="table-number"' : ""}>${col.sort ? `<button type="button" class="sort-header${active ? " is-sorted" : ""}" data-table-sort="${col.key}"><span>${name}</span><span class="sort-mark" aria-hidden="true">${active ? (sort.dir === "asc" ? "↑" : "↓") : "↕"}</span></button>` : name}</th>`;
      })
      .join("");
    const empty =
      phase === "loading" ||
      (phase === "error" && !stale) ||
      phase === "unavailable"
        ? textFor(phase)
        : filtered
          ? l("Ничего не найдено", "No matches found")
          : textFor(phase);
    host.setAttribute("aria-busy", phase === "loading");
    host.innerHTML = `<table class="${options.className ?? "device-table"}" aria-label="${esc(caption(label))}"><thead><tr>${thead}</tr></thead><tbody>${showing.map(renderRow).join("") || `<tr><td colspan="${cols.length}" class="empty">${esc(empty)}</td></tr>`}</tbody></table>`;
    host.scrollLeft = scroll;
    pager.hidden = count < 2;
    pager.innerHTML =
      count < 2
        ? ""
        : `<span class="mono">${shownPage * pageSize + 1}–${shownPage * pageSize + showing.length} / ${ordered.length}</span><div><button type="button" class="btn icon-btn" data-table-page="-1" aria-label="${l("Предыдущая страница", "Previous page")}" ${shownPage === 0 ? "disabled" : ""}>‹</button> <button type="button" class="btn icon-btn" data-table-page="1" aria-label="${l("Следующая страница", "Next page")}" ${shownPage + 1 >= count ? "disabled" : ""}>›</button></div>`;
    if (focusKey) {
      const next = [
        ...host.querySelectorAll("[data-table-sort],[data-focus-key]"),
      ].find(
        (el) =>
          (el.dataset.tableSort !== undefined
            ? `sort:${el.dataset.tableSort}`
            : el.dataset.focusKey) === focusKey,
      );
      if (next && !next.disabled) next.focus({ preventScroll: true });
    } else if (pageKey !== undefined) {
      (
        pager.querySelector(`[data-table-page="${pageKey}"]:not(:disabled)`) ??
        pager.querySelector("button:not(:disabled)")
      )?.focus({ preventScroll: true });
    }
    onRender?.({ count: ordered.length, total: rows.length, filtered, stale });
  }
  return {
    update(next) {
      if (!host) init();
      options = next;
      draw();
    },
    clearSearch() {
      query = "";
      page = 0;
      const input = bar?.querySelector("[data-table-search]");
      if (input) input.value = input.defaultValue = "";
    },
    firstPage() {
      page = 0;
    },
    resetSort() {
      sort = null;
      page = 0;
    },
  };
}
