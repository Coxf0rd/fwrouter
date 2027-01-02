import {
  confirmAction,
  showPending,
  showFieldError,
  restoreFocus,
} from "../core/interaction.js";
import { notify } from "../core/activity.js";
import { $, esc, icon } from "../core/dom.js";
import { tr as l } from "../core/i18n.js";
import { api, has, invalid, isObj, errorText, readOnly, recordRead } from "../core/backend.js";
import { na, stamp } from "../core/format.js";
import { facts } from "./components.js";

let snapshot = null,
  selected = null,
  busy = false,
  readFailed = false,
  results = null,
  pending = null,
  stale = false,
  changed = () => {};
const safe = (v) =>
  String(v ?? "").replace(
    /(?:https?|vless|vmess|trojan|ss):\/\/[^\s<>"']+/gi,
    "•••",
  );
const explain = (e) => safe(errorText(e));
const info = (v) => esc(typeof v === "string" && v.trim() ? safe(v) : na());
const stageNames = {
  ok: ["Успешно", "Succeeded", "green"],
  running: ["Выполняется", "Running", "warn"],
  failed: ["Ошибка", "Failed", "error"],
  unchanged: ["Без изменений", "Unchanged", "neutral"],
  skipped: ["Не выполнялось", "Not run", "neutral"],
  stale: ["Устарело", "Stale", "warn"],
  pending: ["Ожидает", "Pending", "warn"],
  unknown: ["Нет данных", "No data", "neutral"],
};
export function stageBadge(key) {
  const [r, e, c] = Object.hasOwn(stageNames, key)
    ? stageNames[key]
    : stageNames.unknown;
  return `<span class="badge ${c}">${l(r, e)}</span>`;
}
const stages = () => [
  [l("Данные источника", "Source data"), "data"],
  [l("Конфигурация", "Configuration"), "configuration"],
  [l("Применение в runtime", "Runtime application"), "runtime"],
];
const idOf = (r) => (typeof r?.id === "string" && r.id.trim() ? r.id : null);
const disabled = (method) =>
  busy || pending || stale || !has(method) || !snapshot ? "disabled" : "";
const drafts = new Map();
const savedSchedule = (r) => ({
  mode:
    r.schedule?.enabled === true
      ? "on"
      : r.schedule?.enabled === false
        ? "off"
        : "",
  raw:
    Number.isInteger(r.schedule?.intervalMinutes) &&
    r.schedule.intervalMinutes > 0
      ? String(r.schedule.intervalMinutes)
      : "",
});
const scheduleChanged = (r) =>
  !!drafts.get(r.id) &&
  JSON.stringify(drafts.get(r.id)) !== JSON.stringify(savedSchedule(r));
const button = (id, title, method, css = "") =>
  `<button type="button" class="btn ${css}" id="${id}" ${disabled(method)} title="${!has(method) ? l("Действие не поддерживается API", "Not supported by the API") : stale ? l("Сначала обновите данные", "Refresh data first") : ""}">${title}</button>`;
function stagesHtml(p) {
  return stages().map(([label, k]) => [label, stageBadge(p?.[k])]);
}
function summary() {
  if (!has("getSubscriptions"))
    return l(
      "Подключите API FWRouter, чтобы увидеть сохранённые подписки и управлять ими.",
      "Connect the FWRouter API to see and manage saved subscriptions.",
    );
  if (!snapshot)
    return l(
      "Источники пока не загружены.",
      "Sources have not been loaded yet.",
    );
  return scopeSummary(snapshot);
}
const sourceCount = (row) =>
  !(readOnly && stale) && Number.isSafeInteger(row.serverCount) && row.serverCount >= 0
    ? String(row.serverCount) : null;
const uncertainScope = ({ vpnAutoScope, vpnAutoSourceId }) =>
  readOnly && (stale || (vpnAutoScope?.kind === "all" && vpnAutoSourceId != null));
export function scopeSummary(data) {
  const unknown = l("Ограничение VPN-auto неизвестно", "VPN-auto scope is unknown");
  if (uncertainScope(data)) return unknown;
  const { sources, vpnAutoScope, vpnAutoSourceId } = data;
  const name = vpnAutoSourceId && sources.find((r) => r.id === vpnAutoSourceId)?.name;
  if (vpnAutoScope?.kind === "subscription" || vpnAutoSourceId)
    return l("VPN-auto ограничен: ", "VPN-auto limited to: ") +
      (name || vpnAutoScope?.name
        ? safe(name || vpnAutoScope.name)
        : l("имя источника неизвестно", "source name unknown"));
  return vpnAutoScope?.kind === "all" || vpnAutoSourceId === null
    ? l(
        "VPN-auto: без ограничения по источнику",
        "VPN-auto: not limited to one source",
      )
    : unknown;
}
function resultView() {
  if (!results) return "";
  const items = Array.isArray(results.items) ? results.items : [];
  return `<details class="tool-detail" open><summary class="card-footer"><strong>${l("Результат последней операции", "Latest operation result")}</strong>${icon("down", "chev")}</summary><div class="details-content stack">${items.length ? items.map((r) => `<div class="source-detail stack"><strong>${info(r.name)}</strong><dl class="tool-facts">${facts(stagesHtml(r.stages))}</dl>${r.error ? `<p class="note">${info(r.error)}</p>` : ""}</div>`).join("") : `<p class="note">${l("Отдельные результаты не переданы. Проверьте состояние источников.", "Per-source results were not returned. Check the source statuses.")}</p>`}</div></details>`;
}
const subscriptionFeedback = () => readFailed
  ? l("Не удалось обновить источники", "Could not refresh sources") +
    (stale ? " · " + l("данные устарели", "stale data") : "")
  : "";
export function renderSubscriptions() {
  const restore = restoreFocus($("settingsSubscriptionsPane"));
  $("subscriptionsSummary").textContent = summary();
  $("subscriptionsRead").disabled =
    busy || !!pending || !has("getSubscriptions");
  $("subscriptionsRead").hidden = !has("getSubscriptions");
  $("subscriptionFeedback").textContent = subscriptionFeedback();
  $("subscriptionResumeRow").hidden =
    !pending || busy || $("actionConfirm").open;
  showPending($("settingsSubscriptionsPane"), busy);
  $("subscriptionResume").disabled = !has("getSubscriptionOperation");
  $("subscriptionUrl").disabled = Boolean(disabled("addSubscription"));
  syncAdd();
  $("subscriptionsRefreshAll").disabled =
    Boolean(disabled("refreshSubscriptions")) || !snapshot?.sources.length;
  const rows = snapshot?.sources ?? [];
  const marker = (row) => {
    if (!readOnly) return stageBadge(row.stages?.data);
    return !uncertainScope(snapshot) && row.id === snapshot.vpnAutoSourceId
      ? `<span class="badge neutral">${l("Ограничение VPN-auto", "VPN-auto limit")}</span>`
      : "";
  };
  $("subscriptionsList").innerHTML = rows.length
    ? rows
        .map(
          (r, i) =>
            `<button type="button" class="source-option ${r.id === selected ? "is-active" : ""}" data-source="${i}" aria-pressed="${r.id === selected}"><strong>${info(r.name)}</strong><small>${l("Серверов: ", "Servers: ")}${sourceCount(r) ?? "—"}</small>${marker(r)}</button>`,
        )
        .join("")
    : `<p class="note">${snapshot && !(readOnly && stale) ? l("Нет сохранённых источников.", "No saved sources.") : na()}</p>`;
  const r = rows.find((r) => r.id === selected);
  if (readOnly) {
    const enabled = stale ? na() : r?.enabled === true ? l("Да", "Yes")
      : r?.enabled === false ? l("Нет", "No") : na();
    $("subscriptionDetail").innerHTML = r
      ? `<h4>${info(r.name)}</h4><dl class="tool-facts">${facts([
          [l("Источник включён", "Source enabled"), enabled],
          [l("Серверов в инвентаре", "Inventory servers"), sourceCount(r) ?? na()],
          [l("Последнее успешное обновление", "Last successful update"), na()],
        ])}</dl>`
      : "";
    restore();
    return;
  }
  const schedule = r ? (drafts.get(r.id) ?? savedSchedule(r)) : null;
  $("subscriptionDetail").innerHTML = r
    ? `<div class="stack"><h4>${info(r.name)}</h4>${r.maskedUrl ? `<div class="mono note">${esc(r.maskedUrl)}</div>` : ""}<dl class="tool-facts">${facts(
        [
          [l("Последняя попытка", "Last attempt"), esc(stamp(r.lastAttemptAt))],
          [
            l("Последнее обновление", "Last successful update"),
            esc(stamp(r.lastSuccessAt)),
          ],
          ...stagesHtml(r.stages),
          ...(r.lastError
            ? [[l("Причина ошибки", "Error details"), info(r.lastError)]]
            : []),
        ],
      )}</dl><div class="toolbar">${button("subscriptionRefreshOne", l("Обновить серверы", "Refresh servers"), "refreshSubscriptions")}${button("subscriptionApply", l("Применить изменения", "Apply changes"), "applySubscriptionChanges")}${button("subscriptionRemove", l("Удалить", "Remove"), "removeSubscription", "danger")}</div>
 <div class="stack"><label class="note"><input type="checkbox" id="sourceExclusive" ${r.id === snapshot.vpnAutoSourceId ? "checked" : ""} ${disabled("setVpnAutoSubscription")}> ${l("Использовать только эту подписку в VPN-auto", "Use only this subscription in VPN-auto")}</label>${r.id !== snapshot.vpnAutoSourceId && snapshot.vpnAutoSourceId ? `<span class="note">${l("Включение заменит текущее ограничение.", "Enabling replaces the current restriction.")}</span>` : ""}</div>
 <form class="form-grid" id="sourceSchedule"><label class="field"><span>${l("Автообновление", "Auto-refresh")}</span><select id="sourceAuto" class="input" ${disabled("setSubscriptionSchedule")}><option value="" ${!schedule.mode ? "selected" : ""} disabled>—</option><option value="on" ${schedule.mode === "on" ? "selected" : ""}>${l("Включено", "Enabled")}</option><option value="off" ${schedule.mode === "off" ? "selected" : ""}>${l("Выключено", "Disabled")}</option></select></label><label class="field"><span>${l("Интервал (мин)", "Interval (min)")}</span><input id="sourceInterval" class="input" type="number" min="1" step="1" value="${esc(schedule.raw)}" ${disabled("setSubscriptionSchedule")}></label><div class="wide"><button type="submit" class="btn" ${!scheduleChanged(r) ? "disabled" : disabled("setSubscriptionSchedule")}>${l("Сохранить расписание", "Save schedule")}</button> <button type="button" class="btn" id="sourceScheduleCancel" ${busy || !scheduleChanged(r) ? "disabled" : ""}>${l("Отмена", "Cancel")}</button></div></form>
 ${r.provider?.supported === true ? `<div class="source-detail stack"><h4>${l("Управление провайдером", "Provider management")}</h4><label class="note"><input type="checkbox" id="sourceProvider" ${r.provider.enabled === true ? "checked" : ""} ${disabled("setSubscriptionProvider")}> ${l("Подключить управление", "Enable provider management")}</label><div>${stageBadge(r.provider.status)} ${r.provider.message ? `<span class="note">${info(r.provider.message)}</span>` : ""}</div></div>` : ""}</div>`
    : `<p class="note">${snapshot ? l("Выберите или добавьте подписку.", "Select or add a subscription.") : na()}</p>`;
  const resultBox = $("subscriptionResults"),
    prev = resultBox.querySelector("details");
  const open = prev?.open ?? true;
  resultBox.innerHTML = resultView();
  if (resultBox.firstElementChild) resultBox.firstElementChild.open = open;
  restore();
}
async function read() {
  const data = await api.getSubscriptions();
  if (
    !Array.isArray(data?.sources) ||
    data.sources.some((r) => !idOf(r)) ||
    new Set(data.sources.map((r) => r.id)).size !== data.sources.length
  )
    throw invalid();
  snapshot = data;
  for (const id of drafts.keys())
    if (!data.sources.some((r) => r.id === id)) drafts.delete(id);
  if (!data.sources.some((r) => r.id === selected))
    selected = data.sources[0]?.id ?? null;
}
function syncAdd() {
  const input = $("subscriptionUrl");
  $("subscriptionAdd").disabled = input.disabled || !input.value.trim();
}
const delay = (ms) => new Promise((r) => setTimeout(r, ms));
const unknown = (message) => ({
  status: "unknown",
  message: message ?? l("Результат не подтверждён", "Result not confirmed"),
});
function emit(reply, quiet) {
  if (reply?.message && !quiet)
    notify(reply.message, {
      kind:
        reply.status === "success"
          ? "success"
          : reply.status === "error"
            ? "error"
            : "notice",
    });
  return reply;
}
async function execute(action, opts = {}) {
  if (
    !has("getSubscriptions") ||
    busy ||
    (!opts.resume && pending) ||
    (opts.resume && !pending)
  )
    return;
  if (opts.resume)
    opts = { ...pending.opts, quiet: opts.quiet ?? pending.opts.quiet };
  if (action && stale) return unknown();
  busy = true;
  renderSubscriptions();
  let response,
    actionError = "",
    actionUnknown = false;
  try {
    if (action || pending) {
      response = pending
        ? { state: "running", id: pending.id }
        : await action();
      if (["running", "queued"].includes(response?.state)) {
        if (typeof response.id !== "string" || !response.id.trim())
          throw invalid();
        pending = { id: response.id, opts };
        if (!has("getSubscriptionOperation"))
          return emit(
            unknown(
              l(
                "Статус операции недоступен",
                "Operation status is unavailable",
              ),
            ),
            opts.quiet,
          );
        for (let i = 0; i < 36; i++) {
          response = await api.getSubscriptionOperation(pending.id);
          if (["succeeded", "failed"].includes(response?.state)) {
            pending = null;
            break;
          }
          if (!["running", "queued"].includes(response?.state)) throw invalid();
          await delay(750);
        }
        if (pending)
          return emit(
            { ...unknown(), retryLabel: l("Проверить статус", "Check status") },
            opts.quiet,
          );
      }
      if (response?.ok === false || response?.state === "failed")
        actionError = explain(
          response.publicMessage ??
            response.error ??
            l("FWRouter отклонил действие", "FWRouter rejected the action"),
        );
      if (opts.report) {
        const failed = (
          Array.isArray(response?.items) ? response.items : []
        ).filter(
          (r) => r?.error || Object.values(r.stages ?? {}).includes("failed"),
        );
        results = failed.length ? { items: failed } : null;
        if (failed.length)
          actionError ||=
            safe(failed[0].error) ||
            l("Часть источников завершилась с ошибкой", "Some sources failed");
      }
    }
  } catch (e) {
    actionUnknown = true;
    actionError = explain(e);
  } finally {
    if (pending) {
      busy = false;
      renderSubscriptions();
    }
  }
  if (pending)
    return emit(
      {
        ...unknown(
          actionError
            ? l(
                "Не удалось прочитать статус: ",
                "Could not read operation status: ",
              ) + actionError
            : undefined,
        ),
        retryLabel: l("Проверить статус", "Check status"),
      },
      opts.quiet,
    );
  let refreshed = false;
  try {
    await read();
    refreshed = true;
    stale = false;
    readFailed = false;
    recordRead("subscriptions", null, loadSubscriptions);
  } catch (e) {
    if (recordRead("subscriptions", e, loadSubscriptions)) {
      snapshot = null;
      selected = null;
    }
    stale = !!snapshot;
    readFailed = true;
  }
  const confirmed =
    refreshed &&
    (opts.verify
      ? opts.verify(snapshot, response)
      : response?.state === "succeeded");
  let reply;
  if (!action && !opts.mutates)
    reply = refreshed ? { status: "success" } : unknown(subscriptionFeedback());
  else if (actionError && (!actionUnknown || !confirmed))
    reply = {
      status: actionUnknown ? "unknown" : "error",
      message: actionUnknown
        ? l("Результат не подтверждён", "Result not confirmed")
        : actionError,
    };
  else if (confirmed) {
    opts.after?.(response);
    reply = {
      status: "success",
      message: opts.message ?? l("Изменения подтверждены", "Changes confirmed"),
    };
  } else
    reply = unknown(
      l(
        "FWRouter не подтвердил изменение",
        "FWRouter has not confirmed the change",
      ),
    );
  busy = false;
  renderSubscriptions();
  if (opts.mutates) changed();
  return emit(reply, opts.quiet);
}
export function loadSubscriptions() {
  return execute(null, { quiet: true });
}
export function setupSubscriptions(onChange) {
  changed = onChange;
  $("subscriptionUrl").oninput = () => {
    showFieldError($("subscriptionUrl"), "");
    syncAdd();
  };
  $("subscriptionForm").addEventListener(
    "invalid",
    (e) => showFieldError(e.target, e.target.validationMessage),
    true,
  );
  $("actionConfirm").addEventListener("close", renderSubscriptions);
  $("subscriptionsRead").onclick = async () => {
    const outcome = await loadSubscriptions();
    if (outcome)
      notify(
        outcome.status === "success"
          ? l("Список подписок обновлён", "Subscription list refreshed")
          : outcome.message,
        { kind: outcome.status === "success" ? "success" : "error" },
      );
  };
  $("subscriptionResume").onclick = () =>
    execute(null, { resume: true, quiet: false });
  $("subscriptionForm").onsubmit = (e) => {
    e.preventDefault();
    if (disabled("addSubscription")) return;
    const input = $("subscriptionUrl");
    let url;
    try {
      url = new URL(input.value.trim());
      if (
        !["https:", "http:"].includes(url.protocol) ||
        url.hash ||
        url.username ||
        url.password
      )
        throw new Error();
    } catch {
      showFieldError(
        input,
        l(
          "Введите HTTP(S) URL без логина и фрагмента.",
          "Enter an HTTP(S) URL without credentials or a fragment.",
        ),
      );
      return;
    }
    const before = new Set(snapshot.sources.map((s) => s.id));
    execute(() => api.addSubscription({ url: url.href }), {
      verify: (s, r) =>
        s.sources.some((x) => x.id === idOf(r) || !before.has(x.id)),
      message: l("Подписка добавлена", "Subscription added"),
      mutates: true,
      after: (r) => {
        selected =
          idOf(r) ||
          snapshot.sources.find((x) => !before.has(x.id))?.id ||
          selected;
        input.value = "";
      },
    });
  };
  $("subscriptionsRefreshAll").onclick = () => {
    if (has("refreshSubscriptions"))
      execute(() => api.refreshSubscriptions(null), {
        mutates: true,
        report: true,
        verify: (s, r) =>
          r?.state === "succeeded" ||
          (r?.items?.length > 0 &&
            r.items.every((x) => ["ok", "unchanged"].includes(x.stages?.data))),
        message: l("Данные источников обновлены", "Source data refreshed"),
      });
  };
  $("subscriptionsList").onclick = (e) => {
    const b = e.target.closest("[data-source]");
    if (!b || !snapshot) return;
    selected = snapshot.sources[Number(b.dataset.source)]?.id;
    renderSubscriptions();
    $("subscriptionsList").querySelector("[aria-pressed=true]")?.focus();
  };
  $("subscriptionDetail").onclick = (e) => {
    const b = e.target.closest("button");
    const id = selected;
    if (!b || b.disabled || !id || busy) return;
    if (b.id === "subscriptionRefreshOne" && has("refreshSubscriptions"))
      execute(() => api.refreshSubscriptions([id]), {
        mutates: true,
        report: true,
        verify: (s, r) =>
          r?.state === "succeeded" ||
          (r?.items?.length > 0 &&
            r.items.every((x) => ["ok", "unchanged"].includes(x.stages?.data))),
        message: l("Данные источников обновлены", "Source data refreshed"),
      });
    if (b.id === "subscriptionApply" && has("applySubscriptionChanges"))
      execute(() => api.applySubscriptionChanges(id), {
        mutates: true,
        report: true,
        verify: (s, r) =>
          r?.items?.some((x) => x.stages?.runtime === "ok") ||
          (s.sources.find((x) => x.id === id)?.stages?.runtime === "ok" &&
            r?.state === "succeeded"),
        message: l("Настройки применены", "Settings applied"),
      });
    if (b.id === "sourceScheduleCancel") {
      drafts.delete(id);
      renderSubscriptions();
      return;
    }
    if (b.id === "subscriptionRemove" && has("removeSubscription")) {
      const row = snapshot.sources.find((r) => r.id === id);
      if (!row) return;
      const options = {
        mutates: true,
        quiet: true,
        verify: (s) => !s.sources.some((r) => r.id === id),
        message: l("Подписка удалена", "Subscription deleted"),
      };
      confirmAction({
        object: safe(row.name),
        description: l(
          "Подписка будет удалена. Связанные серверы обработает FWRouter.",
          "The subscription will be deleted. FWRouter will handle associated servers.",
        ),
        trigger: b,
        perform: async () => {
          if (pending) return execute(null, { resume: true });
          if (stale) {
            const reply = await loadSubscriptions();
            if (reply?.status !== "success")
              return {
                ...unknown(subscriptionFeedback()),
                retryLabel: l("Проверить статус", "Check status"),
              };
          }
          if (!snapshot.sources.some((r) => r.id === id))
            return { status: "success", message: options.message };
          const reply = await execute(
            () => api.removeSubscription(id),
            options,
          );
          return reply?.status === "unknown" && stale
            ? { ...reply, retryLabel: l("Проверить статус", "Check status") }
            : reply;
        },
      });
    }
  };
  $("subscriptionDetail").onchange = (e) => {
    const id = selected;
    if (!id || busy) return;
    if (e.target.id === "sourceExclusive" && has("setVpnAutoSubscription")) {
      const target = e.target.checked ? id : null;
      execute(() => api.setVpnAutoSubscription(target), {
        mutates: true,
        verify: (s) => s.vpnAutoSourceId === target,
      });
    }
    if (e.target.id === "sourceProvider" && has("setSubscriptionProvider")) {
      const enabled = e.target.checked;
      execute(() => api.setSubscriptionProvider(id, { enabled }), {
        mutates: true,
        verify: (s) =>
          s.sources.find((r) => r.id === id)?.provider?.enabled === enabled,
      });
    }
  };
  $("subscriptionDetail").oninput = (e) => {
    if (!["sourceAuto", "sourceInterval"].includes(e.target.id) || !selected)
      return;
    showFieldError(e.target, "");
    drafts.set(selected, {
      mode: $("sourceAuto").value,
      raw: $("sourceInterval").value,
    });
    const row = snapshot.sources.find((r) => r.id === selected),
      dirty = scheduleChanged(row);
    $("sourceSchedule").querySelector("[type=submit]").disabled =
      !dirty || Boolean(disabled("setSubscriptionSchedule"));
    $("sourceScheduleCancel").disabled = !dirty || busy;
  };
  $("subscriptionDetail").addEventListener(
    "invalid",
    (e) => showFieldError(e.target, e.target.validationMessage),
    true,
  );
  $("subscriptionDetail").onsubmit = (e) => {
    e.preventDefault();
    const id = selected;
    if (!id || busy || !has("setSubscriptionSchedule")) return;
    const mode = $("sourceAuto").value,
      raw = $("sourceInterval").value,
      intervalMinutes = raw ? Number(raw) : null;
    if (
      !mode ||
      (mode === "on" &&
        (!Number.isInteger(intervalMinutes) || intervalMinutes < 1))
    ) {
      showFieldError(
        !mode ? $("sourceAuto") : $("sourceInterval"),
        l(
          "Выберите режим и корректный интервал.",
          "Choose a mode and a valid interval.",
        ),
      );
      return;
    }
    execute(
      () =>
        api.setSubscriptionSchedule(id, {
          enabled: mode === "on",
          intervalMinutes,
        }),
      {
        mutates: true,
        verify: (s) => {
          const v = s.sources.find((r) => r.id === id)?.schedule;
          return (
            v?.enabled === (mode === "on") &&
            (mode === "off" || v?.intervalMinutes === intervalMinutes)
          );
        },
        after: () => drafts.delete(id),
      },
    );
  };
}
