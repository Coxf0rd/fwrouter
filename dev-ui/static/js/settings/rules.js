import { notify } from "../core/activity.js";
import { showPending } from "../core/interaction.js";
import { $, esc } from "../core/dom.js";
import { tr as l } from "../core/i18n.js";
import { api, has, isObj, invalid, errorText, readOnly, readDenied, recordRead } from "../core/backend.js";
import { na, absent, stamp, text, number } from "../core/format.js";
import { label, badgeOf, facts, detail, updateDetails } from "./components.js";
let policy = null,
  policyBusy = false,
  refilterBusy = false,
  jobId = null,
  job = null,
  policyError = "",
  jobError = "",
  rawDirty = false,
  ruleBusy = false,
  policyLoaded = false;
const ruleKeys = {
  protected: ["Защищённые сети", "Protected networks"],
  manual: ["Ручные правила", "Manual rules"],
  directList: ["Direct-список", "Direct list"],
  vpnList: ["VPN-список", "VPN list"],
  staticDirect: ["Статические Direct-правила", "Static direct rules"],
  default: ["Правило по умолчанию", "Default rule"],
};
const outcomes = {
  ok: ["Успешно", "Succeeded", "green"],
  failed: ["Ошибка", "Failed", "error"],
  pending: ["Выполняется", "Running", "warn"],
  skipped: ["Не выполнялось", "Not run", "neutral"],
  unknown: ["Нет данных", "No data", "neutral"],
};
const updateResults = {
  reconciled: ["Применение подтверждено при обновлении", "Application confirmed at update time", "green"],
  saved: ["Сохранено, применение не подтверждено", "Saved, application unconfirmed", "warn"],
  unchanged: ["Без изменений", "No changes", "neutral"],
  failed: outcomes.failed,
  cancelled: ["Отменено", "Cancelled", "neutral"],
  unknown: outcomes.unknown,
};
const cfgStates = {
  saved: ["Сохранена", "Saved", "green"],
  missing: ["Отсутствует", "Missing", "neutral"],
  invalid: ["Некорректна", "Invalid", "error"],
  unknown: outcomes.unknown,
};
const runtimeStates = {
  applied: ["Применено", "Applied", "green"],
  notApplied: ["Не применено", "Not applied", "warn"],
  partial: ["Частично применено", "Partially applied", "warn"],
  failed: outcomes.failed,
  unknown: outcomes.unknown,
};
const phaseKeys = {
  download: ["Загрузка", "Download"],
  validation: ["Валидация", "Validation"],
  generation: ["Генерация", "Generation"],
  apply: ["Применение", "Application"],
  verify: ["Проверка результата", "Verification"],
};
function savedDefaultDecision(group) {
  if (policyBusy || policyError || group.configuration !== "saved") return null;
  return group.decision === "DIRECT" || group.decision === "VPN" ? group.decision : null;
}
function groupStatus(key, group, savedDefault) {
  if (key === "protected") return l("Встроенное правило", "Built-in rule");
  if (key === "default") return savedDefault
    ? l("Выбор по умолчанию сохранён", "Default choice saved")
    : l("Сохранение не подтверждено", "Save unconfirmed");
  return group.configuration === "saved"
    ? l("Сохранено по данным группы", "Saved according to group metadata")
    : na();
}
function policyFailure() {
  if (!readOnly) return l("Не удалось обновить политику: ", "Could not refresh policy: ") + policyError;
  return readDenied("rules") ? l("Сведения недоступны.", "Details unavailable.")
    : l("Не удалось обновить политику.", "Could not refresh policy.");
}
export function renderPolicy() {
  const r = job?.refilter ?? policy?.refilter;
  const phases = job?.phases ?? r?.phases ?? {};
  const err = job?.error || r?.lastError;
  const errorStr = typeof err === "string" ? err : err?.message;
  $("refilterSummary").textContent = !(
    has("getRules") || has("startRefilterUpdate")
  )
    ? absent()
    : readOnly
      ? l("Результат последнего полного обновления. Текущее применение правил не проверялось.", "Last full update result. Current enforcement was not checked.")
      : l(
        "Источник, этапы и фактическое применение.",
        "Source, phases and runtime application.",
      );
  $("refilterFacts").innerHTML = readOnly ? facts([
    [l("Результат обновления правил", "Rule update outcome"),
      badgeOf(updateResults, !policyError && typeof r?.lastUpdate === "string" ? r.lastUpdate : "unknown")],
  ]) : facts([
    [l("Источник правил", "Rule source"), text(r?.source)],
    [l("Последняя попытка", "Last attempt"), esc(stamp(r?.lastAttemptAt))],
    [
      l("Успешное обновление", "Last successful update"),
      esc(stamp(r?.lastSuccessAt)),
    ],
    [
      l("Сохранённая конфигурация", "Saved configuration"),
      badgeOf(cfgStates, r?.configuration),
    ],
    [
      l("Фактическое применение", "Runtime application"),
      badgeOf(runtimeStates, r?.runtime),
    ],
    ...Object.entries(phaseKeys).map(([k, v]) => [
      label(v),
      badgeOf(
        outcomes,
        typeof phases[k] === "string" ? phases[k] : phases[k]?.status,
      ) +
        (phases[k]?.detail
          ? ` <span class="note">${text(phases[k].detail)}</span>`
          : ""),
    ]),
    ...(errorStr
      ? [[l("Последняя ошибка", "Last error"), text(errorStr)]]
      : []),
  ]);
  const messages = [];
  if (jobId && !refilterBusy)
    messages.push(
      l(
        "Статус операции не подтверждён. Проверьте её снова.",
        "Operation status is unconfirmed. Check it again.",
      ),
    );
  if (jobError && jobId) messages.push(jobError);
  if (policyError)
    messages.push(
      policyFailure() +
        (policy ? l(" · устаревшие данные", " · stale data") : ""),
    );
  $("refilterProgress").textContent = messages.join("\n");
  const update = $("updateRefilter");
  update.hidden = readOnly;
  $("rulesEditorLink").hidden = !readOnly;
  $("rawRulesEditor").hidden = readOnly;
  if (readOnly) $("rulesHeading").textContent = l("Правила по снимку", "Rules in snapshot");
  update.disabled =
    refilterBusy ||
    ruleBusy ||
    (!jobId && !!policyError) ||
    !has("startRefilterUpdate") ||
    !has("getRefilterOperation");
  update.title =
    !has("startRefilterUpdate") || !has("getRefilterOperation")
      ? l("Требуется API обновления правил", "Rule update API required")
      : policyError && !jobId
        ? l("Сначала обновите политику", "Refresh policy first")
        : "";
  update.querySelector("span").textContent =
    jobId && !refilterBusy
      ? l("Проверить операцию", "Check operation")
      : l("Обновить правила", "Update rules");
  showPending(update, refilterBusy);
  showPending($("refreshPolicy"), policyBusy);
  $("refreshPolicy").disabled = policyBusy || !has("getRules");
  updateDetails(
    $("rulesPolicyView"),
    Object.entries(ruleKeys)
      .map(([k, name]) => {
        const g = policy?.groups?.[k];
        if (readOnly) {
          if (!isObj(g)) return "";
          const savedDefault = k === "default" ? savedDefaultDecision(g) : null;
          const decision = k === "default" ? text(savedDefault) : text(g.decision === "unknown" ? null : g.decision);
          const caption = k === "default" ? l("Сохранённый выбор: ", "Saved choice: ") : l("Решение: ", "Decision: ");
          return detail(k, label(name), caption + decision,
            `<span class="badge neutral">${esc(groupStatus(k, g, savedDefault))}</span>`,
            `<dl class="tool-facts">${facts([
              [l("Источник", "Source"), text(g.source)],
              [l("Назначения", "Targets"), number(g.count)],
            ])}</dl>`);
        }
        const caption = [
          `${l("Источник", "Source")}: ${text(g?.source)}`,
          `${l("Назначения", "Targets")}: ${number(g?.count)}`,
          `${l("Решение", "Decision")}: ${text(g?.decision)}`,
        ].join(" · ");
        const list =
          Array.isArray(g?.objects) && g.objects.length
            ? `<ul class="reason-list">${g.objects.map((o) => `<li><div class="split"><strong>${text(o?.target)}</strong><span class="badge neutral">${text(o?.decision)}</span></div>${o?.reason ? `<p class="note">${text(o.reason)}</p>` : ""}</li>`).join("")}</ul>`
            : `<p class="note">${l("Решения по объектам не переданы.", "No per-target decisions reported.")}</p>`;
        return detail(
          k,
          label(name),
          caption,
          badgeOf(runtimeStates, g?.runtime),
          `<dl class="tool-facts">${facts([[l("Сохранённая конфигурация", "Saved configuration"), badgeOf(cfgStates, g?.configuration)]])}</dl>${list}`,
        );
      })
      .join(""),
  );
  const raw = $("rulesText");
  if (!rawDirty)
    raw.value = !readOnly && typeof policy?.rawRules === "string" ? policy.rawRules : "";
  raw.placeholder = na();
  raw.readOnly =
    !policy ||
    !!policyError ||
    policyBusy ||
    (!has("saveRawRules") && !has("applyRawRules")) ||
    ruleBusy ||
    refilterBusy ||
    !!jobId;
  $("rulesSave").hidden = !has("saveRawRules");
  $("rulesRefresh").hidden = !has("applyRawRules");
  $("rulesSave").disabled = raw.readOnly || !rawDirty;
  $("rulesRefresh").disabled = raw.readOnly;
  $("rulesCancel").disabled = !rawDirty || ruleBusy;
  $("rulesCancel").hidden = $("rulesSave").hidden && $("rulesRefresh").hidden;
  showPending($("rulesSave"), ruleBusy === "saveRawRules");
  showPending($("rulesRefresh"), ruleBusy === "applyRawRules");
}
export async function loadPolicy() {
  if (!has("getRules") || policyBusy) return;
  policyBusy = true;
  if (!readOnly) policyError = "";
  renderPolicy();
  try {
    const data = await api.getRules();
    if (!isObj(data?.groups)) throw invalid();
    policy = data;
    policyError = "";
    policyLoaded = true;
    recordRead("rules", null, loadPolicy);
    return true;
  } catch (e) {
    if (recordRead("rules", e, loadPolicy)) {
      policyError = true;
      policy = null;
      policyLoaded = false;
      rawDirty = false;
    } else policyError = readOnly || errorText(e);
    return false;
  } finally {
    policyBusy = false;
    renderPolicy();
  }
}
const delay = (ms) => new Promise((r) => setTimeout(r, ms));
async function updateRefilter() {
  if (
    refilterBusy ||
    ruleBusy ||
    (!jobId && !!policyError) ||
    !has("startRefilterUpdate") ||
    !has("getRefilterOperation")
  )
    return;
  refilterBusy = true;
  jobError = "";
  renderPolicy();
  try {
    if (!jobId) {
      job = null;
      const started = await api.startRefilterUpdate();
      if (started?.state === "failed" || started?.ok === false) {
        notify(
          started.publicMessage ??
            started.error ??
            l("Обновление отклонено", "Update rejected"),
          { kind: "error" },
        );
        return;
      }
      if (typeof started?.id !== "string" || !started.id.trim())
        throw invalid();
      jobId = started.id;
    }
    for (let i = 0; i < 60; i++) {
      const reply = await api.getRefilterOperation(jobId);
      if (
        !isObj(reply) ||
        !["queued", "running", "succeeded", "failed"].includes(reply.state)
      )
        throw invalid();
      job = reply;
      renderPolicy();
      if (["succeeded", "failed"].includes(reply.state)) {
        jobId = null;
        const refreshed = await loadPolicy();
        if (reply.state === "failed") {
          notify(
            typeof reply.error === "string"
              ? reply.error
              : (reply.error?.message ??
                  l("Ошибка обновления правил", "Rules update failed")),
            { kind: "error" },
          );
        } else if (
          refreshed &&
          ![...Object.values(reply.phases ?? {})].some(
            (p) => p === "failed" || p?.status === "failed",
          ) &&
          (reply.refilter?.runtime ?? policy.refilter?.runtime) === "applied"
        )
          notify(l("Правила обновлены", "Rules updated"));
        else
          notify(
            l(
              "Применение правил не подтверждено",
              "Rule application not confirmed",
            ),
            { kind: "notice" },
          );
        break;
      }
      await delay(1000);
    }
    if (jobId)
      jobError = l(
        "Операция всё ещё не подтверждена. Проверьте её статус.",
        "Operation still unconfirmed. Check its status.",
      );
  } catch (e) {
    jobError = errorText(e);
    if (!jobId) {
      await loadPolicy();
      notify(
        l("Результат запуска не подтверждён", "Start result was not confirmed"),
        { kind: "notice" },
      );
    }
  } finally {
    if (jobId && jobError)
      notify(
        l(
          "Результат не подтверждён. Проверьте ту же операцию",
          "Result not confirmed. Check the same operation",
        ),
        { kind: "notice" },
      );
    refilterBusy = false;
    renderPolicy();
  }
}
async function rawAction(method) {
  if (
    !has(method) ||
    $("rulesText").readOnly ||
    (method === "saveRawRules" && !rawDirty)
  )
    return;
  const draft = $("rulesText").value;
  ruleBusy = method;
  renderPolicy();
  let response,
    failed = false;
  try {
    response = await api[method](draft);
  } catch {
    failed = true;
  }
  try {
    const refreshed = await loadPolicy(),
      save = method === "saveRawRules";
    const rejected = response?.ok === false || response?.state === "failed";
    if (rejected)
      notify(
        response.publicMessage ??
          response.error ??
          l("Правила отклонены", "Rules rejected"),
        { kind: "error" },
      );
    else if (
      refreshed &&
      (save
        ? policy.rawRules === draft
        : !failed &&
          response?.state === "succeeded" &&
          policy.rawRules === draft)
    ) {
      rawDirty = false;
      notify(
        save
          ? l("Правила сохранены", "Rules saved")
          : l("Правила применены", "Rules applied"),
      );
    } else
      notify(
        l("Изменение правил не подтверждено", "Rule change not confirmed"),
        { kind: "notice" },
      );
  } finally {
    ruleBusy = false;
    renderPolicy();
  }
}
export function loadInitialPolicy() {
  if (!policyLoaded && !readDenied("rules")) loadPolicy();
}
export function setupRules() {
  $("refreshPolicy").onclick = async () => {
    const ok = await loadPolicy();
    if (ok !== undefined)
      notify(ok ? l("Политика обновлена", "Policy refreshed") : policyFailure(), {
        kind: ok ? "success" : "error",
      });
  };
  $("updateRefilter").onclick = updateRefilter;
  $("rulesText").oninput = () => {
    rawDirty = $("rulesText").value !== (policy?.rawRules ?? "");
    $("rulesSave").disabled = !rawDirty || $("rulesText").readOnly;
    $("rulesCancel").disabled = !rawDirty;
  };
  $("rulesCancel").onclick = () => {
    rawDirty = false;
    renderPolicy();
    $("rulesText").focus();
  };
  $("rulesSave").onclick = () => rawAction("saveRawRules");
  $("rulesRefresh").onclick = () => rawAction("applyRawRules");
}
