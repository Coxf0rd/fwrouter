// Domain-state renderers for Settings routing and diagnostics views.
(function () {
  const { escapeHtml, translateBackendMessage } = window.FwrouterUI;
  const t = (key, params) => window.FwrouterI18n?.t(key, params) || key;
  const {
    settingsModeLabel,
    domainCategoryLabel,
    subjectDomainCategory,
    implementationLabel,
    presentationState,
    presentationLevelClass,
  } = window.FwrouterLabels;
  const freshnessFor = (...args) => window.FwrouterSettingsEvents?.freshnessFor?.(...args) || {
    state: "unknown",
    text: "",
    title: "",
  };

  function routingDestinationFor(subject) {
    const effective = subject?.effective || {};
    const mode = String(effective.mode || subject?.intent?.mode || "").toLowerCase();
    if (effective.selected_server_id) return t("routing.policy.destination.selected_vpn_path");
    if (mode === "vpn" || effective.dataplane_path === "vpn") return t("routing.policy.destination.vpn_path");
    if (mode === "selective" || effective.dataplane_path === "selective") return t("routing.policy.destination.policy_match");
    if (mode === "disabled") return t("routing.policy.destination.disabled");
    return t("routing.policy.destination.direct");
  }

  function isEmergencyDirect(subject) {
    return subject?.effective?.mode === "direct" && subject.effective.mode_source === "emergency_direct";
  }

  function routingReasonFor(subject, routing) {
    if (isEmergencyDirect(subject)) {
      return t("routing.policy.reason.provider_emergency_direct");
    }
    const reason = subject?.reason || {};
    const code = String(reason.code || reason.mode_source || "").toLowerCase();
    if (code && code !== "provider_emergency_direct" && code !== "emergency_direct") {
      const key = `routing.policy.reason.${code}`;
      const translated = t(key);
      if (translated !== key) return translated;
    }
    const globalMode = String(routing?.effective?.desired_global_mode || routing?.intent?.mode || "").toLowerCase();
    if (globalMode) return t("routing.policy.reason.global_mode", { mode: settingsModeLabel(globalMode) });
    return t("routing.policy.reason.state_projection");
  }

  function rulesSummaryFromPayload(payload) {
    return payload?.rulesSummary || payload?.rules?.legacy?.raw || payload?.rules?.rules?.legacy?.raw || {};
  }

  function formatLocaleNumber(value) {
    return Number(value || 0).toLocaleString(window.FwrouterI18n?.locale?.() || "ru-RU");
  }

  function sourceLabel(source) {
    const key = `routing.rules.source.${String(source || "").toLowerCase()}`;
    const label = t(key);
    return label !== key ? label : String(source || t("routing.rules.source.unknown"));
  }

  function ruleDestination(rule) {
    const value = String(rule?.value || "").trim();
    if (!value) return t("routing.rules.destination.all");
    const kind = String(rule?.kind || rule?.match || "").toLowerCase();
    if (kind.includes("domain_suffix")) return t("routing.rules.destination.domain_suffix", { value });
    if (kind.includes("domain")) return t("routing.rules.destination.domain", { value });
    if (kind.includes("cidr")) return t("routing.rules.destination.network", { value });
    return value;
  }

  function ruleReason(rule) {
    if (Array.isArray(rule?.actions) && rule.actions.length) {
      return rule.actions.map((action) => settingsModeLabel(action)).join(" · ");
    }
    const parts = [
      sourceLabel(rule?.source),
      rule?.line ? t("routing.rules.line", { line: rule.line }) : "",
      rule?.match ? String(rule.match) : "",
    ].filter(Boolean);
    return parts.join(" · ");
  }

  function ruleRowsFromSummary(summary) {
    const rows = [];
    const manualRules = summary?.manual?.active_validation?.rules || summary?.manual?.draft_validation?.rules || [];
    if (manualRules.length) {
      const actions = [...new Set(manualRules.map((rule) => String(rule.action || "").toUpperCase()).filter(Boolean))];
      rows.push({
        source: "manual",
        value: t("routing.rules.destination.count", { count: formatLocaleNumber(manualRules.length) }),
        action: actions.length === 1 ? actions[0] : t("routing.rules.action.mixed"),
        actions,
        kind: "ruleset",
        match: t("routing.rules.manual.scope"),
        count: manualRules.length,
      });
    }

    const metadata = Array.isArray(summary?.metadata) ? summary.metadata : [];
    metadata.forEach((item) => {
      const type = String(item.ruleset_type || item.ruleset_id || "").toLowerCase();
      if (!type || type === "manual" || type === "effective") return;
      const count = Number(item.metadata_json?.count || item.metadata_json?.effective_counts?.total || 0);
      rows.push({
        source: type,
        value: count ? t("routing.rules.destination.count", { count: formatLocaleNumber(count) }) : "",
        action: type.includes("vpn") ? "VPN" : "DIRECT",
        kind: "ruleset",
        match: "ruleset",
        count,
      });
    });

    const effectiveCounts = summary?.metadata
      ?.find?.((item) => String(item.ruleset_type || "") === "effective")
      ?.metadata_json?.effective_counts || summary?.manual?.effective?.effective_counts || {};
    const protectedCount = Number(effectiveCounts.protected || 0);
    if (protectedCount && !rows.some((row) => String(row.source) === "protected")) {
      rows.unshift({
        source: "protected",
        value: t("routing.rules.destination.count", { count: formatLocaleNumber(protectedCount) }),
        action: "DIRECT",
        kind: "ruleset",
        match: "protected",
        count: protectedCount,
      });
    }

    const defaultAction = String(summary?.state?.selective_default || summary?.manual?.effective?.default_action || "").toUpperCase();
    if (defaultAction) {
      rows.push({
        source: "selective_default",
        value: t("routing.rules.destination.unmatched"),
        action: defaultAction,
        kind: "default",
        match: "default",
      });
    }
    return rows;
  }

  function ruleStatus(rule, summary, typedRulesProjection) {
    const metadata = (Array.isArray(summary?.metadata) ? summary.metadata : [])
      .find((item) => String(item.ruleset_type || item.ruleset_id || "").toLowerCase() === String(rule?.source || "").toLowerCase());
    const metadataStatus = String(metadata?.status || "").toLowerCase();
    const hasLastGood = Boolean(metadata?.last_success_at)
      && metadataStatus !== "not_configured";
    const hasTypedRuntimeConfirmation = String(typedRulesProjection?.reconcile?.state || "").toLowerCase() === "in_sync";
    if ((metadataStatus === "failed" || String(summary?.state?.status || "").toLowerCase() === "failed") && !hasLastGood) {
      return { ...presentationState("failed"), label: t("routing.rules.apply.failed") };
    }
    const exists = Number(rule?.count || 0) > 0 || String(rule?.kind || "") === "default";
    const applied = hasLastGood && hasTypedRuntimeConfirmation;
    if (applied) return { ...presentationState("healthy"), label: t("routing.rules.apply.applied") };
    if (hasLastGood) return { ...presentationState("unknown"), label: t("routing.rules.apply.last_good_unconfirmed") };
    if (exists) return { ...presentationState("unknown"), label: t("routing.rules.apply.configured") };
    return presentationState("unknown");
  }

  function ruleSourceClass(source) {
    return `settings-domain-row--source-${String(source || "unknown").toLowerCase().replace(/[^a-z0-9_-]+/g, "-")}`;
  }

  function diagnosticReasonKey(reasonCode) {
    const code = String(reasonCode || "").trim().toLowerCase();
    if (!/^[a-z0-9_]+$/.test(code)) return "";
    const key = `diagnostics.reason.${code}`;
    return t(key) === key ? "" : key;
  }

  function diagnosticReasonText(reasonCode, fallback) {
    const key = diagnosticReasonKey(reasonCode);
    if (key) return t(key);
    return fallback || t("diagnostics.reason.none");
  }

  function safeProblemLabels(problem) {
    const details = problem?.details && typeof problem.details === "object" ? problem.details : {};
    const candidates = Array.isArray(problem?.entities)
      ? problem.entities
      : Array.isArray(details.affected_entities) ? details.affected_entities : [details];
    const labels = candidates.map((entity) => {
      const label = String(entity?.display_name || entity?.entity_label || entity?.label || entity?.server_label || "").trim();
      if (!label || label.length > 120 || /(?:https?:\/\/|\/|[0-9a-f]{8}-[0-9a-f-]{27,}|\b[a-f0-9]{20,}\b|^[a-z0-9_-]{32,}$|^(?:subject|server|entity|connection|request|job|apply|module|client|user|uuid|id|hash|sha256)[:_-])/i.test(label)) return "";
      return label;
    }).filter(Boolean);
    return [...new Set(labels)].slice(0, 20);
  }

  function diagnosticActionKey(reasonCode) {
    const code = String(reasonCode || "").trim().toUpperCase();
    const byReason = {
      DATABASE_UNAVAILABLE: "database",
      DATABASE_SCHEMA_MISMATCH: "database_schema",
      DATABASE_INTEGRITY_FAILED: "database_integrity",
      LEGACY_DATABASE_REFERENCES: "database_legacy",
      EXTERNAL_INTEGRATION_OBSERVATION_MISSING: "integration_observation",
      EXTERNAL_SOURCE_MISSING: "external_source",
      EXTERNAL_SOURCE_OFFLINE: "external_source",
      SUBJECT_OBSERVATION_STALE: "subject_observation",
      STALE_SUBJECT_OBSERVATION: "subject_observation",
      SUBJECT_UNCONFIRMED: "subject_observation",
      SUBJECT_RUNTIME_DRIFT: "subject_drift",
      SUBJECT_RUNTIME_UNAVAILABLE: "subject_runtime",
      XRAY_BINDING_MISSING: "xray_binding",
      XRAY_BINDING_PENDING: "xray_binding",
      XRAY_BINDING_FAILED: "xray_binding",
      ROUTING_DRIFT: "routing_drift",
      VPN_DRIFT: "vpn_drift",
      WATCHDOG_STALE: "watchdog_stale",
      WATCHDOG_RUNTIME_NOT_CONFIRMED: "watchdog_stale",
      WATCHDOG_FAILOVER_COOLDOWN: "watchdog_cooldown",
      WATCHDOG_MANUAL_SELECTION: "watchdog_manual",
    };
    const reasonAction = byReason[code];
    if (reasonAction) return `diagnostics.action.${reasonAction}`;
    return "";
  }

  function diagnosticActionText(reasonCode) {
    const key = diagnosticActionKey(reasonCode);
    return key ? t(key) : "";
  }

  function policyEvidence(payload, subjects) {
    const unknown = t("ux.state.unknown");
    const results = new Map();
    const drift = new Set();
    const states = new Set();
    const subjectStates = new Map();
    const entities = payload?.reconcile?.entities;
    // The subject endpoint caps its own slice at 500, not the whole inventory.
    let knownSubjects = Array.isArray(payload?.subjects?.items);
    let complete = knownSubjects && subjects.length < 500 && Array.isArray(entities);
    for (const result of Array.isArray(entities) ? entities : []) {
      const type = result?.entity_type;
      const id = result?.entity_id;
      if (["module", "vpn", "xray", "watchdog"].includes(type)) continue;
      if (!(type === "subject" && typeof id === "string" && id.trim())
          && !(type === "routing" && id === "global") && !(type === "rules" && id === "rules")) {
        complete = false;
        continue;
      }
      const key = `${type}:${id}`;
      const state = result.reconcile_state;
      if (results.has(key)) {
        complete = false;
        results.set(key, state === "failed" || results.get(key) === "failed" ? "failed" : "unknown");
      } else {
        results.set(key, state);
      }
      if (state === "drift") drift.add(key);
      if (state === "failed") states.add("failed");
      if (state === "stale") states.add("warning");
    }

    function include(item, type, id) {
      if (item?.entity?.type !== type || item.entity.id !== id || typeof id !== "string" || !id.trim()) {
        complete = false;
        if (type === "subject") knownSubjects = false;
        return;
      }
      const key = `${type}:${id}`;
      const projected = item.projection?.state;
      const reconciled = item.reconcile?.state;
      const execution = item.execution?.state;
      const observed = item.observation?.state;
      const current = item.observation?.stale === false;
      const mismatch = reconciled === "runtime_drift";
      if (mismatch) drift.add(key);
      // Rules have their own typed projection, but no dedicated reconciler.
      const result = results.get(key);
      const agrees = (type === "rules" && !results.has(key)) || result === (mismatch ? "drift" : "in_sync");
      results.delete(key);
      const exempt = type === "subject" && ["inactive", "disabled"].includes(projected);
      const observedNow = ["active", "running"].includes(observed)
        || (type === "routing" && mismatch && observed === "degraded");
      const confirmed = exempt
        ? ["in_sync", "not_applicable"].includes(reconciled)
          && (observedNow || ["inactive", "disabled", "stopped", "paused"].includes(observed))
        : observedNow && (mismatch ? projected === "degraded" : projected === "healthy" && reconciled === "in_sync");
      // Routing and subjects are fetched independently; either may see the override first.
      const emergency = type === "subject" && isEmergencyDirect(item);
      const verified = !emergency && agrees && confirmed && current && execution === "idle";
      const failed = [projected, reconciled, execution, observed, result].includes("failed");
      const warning = emergency || projected === "warning" || result === "stale" || ["pending", "running"].includes(execution)
        || ["observation_stale", "intent_newer_than_runtime"].includes(reconciled);
      const state = failed ? "failed"
        : drift.has(key) || projected === "degraded" ? "degraded"
        : warning ? "warning"
        : verified ? projected : "unknown";
      if (!verified || failed) complete = false;
      states.add(state);
      if (type === "subject") {
        if (subjectStates.has(id)) {
          knownSubjects = false;
          complete = false;
          subjectStates.set(id, failed || subjectStates.get(id) === "failed" ? "failed" : "unknown");
        } else {
          subjectStates.set(id, state);
        }
      }
    }

    include(payload?.routing?.routing, "routing", "global");
    include(payload?.rules?.rules, "rules", "rules");
    for (const subject of subjects) include(subject, "subject", subject?.entity?.id);
    if (results.size) complete = false;
    // The initial summary-only response uses [] until typed subjects arrive.
    if (!subjects.length && !complete) knownSubjects = false;
    const state = states.has("failed") ? "failed"
      : drift.size || states.has("degraded") ? "degraded"
      : states.has("warning") ? "warning"
      : complete ? "healthy" : "unknown";
    return {
      subjectStates,
      count: !knownSubjects ? unknown : subjects.length >= 500 ? `≥${subjects.length}` : subjects.length,
      drift: complete ? drift.size : drift.size ? `≥${drift.size}` : unknown,
      state,
    };
  }

  function renderRoutingPolicyHtml(payload) {
    const subjects = Array.isArray(payload?.subjects?.items) ? payload.subjects.items : [];
    const routing = payload?.routing?.routing || payload?.routing || {};
    const policy = policyEvidence(payload, subjects);
    const routingState = presentationState(policy.state);
    const summary = rulesSummaryFromPayload(payload);
    const ruleRows = ruleRowsFromSummary(summary);
    const rows = subjects.slice(0, 80).filter((item) => policy.subjectStates.has(item?.entity?.id)).map((subject) => {
      const entity = subject.entity || {};
      const label = subject.identity?.display_name || entity.label || entity.id || t("subject.kind.client");
      const category = domainCategoryLabel(subjectDomainCategory(entity.role || subject.intent?.details?.implementation_kind));
      const destination = routingDestinationFor(subject);
      const decision = settingsModeLabel(subject.effective?.mode || subject.intent?.mode || "");
      const reason = routingReasonFor(subject, routing);
      const state = presentationState(policy.subjectStates.get(entity.id));
      return `
        <div class="settings-domain-row settings-domain-row--subject">
          <div class="settings-domain-cell" title="${escapeHtml(label)}">
            <div class="settings-domain-row__title">${escapeHtml(label)}</div>
            <div class="muted">${escapeHtml(category)}</div>
          </div>
          <div class="settings-domain-cell" title="${escapeHtml(destination)}">
            <div class="settings-domain-row__title">${escapeHtml(destination)}</div>
            <div class="muted">${escapeHtml(t("routing.rules.destination_label"))}</div>
          </div>
          <div class="settings-domain-cell">
            <span class="pill">${escapeHtml(decision)}</span>
          </div>
          <div class="settings-domain-cell" title="${escapeHtml(reason)}">
            <div class="muted settings-domain-row__reason">${escapeHtml(reason)}</div>
          </div>
          <div class="settings-domain-cell">
            <span class="settings-event__level settings-event__level--${escapeHtml(presentationLevelClass(state))}">${escapeHtml(state.label)}</span>
          </div>
        </div>
      `;
    }).join("");
    const headerHtml = `
      <div class="settings-domain-row settings-domain-row--header">
        <div>${escapeHtml(t("routing.rules.column.source_scope"))}</div>
        <div>${escapeHtml(t("routing.rules.column.destination"))}</div>
        <div>${escapeHtml(t("routing.rules.column.decision"))}</div>
        <div>${escapeHtml(t("routing.rules.column.reason"))}</div>
        <div>${escapeHtml(t("routing.rules.column.status"))}</div>
      </div>
    `;
    const ruleRowsHtml = ruleRows.map((rule) => {
      const destination = ruleDestination(rule);
      const reason = ruleReason(rule);
      const typedRulesProjection = payload?.rules?.rules || {};
      const state = ruleStatus(rule, summary, typedRulesProjection);
      return `
      <div class="settings-domain-row settings-domain-row--rule ${escapeHtml(ruleSourceClass(rule.source))}">
        <div class="settings-domain-cell" title="${escapeHtml(sourceLabel(rule.source))}">
          <div class="settings-domain-row__title">${escapeHtml(sourceLabel(rule.source))}</div>
          <div class="muted">${escapeHtml(t("routing.rules.scope"))}</div>
        </div>
        <div class="settings-domain-cell" title="${escapeHtml(destination)}">
          <div class="settings-domain-row__title">${escapeHtml(destination)}</div>
          <div class="muted">${escapeHtml(String(rule.kind || ""))}</div>
        </div>
        <div class="settings-domain-cell">
          <span class="pill">${escapeHtml(settingsModeLabel(rule.action || ""))}</span>
        </div>
        <div class="settings-domain-cell" title="${escapeHtml(reason)}">
          <div class="muted settings-domain-row__reason">${escapeHtml(reason)}</div>
        </div>
        <div class="settings-domain-cell">
          <span class="settings-event__level settings-event__level--${escapeHtml(presentationLevelClass(state))}">${escapeHtml(state.label)}</span>
        </div>
      </div>
    `;
    }).join("");
    const effectiveTotal = summary?.metadata?.find?.((item) => String(item.ruleset_type || "") === "effective")
      ?.metadata_json?.effective_counts?.total;
    const manualTotal = summary?.manual?.effective?.effective_counts?.total;
    const totalRules = Number.isFinite(effectiveTotal) ? effectiveTotal
      : Number.isFinite(manualTotal) ? manualTotal
        : ruleRows.filter((rule) => rule.kind !== "default").length;

    return `
      <div class="settings-domain-panel">
        <div class="settings-domain-panel__head">
          <div>
            <div class="label">${escapeHtml(t("routing.policy.title"))}</div>
            <div class="muted">${escapeHtml(t("routing.policy.meta", { count: policy.count, drift: policy.drift }))}</div>
            <div class="muted">${escapeHtml(t("routing.rules.meta", { count: formatLocaleNumber(totalRules) }))}</div>
          </div>
          <span class="pill settings-event__level--${escapeHtml(presentationLevelClass(routingState))}">
            ${escapeHtml(routingState.label)}
          </span>
        </div>
        <div class="settings-domain-list">
          <div class="label">${escapeHtml(t("routing.rules.title"))}</div>
          ${ruleRowsHtml ? `${headerHtml}${ruleRowsHtml}` : `<div class="settings-events__empty muted">${escapeHtml(t("routing.rules.empty"))}</div>`}
        </div>
        <details class="admin-advanced settings-advanced-collapse settings-policy-decisions">
          <summary class="admin-advanced__summary settings-advanced-collapse__summary">${escapeHtml(t("routing.policy.subjects_title"))}</summary>
          <div class="settings-domain-list">
            ${rows || `<div class="settings-events__empty muted">${escapeHtml(t(policy.count === 0 ? "routing.policy.empty" : "ux.state.unknown"))}</div>`}
          </div>
        </details>
      </div>
    `;
  }

  function sectionLabel(name) {
    const key = `diagnostics.section.${String(name || "").toLowerCase()}`;
    const label = t(key);
    return label !== key ? label : String(name || "");
  }

  function problemEntityLabel(problem) {
    const entityType = String(problem?.entity_type || "").toLowerCase();
    if (entityType === "xray") return t("diagnostics.entity.external_client_connection");
    if (entityType === "vpn") return t("diagnostics.entity.vpn_connection");
    if (entityType === "routing") return t("diagnostics.entity.routing_policy");
    if (["subject", "external_client", "external_source"].includes(entityType)) return t("diagnostics.entity.subject");
    return sectionLabel(entityType || "system");
  }

  function problemImplementation(problem) {
    const source = String(problem?.source || "").toLowerCase();
    const details = problem?.details || {};
    return implementationLabel(details.implementation || details.implementation_kind || (source.includes("xray") ? "xray" : ""));
  }

  function groupUnlabeledDiagnosticProblems(problems) {
    const visible = [];
    const groups = new Map();
    for (const problem of Array.isArray(problems) ? problems : []) {
      if (safeProblemLabels(problem).length) {
        visible.push(problem);
        continue;
      }
      const details = problem?.details && typeof problem.details === "object" ? problem.details : {};
      const key = JSON.stringify([
        String(problem?.entity_type || ""), String(problem?.severity || ""),
        String(problem?.reason_code || details.reason_code || ""), String(problem?.reason || ""),
        String(problem?.source || ""), String(details.role || ""), String(details.provider || ""),
      ]);
      const group = groups.get(key) || { ...problem, details: { ...details, affected_count: 0, evidence: [] } };
      group.details.affected_count += Math.max(1, Number(details.affected_count || 0));
      if (Array.isArray(details.evidence)) group.details.evidence.push(...details.evidence);
      else if (problem?.entity_id) group.details.evidence.push({ entity_id: problem.entity_id });
      groups.set(key, group);
    }
    return [...visible, ...groups.values()];
  }

  function renderDiagnosticsHtml(report, fullReport = null, fullError = false) {
    const sections = report?.sections && typeof report.sections === "object" ? report.sections : {};
    const problems = Array.isArray(report?.problems) ? report.problems : [];
    const fullHistory = fullReport?.summary?.hidden_sections?.events?.history;
    const hasFullTechnicalContent = Boolean(fullReport && (
      (Array.isArray(fullReport.problems) && fullReport.problems.length)
      || (Array.isArray(fullHistory) && fullHistory.length)
      || (fullReport.sections && Object.keys(fullReport.sections).length)
    ));
    const reportState = presentationState(report?.status || "unknown");
    const activeWarningCount = ["database", "routing", "vpn", "subjects", "connections", "watchdog"].filter((name) => {
      const section = sections[name] || {};
      const state = String(section.status || "").toLowerCase();
      if (section.overall_impact === false && state === "warning") return false;
      return ["warning", "degraded", "failed"].includes(state);
    }).length;
    const sectionRows = ["database", "routing", "vpn", "subjects", "connections", "watchdog"].map((name) => {
      const section = sections[name] || {};
      const uxState = presentationState(section.status || "unknown");
      const label = name === "connections" ? t("diagnostics.section.external_integrations") : sectionLabel(name);
      const reasonCode = section.reason_code || "";
      const affected = section.affected_entity_count ?? section.drift_count ?? section.failed ?? 0;
      const affectedNames = Array.isArray(section.affected_entities)
        ? [...new Set(section.affected_entities.map((item) => String(item?.display_name || "").trim()).filter(Boolean))]
        : [];
      const affectedSummary = affectedNames.length
        ? affectedNames.join(", ")
        : Number(affected) > 0 ? t("diagnostics.full.no_entities") : "";
      const observed = section.last_observation || section.observation?.observed_at || "";
      const freshness = freshnessFor(observed, {
        stale: section.observation?.stale,
        stale_after: section.observation?.stale_after,
      });
      const reasonText = diagnosticReasonText(reasonCode, uxState.summary);
      const problemTypes = name === "subjects" ? new Set(["subject", "external_client", "external_source"])
        : name === "connections" ? new Set(["connection", "xray"])
          : new Set([name]);
      const fullProblems = Array.isArray(fullReport?.problems) ? fullReport.problems : [];
      const sectionLabels = Array.isArray(section.affected_entities)
        ? section.affected_entities.flatMap((entity) => safeProblemLabels({ details: entity }))
        : [];
      const affectedLabels = [...new Set([
        ...sectionLabels,
        ...[...problems, ...fullProblems]
          .filter((problem) => problemTypes.has(String(problem.entity_type || "").toLowerCase()))
          .flatMap((problem) => safeProblemLabels(problem)),
      ])].slice(0, 20);
      const action = ["healthy", "inactive", "disabled", "unknown"].includes(uxState.state)
        ? ""
        : diagnosticActionText(reasonCode);
      return `
        <details class="settings-diagnostics-section-card">
          <summary class="settings-diagnostics-section-card__summary">
            <span class="settings-diagnostics-section-card__title-wrap"><span class="settings-diagnostics-section-card__title">${escapeHtml(label)}</span>${affectedSummary ? `<span class="settings-diagnostics-section-card__summary-entities">${escapeHtml(affectedSummary)}</span>` : ""}</span>
            <strong class="settings-event__level settings-event__level--${escapeHtml(presentationLevelClass(uxState))}">${escapeHtml(uxState.label)}</strong>
            <span class="settings-diagnostics-section-card__affected">${escapeHtml(String(affected || 0))}</span>
            <span class="settings-freshness settings-freshness--${escapeHtml(freshness.state)}" title="${escapeHtml(freshness.title)}">${escapeHtml(freshness.text || "-")}</span>
            <span class="settings-diagnostics-section-card__chevron" aria-hidden="true">▾</span>
          </summary>
          <div class="settings-diagnostics-section-card__expanded">
            <div class="settings-diagnostics-section-card__field">
              <span class="muted">${escapeHtml(t("diagnostics.field.problem"))}</span>
              <strong>${escapeHtml(reasonText)}</strong>
            </div>
            <div class="settings-diagnostics-section-card__field">
              <span class="muted">${escapeHtml(t("diagnostics.field.affected_entities"))}</span>
              <strong>${escapeHtml(String(affected || 0))}</strong>
            </div>
            <div class="settings-diagnostics-section-card__field">
              <span class="muted">${escapeHtml(t("diagnostics.field.last_observation"))}</span>
              <strong class="settings-freshness settings-freshness--${escapeHtml(freshness.state)}">${escapeHtml(freshness.text || "-")}</strong>
            </div>
            ${action ? `
              <div class="settings-diagnostics-section-card__field">
                <span class="muted">${escapeHtml(t("diagnostics.field.action"))}</span>
                <strong>${escapeHtml(action)}</strong>
              </div>
            ` : ""}
            ${Number(affected) > 0 ? `<div class="settings-diagnostics-section-card__field"><span class="muted">${escapeHtml(t("diagnostics.field.affected_entities"))}</span><strong>${escapeHtml(affectedLabels.join(", ") || t("diagnostics.full.no_entities"))}</strong></div>` : ""}
          </div>
        </details>
      `;
    }).join("");

    return `
      <div class="settings-domain-panel">
        <div class="settings-domain-panel__head settings-diagnostics-overall">
          <div>
            <div class="label">${escapeHtml(t("diagnostics.title"))}</div>
            <div class="muted">${escapeHtml(report?.unconfirmed
              ? t("diagnostics.unconfirmed")
              : t("diagnostics.generated", { time: freshnessFor(report?.generated_at).text || "" }))}</div>
            ${report?.unconfirmed ? "" : `<div class="muted">${escapeHtml(t("diagnostics.active_warnings", { count: activeWarningCount }))}</div>`}
          </div>
          <span class="settings-event__level settings-event__level--${escapeHtml(presentationLevelClass(reportState))}">
            ${escapeHtml(reportState.label)}
          </span>
        </div>
        <div class="settings-event-context__grid settings-diagnostics-section-grid">${sectionRows}</div>
        ${fullReport && !hasFullTechnicalContent ? "" : `<details class="admin-advanced settings-advanced-collapse" data-diagnostics-full>
          <summary class="admin-advanced__summary settings-advanced-collapse__summary">${escapeHtml(t("journal.advanced_details"))}</summary>
          <div class="settings-advanced-collapse__content">
            ${fullReport ? `<div class="muted">${escapeHtml(t("diagnostics.full.generated", { time: freshnessFor(fullReport.generated_at).text || "" }))}</div>
              ${groupUnlabeledDiagnosticProblems(fullReport.problems).length ? `<h4>${escapeHtml(t("diagnostics.full.current_problems"))}</h4>
              <div class="settings-event-context__grid">${groupUnlabeledDiagnosticProblems(fullReport.problems).map((problem) => { const details = problem.details || {}; const labels = safeProblemLabels(problem); const count = Number(details.affected_count || 0); return `<div class="settings-diagnostics-section-card__field"><strong>${escapeHtml(problemEntityLabel(problem))}${count > 1 ? ` (${count})` : ""}</strong><span>${escapeHtml(diagnosticReasonText(problem.code || problem.reason_code || details.reason_code, t("diagnostics.reason.none")))}</span><span>${escapeHtml(labels.join(", ") || t("diagnostics.full.no_entities"))}</span></div>`; }).join("")}</div>` : ""}
              ${Array.isArray(fullReport.summary?.hidden_sections?.events?.history) && fullReport.summary.hidden_sections.events.history.length ? `<h4>${escapeHtml(t("diagnostics.full.history"))}</h4><pre class="settings-event-context__json">${escapeHtml(JSON.stringify(fullReport.summary.hidden_sections.events.history, null, 2))}</pre>` : ""}
              ${fullReport.sections && Object.keys(fullReport.sections).length ? `<details class="settings-advanced-collapse"><summary class="admin-advanced__summary">${escapeHtml(t("diagnostics.full.section_evidence"))}</summary><pre class="settings-event-context__json">${escapeHtml(JSON.stringify(fullReport.sections, null, 2))}</pre></details>` : ""}`
              : `<button type="button" data-load-full-diagnostics>${escapeHtml(t(fullError ? "diagnostics.full.retry" : "diagnostics.full.load"))}</button><span class="muted" data-diagnostics-full-error>${escapeHtml(fullError ? t("diagnostics.full.unavailable") : "")}</span>`}
          </div>
        </details>`}
      </div>
    `;
  }

  window.FwrouterSettingsDomainState = {
    renderRoutingPolicyHtml,
    renderDiagnosticsHtml,
    routingDestinationFor,
    routingReasonFor,
    problemEntityLabel,
    problemImplementation,
    ruleRowsFromSummary,
  };
})();
