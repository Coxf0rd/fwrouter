import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const source = await readFile(
  new URL("../static/js/fwrouter-adapter.js", import.meta.url),
  "utf8",
);

function loadAdapter(fetchImpl, overrides = {}) {
  const context = {
    window: {},
    fetch: fetchImpl,
    AbortController,
    URLSearchParams,
    encodeURIComponent,
    setTimeout,
    clearTimeout,
    ...overrides,
  };
  vm.runInNewContext(source, context, { filename: "fwrouter-adapter.js" });
  return context.window.FWRouterBackend;
}

const json = (body, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

test("the read-only UI links back to the local primary UI without a referrer", async () => {
  const html = await readFile(new URL("../index.html", import.meta.url), "utf8");
  assert.match(html, /<a [^>]*href="\/" referrerpolicy="no-referrer" data-t="mainUI"/);
  assert.match(html, /<a [^>]*href="\/\?view=settings" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer" data-t="mainSettings"/);
  assert.equal(html.match(/data-t="mainUI"/g)?.length, 1);
  const fallback = html.indexOf('data-t="mainUI"');
  const status = html.indexOf('id="connectionWarning"');
  assert.ok(status >= 0 && status < fallback && fallback < html.indexOf("data-scope="));
  const settings = html.indexOf('data-t="mainSettings"');
  const editorLink = html.indexOf('id="rulesEditorLink"');
  assert.ok(editorLink >= 0 && editorLink < settings && settings < html.indexOf('id="rawRulesEditor"'));
});

test("adapter exposes only same-origin GET projections", async () => {
  const calls = [];
  const api = loadAdapter(async (url, options) => {
    calls.push([String(url), options]);
    return json({ ok: true, data: { items: [] } });
  });

  assert.equal(api.readOnly, true);
  assert.deepEqual(Object.keys(api).sort(), [
    "getClientDetails",
    "getClientTraffic",
    "getDomainTraffic",
    "getEvents",
    "getHealth",
    "getInventory",
    "getMeasuredTraffic",
    "getModules",
    "getMonthlyTraffic",
    "getRules",
    "getServerInventory",
    "getSubscriptions",
    "readOnly",
  ]);

  await api.getServerInventory();
  await api.getInventory({ includeInactive: true });
  await api.getSubscriptions();
  await api.getModules();
  await api.getEvents();
  await api.getHealth();
  await api.getRules();
  await api.getClientDetails("id/with space");
  await api.getClientTraffic("client:abc", { weeks: 2, sort: "traffic_bytes", direction: "asc" });
  await api.getDomainTraffic({ weeks: 12, sort: "client", direction: "asc" });
  await assert.rejects(api.getClientTraffic("client:abc", { sort: "client" }), /invalid/);
  await assert.rejects(api.getDomainTraffic({ direction: "foo" }), /invalid/);
  await assert.rejects(api.getClientTraffic(".."), /invalid/);
  await assert.rejects(api.getClientTraffic("client:abc", { weeks: 13 }), /invalid/);
  await assert.rejects(api.getClientTraffic("client:abc", { sort: "domain&x" }), /invalid/);
  await api.getMonthlyTraffic();
  await api.getMeasuredTraffic({ weeks: 4 });
  await api.getMeasuredTraffic({ start: 1798243200, end: 1798848000, subjectId: "client:abc" });
  await assert.rejects(api.getMeasuredTraffic({ weeks: 13 }), /invalid/);
  await assert.rejects(api.getMeasuredTraffic({ start: 5, end: 4 }), /invalid/);
  await assert.rejects(api.getMeasuredTraffic({ start: 0, end: 85 * 86400 }), /invalid/);

  assert.deepEqual(
    calls.map(([url]) => url),
    [
      "/api/v2/ui-next/api/servers",
      "/api/v2/ui-next/api/inventory?includeInactive=true",
      "/api/v2/ui-next/api/subscriptions",
      "/api/v2/ui-next/api/modules",
      "/api/v2/ui-next/api/events",
      "/api/v2/ui-next/api/health",
      "/api/v2/ui-next/api/rules",
      "/api/v2/ui-next/api/client/id%2Fwith%20space",
      "/api/v2/ui-next/api/client/client%3Aabc/traffic?weeks=2&limit=500&sort=traffic_bytes&direction=asc",
      "/api/v2/ui-next/api/traffic/domains?weeks=12&limit=500&sort=client&direction=asc",
      "/api/v2/ui-next/api/traffic-monthly",
      "/api/v2/ui-next/api/traffic/period?weeks=4",
      "/api/v2/ui-next/api/traffic/period?start=1798243200&end=1798848000&subject_id=client%3Aabc",
    ],
  );
  for (const [, options] of calls) {
    assert.equal(options.method, "GET");
    assert.equal(options.mode, "same-origin");
    assert.equal(options.redirect, "error");
    assert.equal(options.credentials, "same-origin");
    assert.equal(options.cache, "no-store");
    assert.equal(options.headers.Accept, "application/json");
  }
});

test("adapter unwraps the facade response envelope", async () => {
  const api = loadAdapter(async () =>
    json({ ok: true, data: { components: { database: { state: "ok" } } } }),
  );
  assert.deepEqual(await api.getHealth(), {
    components: { database: { state: "ok" } },
  });
});

test("backend failures do not expose secret-bearing error text", async () => {
  const secret = "https://user:password@host.invalid/sub?token=secret-value";
  const api = loadAdapter(async () =>
    json({ ok: false, error: { message: `failed for ${secret}` } }, 403),
  );
  await assert.rejects(api.getSubscriptions(), (error) => {
    assert.match(error.message, /failed \(403\)/);
    assert.doesNotMatch(error.message, /password|token|secret-value|host\.invalid/);
    return true;
  });
});

test("timed out reads reject instead of returning success", async () => {
  const api = loadAdapter(
    (_url, options) =>
      new Promise((_resolve, reject) => {
        options.signal.addEventListener(
          "abort",
          () => reject(Object.assign(new Error("aborted"), { name: "AbortError" })),
          { once: true },
        );
      }),
    {
      setTimeout: (callback) => {
        queueMicrotask(callback);
        return 1;
      },
      clearTimeout: () => {},
    },
  );
  await assert.rejects(api.getHealth(), /timed out/);
});

test("read-only entry ignores persisted demo settings and does not write local state", async () => {
  const saved = JSON.stringify({
    locale: "en",
    mode: "VPN",
    server: 4,
    proxies: [{ host: "demo.example.invalid" }],
    devices: { device: { name: "demo" } },
    subscriptions: [{ url: "https://user:pass@example.invalid/token" }],
  });
  let writes = 0;
  globalThis.document = { documentElement: { dataset: { readOnly: "true" } } };
  globalThis.localStorage = {
    getItem: () => saved,
    setItem: () => writes++,
  };
  try {
    const { state, save } = await import(
      new URL(`../static/js/core/state.js?test=${Date.now()}`, import.meta.url)
    );
    assert.equal(state.locale, "en");
    assert.equal(state.mode, null);
    assert.deepEqual(state.proxies, []);
    assert.deepEqual(state.devices, {});
    assert.equal(Object.hasOwn(state, "subscriptions"), false);
    save();
    assert.equal(writes, 0);
  } finally {
    delete globalThis.document;
    delete globalThis.localStorage;
  }
});

test("missing adapter on read-only entry does not activate demo mode", async () => {
  globalThis.document = { documentElement: { dataset: { readOnly: "true" } } };
  globalThis.window = {};
  try {
    const { api, readOnly, has } = await import(
      new URL(`../static/js/core/backend.js?test=${Date.now()}`, import.meta.url)
    );
    assert.equal(readOnly, true);
    assert.equal(api.unavailable, true);
    assert.equal(has("getInventory"), false);
  } finally {
    delete globalThis.document;
    delete globalThis.window;
  }
});

test("malformed envelopes and transport errors fail closed", async () => {
  for (const body of [null, {}, { items: [] }, { ok: true }, { ok: true, data: [] }])
    await assert.rejects(loadAdapter(async () => json(body)).getHealth(), /invalid/);
  const api = loadAdapter(async () => { throw new Error("private diagnostic"); });
  await assert.rejects(api.getHealth(), { message: "FWRouter data could not be loaded." });
  const denied = loadAdapter(async () => ({ ok: false, status: 503 }));
  await assert.rejects(denied.getHealth(), /failed \(503\)/);
  const forbidden = loadAdapter(async () => ({
    ok: false, status: 403, url: "private-url",
    json() { throw new Error("private body"); },
  }));
  for (const [name, get] of Object.entries(forbidden)) {
    if (typeof get !== "function") continue;
    await assert.rejects(get(name === "getMeasuredTraffic" ? { weeks: 1 } : name.startsWith("getClient") ? "example" : undefined), (error) => {
      const withStatus = name !== "getMonthlyTraffic";
      assert.equal(error.status, withStatus ? 403 : undefined);
      assert.deepEqual(Object.keys(error), withStatus ? ["status"] : []);
      assert.equal(error.message, "FWRouter data request failed (403).");
      return true;
    });
  }
  for (const id of ["", ".", ".."]) await assert.rejects(api.getClientDetails(id), /invalid/);
});

test("read-only HTML rejects incomplete/writable bridges and strips extra capabilities", async () => {
  globalThis.document = { documentElement: { dataset: { readOnly: "true" } } };
  const bridge = loadAdapter(async () => json({ ok: true, data: { items: [] } }));
  try {
    for (const [label, candidate] of [
      ["incomplete", { readOnly: true }],
      ["writable", { ...bridge, readOnly: false }],
      ["extended", { ...bridge, runHealthCheck() {}, getEgressIps() {} }],
    ]) {
      globalThis.window = { FWRouterBackend: candidate };
      const { api, readOnly } = await import(`../static/js/core/backend.js?bridge=${label}`);
      assert.equal(readOnly, true);
      assert.equal(Object.isFrozen(api), true);
      if (label === "extended") {
        assert.deepEqual(Object.keys(api).sort(), Object.keys(bridge).sort());
        assert.deepEqual(await api.getInventory(), { items: [] });
      } else {
        assert.deepEqual(api, { readOnly: true, unavailable: true });
      }
    }
  } finally {
    delete globalThis.document;
    delete globalThis.window;
  }
});

test("read-only views interpret the actual facade projections", async (t) => {
  globalThis.document = { documentElement: { dataset: { readOnly: "true" } } };
  const reads = [], replies = [];
  globalThis.window = {
    FWRouterBackend: loadAdapter(async (url) => {
      reads.push(url);
      return replies.shift();
    }),
  };
  try {
    const { state } = await import("../static/js/core/state.js");
    state.locale = "ru";
    await t.test("full lists and bounded calendar rows have different contracts", async () => {
      const { requireComplete } = await import("../static/js/core/backend.js");
      const { monthlyBytes, monthlyStatus, monthlyStamp, validateMonthlyTraffic } =
        await import("../static/js/core/traffic.js");
      const servers = { items: [] };
      assert.equal(requireComplete(servers), servers);
      assert.throws(() => requireComplete(servers, true));
      assert.throws(() => requireComplete({ complete: false }));
      assert.throws(() => requireComplete({ complete: "true" }));
      assert.equal(requireComplete({ complete: true }, true).complete, true);
      const row = { subject_id: "a", period_month: "2026-07", total_direct_bytes: 0 };
      const page = { items: [row], complete: false, aggregation: "subject-calendar-month" };
      assert.equal(validateMonthlyTraffic(page), page);
      assert.match(monthlyStatus(page), /актуальность и полнота данных по строкам не подтверждены/);
      const wall = "2026-04-02 10:00:00";
      assert.equal(monthlyStamp(wall), wall + " (пояс не указан)");
      const fractionalWall = wall + ".123456";
      assert.equal(monthlyStamp(fractionalWall), fractionalWall + " (пояс не указан)");
      assert.equal(monthlyStamp("2026-02-30 10:00:00.123456"), "Нет данных");
      assert.equal(monthlyStamp("2026-04-02T13:00:00+03:00"), monthlyStamp("2026-04-02T10:00:00Z"));
      assert.equal(monthlyStamp("2026-02-30 10:00:00"), "Нет данных");
      assert.match(monthlyStatus({ ...page, lastCollectedAt: wall }), /не дата строк/);
      const sample = {
        ...page, source: "fwrouter", accountingEpoch: null, freshness: "unknown",
        sampledAt: "2026-07-10T12:00:00+02:00", coverageStartedAt: "2026-07-01T00:00:00Z",
        periodTimezone: "UTC", lastCollectedAt: wall, signalAuthority: "authoritative",
      };
      const label = monthlyStatus(validateMonthlyTraffic(sample));
      assert.match(label, /Источник: FWRouter.*Актуальность не подтверждена/);
      assert.ok(label.includes(monthlyStamp(sample.sampledAt)));
      assert.ok(label.includes(monthlyStamp(sample.coverageStartedAt)));
      assert.match(label, /Часовой пояс месяца: UTC.*Полнота данных за месяц не подтверждена/);
      assert.doesNotMatch(label, /Сигнал учёта|Последний сбор|2026-04-02/);
      assert.doesNotThrow(() => validateMonthlyTraffic({
        ...sample, source: null, periodTimezone: null, sampledAt: null, coverageStartedAt: null,
      }));
      for (const bad of [
        { source: "bad/source" }, { accountingEpoch: 123 }, { freshness: "fresh" },
        { periodTimezone: "local" }, { sampledAt: wall }, { coverageStartedAt: "2026-07-10T10:01:00Z" },
      ]) assert.throws(() => validateMonthlyTraffic({ ...sample, ...bad }));
      assert.equal(monthlyBytes(0), "0 B");
      assert.equal(monthlyBytes(null), "Нет данных");
      for (const other of [row, { ...row, subject_id: "" }, { ...row, period_month: "2026-13" },
        { ...row, subject_id: "b", total_vpn_bytes: -1 }])
        assert.throws(() => validateMonthlyTraffic({ ...page, items: [row, other] }));
      assert.throws(() => validateMonthlyTraffic({ ...page, complete: undefined }));
      const bounded = Array.from({ length: 500 }, (_, i) => ({ ...row, subject_id: String(i) }));
      assert.equal(validateMonthlyTraffic({ ...page, items: bounded }).complete, false);
      const limited = monthlyStatus({ ...page, items: bounded, signalAuthority: "authoritative" });
      assert.match(limited, /Достигнут лимит выборки, возможны другие строки/);
      assert.match(limited, /полнота данных по строкам не подтверждены/);
      assert.doesNotMatch(limited, /только часть строк/);
      const empty = validateMonthlyTraffic({ ...page, items: [], complete: true });
      assert.deepEqual(empty.items, []);
      assert.match(monthlyStatus(empty), /полнота данных по строкам не подтверждены/);
      assert.doesNotMatch(monthlyStatus(empty), /лимит выборки/);
    });

    await t.test("monthly failure clears rows and waits for explicit refresh, unlike other reads", async (t) => {
      const { enterTraffic, setupTraffic, renderTraffic } = await import("../static/js/core/traffic.js");
      const { setupRecovery, reportRead } = await import("../static/js/core/interaction.js");
      const table = { innerHTML: "", replaceChildren() { this.innerHTML = ""; } };
      const status = {};
      const month = { value: "", innerHTML: "" };
      const elements = {
        monthlyTrafficPanel: {}, monthlyTrafficStatus: status,
        monthlyTrafficTable: table, monthlyTrafficRefresh: { setAttribute() {} },
        monthlyTrafficFilter: {}, monthlyTrafficMonthLabel: {}, monthlyTrafficMonth: month,
        trafficPeriodControls: {}, trafficPeriod: { innerHTML: "" }, trafficRefresh: {},
        trafficStatus: {}, trafficMetrics: {}, trafficRange: {}, connectionWarning: {},
        toast: { classList: { add() {}, remove() {} }, append(node) { this.message = node.textContent; } },
      };
      let retry, online, retries = 0;
      const nav = Object.getOwnPropertyDescriptor(globalThis, "navigator");
      t.after(() => {
        if (nav) Object.defineProperty(globalThis, "navigator", nav);
        else delete globalThis.navigator;
        delete window.addEventListener;
        delete document.getElementById;
        delete document.createElement;
        delete document.visibilityState;
      });
      Object.defineProperty(globalThis, "navigator", { configurable: true, value: { onLine: true } });
      window.addEventListener = (name, fn) => { if (name === "online") online = fn; };
      document.visibilityState = "visible";
      document.getElementById = (id) => elements[id] ?? null;
      document.createElement = () => ({ remove() {} });
      t.mock.method(globalThis, "setInterval", (fn) => { retry = fn; });
      setupRecovery();
      setupTraffic();
      renderTraffic();
      assert.equal(elements.trafficPeriodControls.hidden, true);
      assert.equal(elements.trafficPeriod.innerHTML, "");
      assert.equal(elements.trafficPeriod.onchange, undefined);
      assert.equal(elements.trafficRefresh.onclick, undefined);
      assert.equal(elements.trafficStatus.textContent, "");
      assert.equal(elements.monthlyTrafficPanel.hidden, false);
      assert.equal(reads.length, 0);
      const snapshot = {
        aggregation: "subject-calendar-month", complete: true,
        items: [{
          subject_id: "a", subjectName: "old-owner", period_month: "2026-07",
          updated_at: "2026-07-12T10:00:00.123456",
          direct_rx_bytes: 0, direct_tx_bytes: 0,
          vpn_rx_bytes: 11,
          blocked_rx_bytes: Number.MAX_SAFE_INTEGER, blocked_tx_bytes: 1,
        }],
      };
      const full = json({ ok: true, data: snapshot });
      const cached = json({ ok: true, data: {
        ...snapshot, source: "fw_metrics", accountingEpoch: "private-epoch", freshness: "stale",
        complete: false, items: [
          { subject_id: "a", subjectName: "earlier", period_month: "2026-06" },
          ...snapshot.items,
        ],
      } });
      replies.push(cached, json(null, 503), full, cached, json(null, 403),
        json({ ok: true, data: { ...snapshot, source: "fwrouter", items: [] } }));
      assert.equal(await enterTraffic(), true);
      assert.match(table.innerHTML, /old-owner/);
      assert.match(table.innerHTML, /2026-07-12T10:00:00\.123456 \(пояс не указан\)/);
      assert.match(table.innerHTML, /<strong>0 B<\/strong><small>Вход: 0 B · Выход: 0 B/);
      assert.match(table.innerHTML, /<strong>Нет данных<\/strong><small>Вход: 11 B · Выход: Нет данных/);
      assert.match(table.innerHTML, /<strong>Нет данных<\/strong><small>Вход: [^<]+ TiB · Выход: 1 B/);
      assert.equal(elements.monthlyTrafficFilter.hidden, false);
      assert.match(month.innerHTML, /Все месяцы.*2026-07.*2026-06/);
      assert.match(status.textContent, /fw_metrics.*Кэш, данные могут быть устаревшими.*2 из 2/);
      assert.doesNotMatch(status.textContent + table.innerHTML + month.innerHTML, /private-epoch/);
      month.value = "2026-07";
      month.onchange();
      assert.match(status.textContent, /Достигнут лимит выборки.*1 из 2/);
      assert.match(table.innerHTML, /old-owner/);
      assert.doesNotMatch(table.innerHTML, /earlier/);
      state.locale = "en";
      renderTraffic();
      assert.equal(month.value, "2026-07");
      assert.match(month.innerHTML, /All months/);
      assert.match(status.textContent, /Cached data may be stale.*1 of 2/);
      assert.doesNotMatch(table.innerHTML, /earlier/);
      state.locale = "ru";
      assert.equal(reads.length, 1);
      const refresh = enterTraffic();
      assert.equal(table.innerHTML, "");
      assert.equal(month.value, "");
      assert.equal(month.innerHTML, "");
      assert.equal(elements.monthlyTrafficFilter.hidden, true);
      assert.doesNotMatch(status.textContent, /fw_metrics|1 из 2/);
      assert.equal(await refresh, false);
      assert.equal(table.innerHTML, "");
      assert.match(status.textContent, /Не удалось загрузить/);
      assert.equal(elements.connectionWarning.hidden, false);
      reportRead("other", true, () => { retries++; });
      await retry();
      assert.equal(retries, 1);
      online();
      await new Promise(setImmediate); // The online listener starts retry() without returning its promise.
      assert.equal(retries, 2);
      reportRead("other", null);
      assert.equal(elements.connectionWarning.hidden, false);
      assert.equal(reads.length, 2);
      assert.equal(elements.monthlyTrafficRefresh.disabled, false);
      // The adapter captured its own timeout. Dismiss only the notification without a live timer.
      t.mock.method(globalThis, "setTimeout", (close) => { close(); });
      assert.equal(await elements.monthlyTrafficRefresh.onclick(), true);
      assert.equal(elements.toast.message, "Получена месячная выборка");
      assert.equal(reads.length, 3);
      assert.equal(elements.connectionWarning.hidden, true);
      assert.match(table.innerHTML, /old-owner/);
      assert.equal(elements.monthlyTrafficFilter.hidden, true);
      assert.match(status.textContent, /Источник, актуальность и полнота данных по строкам не подтверждены/);
      assert.equal(await enterTraffic(), true);
      month.value = "2026-06";
      month.onchange();
      assert.equal(await elements.monthlyTrafficRefresh.onclick(), false);
      renderTraffic();
      assert.equal(table.innerHTML, "");
      assert.equal(month.innerHTML, "");
      assert.equal(elements.monthlyTrafficFilter.hidden, true);
      assert.doesNotMatch(status.textContent, /fw_metrics|из 2/);
      assert.equal(await elements.monthlyTrafficRefresh.onclick(), true);
      assert.match(status.textContent, /Источник: FWRouter.*0 из 0/);
      assert.doesNotMatch(status.textContent, /fw_metrics/);
      assert.doesNotMatch(table.innerHTML, /old-owner/);
      assert.match(table.innerHTML, /нет строк/);
      assert.equal(reads.length, 6);
    });

    await t.test("identity comes from inventory and client detail, never a shared name", async () => {
      const { combinedInventory } = await import("../static/js/inventory.js");
      const { clientProfile } = await import("../static/js/settings/client-details.js");
      const { scopeSummary } = await import("../static/js/settings/subscriptions.js");
      const connection = { id: "c", name: "same", category: "connections" };
      const module = { id: "m", name: "same", category: "modules" };
      const { moduleSnapshotState } = await import("../static/js/settings/modules.js");
      const runtime = moduleSnapshotState({ enabled: false, status: "active" });
      assert.deepEqual(runtime, { status: "active", active: true });
      assert.deepEqual(moduleSnapshotState({ enabled: true, status: "disabled" }),
        { status: "disabled", active: false });
      assert.deepEqual(moduleSnapshotState({ enabled: false }),
        { status: "unknown", active: null });
      const supplement = [{ id: "c", status: "disabled", active: false }, { id: "m", ...runtime }];
      assert.deepEqual(combinedInventory([], supplement), []);
      assert.equal(combinedInventory([connection], [])[0].category, "connections");
      const joined = combinedInventory([connection, module], supplement);
      assert.deepEqual(joined.map((r) => [r.category, r.moduleStatus]),
        [["connections", "disabled"], ["modules", "active"]]);
      assert.equal(joined[1].active, true);
      assert.throws(() => clientProfile({ name: "same" }, "c"));
      assert.throws(() => clientProfile(module, "c"));
      const card = clientProfile({ id: "x", name: "same", active: false, extra: "private" }, "x");
      assert.equal(card.active, false);
      assert.equal(card.egress, undefined);
      assert.equal("extra" in card, false);
      const sources = [{ id: "a", name: "A" }, { id: "b", name: "B" }];
      assert.match(scopeSummary({ sources, vpnAutoScope: { kind: "all" } }), /без ограничения/);
      assert.match(scopeSummary({ sources, vpnAutoScope: { kind: "subscription" } }), /имя источника неизвестно/);
      assert.match(scopeSummary({ sources, vpnAutoSourceId: "b" }), /: B$/);
      assert.match(scopeSummary({ sources }), /неизвестно/);
    });

    await t.test("shared inventory, stale retries and per-resource access loss", async (t) => {
      const { loadInitialInventory, loadInventory, renderDevices } =
        await import("../static/js/inventory.js");
      const { loadModules, moduleInventoryState } =
        await import("../static/js/settings/modules.js");
      // Only the element sinks used by the real inventory and module renderers.
      const button = () => ({
        classList: { toggle() {} }, setAttribute() {}, removeAttribute() {}, toggleAttribute() {},
      });
      const table = () => ({
        before(bar) { this.bar = bar; }, after(pager) { this.pager = pager; },
        addEventListener(type, handler) { this[type] = handler; },
        contains: () => false, setAttribute() {},
      });
      const admin = table(), settings = table();
      const elements = {
        adminDevicesWrap: admin, settingsClientsWrap: settings, deviceTabs: {},
        settingsClientTabs: {}, deviceCount: {}, adminInventorySource: { closest: button },
        inventoryStatus: {}, inventoryActions: {}, settingsConnectionsAddHeader: {},
        adminDevicesRefresh: button(), settingsClientsRefresh: button(),
        inventoryModulePanel: button(), moduleDetail: { querySelectorAll: () => [] },
        moduleSummary: {}, moduleAdd: {}, moduleFeedback: {}, moduleResumeRow: {},
        moduleResume: {}, moduleDialog: { open: false },
      };
      document.getElementById = (id) => elements[id] ?? null;
      document.createElement = () => ({
        dataset: {}, contains: () => false, querySelector: () => ({}),
        addEventListener(type, handler) { this[type] = handler; },
      });
      const { setupLanguage, renderLanguage } = await import("../static/js/core/language.js");
      const { locales } = await import("../static/js/locales/index.js");
      const options = [];
      elements.localeName = {};
      elements.languagePicker = { addEventListener() {} };
      elements.localeToggle = { ...button(), focus() {} };
      elements.languageOptions = { ...button(), append: (b) => options.push(b), querySelectorAll: () => options };
      const create = document.createElement, listen = document.addEventListener;
      document.createElement = () => ({ ...button(), dataset: {}, append() {} });
      document.addEventListener = () => {};
      setupLanguage(() => { renderLanguage(); renderDevices(); renderDevices(true); });
      document.createElement = create;
      document.addEventListener = listen;
      const changeLanguage = (locale) => elements.languageOptions.onclick({
        target: { closest: () => options.find((b) => b.dataset.locale === locale) },
      });
      assert.deepEqual(options.map((b) => b.lang), Object.keys(locales));
      const filter = (value, tableFilter = "status") =>
        settings.bar.change({ target: { dataset: { tableFilter }, value } });
      const client = { id: "c", name: "LAN-client", category: "lan", active: true };
      const module = { id: "m", name: "Module-M", category: "modules", active: true, status: "active" };
      const connectionId = "connection:0123456789abcdef01234567";
      const items = [{ ...client, egress: "VPN" }, { ...client, id: "b", egress: "DIRECT" },
        { ...module, egress: "VPN" },
        { ...module, id: "p", name: "Module-P", status: "partial" },
        { ...client, id: "n", category: "network", name: "Twin", route: "VPN" },
        { ...client, id: "e", category: "external", name: "Twin", egress: "direct" },
        { ...client, category: "connections", id: connectionId, name: "Link", egress: "DIRECT" }];
      const full = json({ ok: true, data: { items, complete: true } });
      const lifecycleCases = [
        ["managed", "managed", "FWRouter"],
        ["external", "external", "Внешний оператор"],
        ["none", "none", "Управление не настроено"],
        ["older", undefined, "Неизвестно"],
        ["bad", "fixture-private-mode", "Неизвестно"],
      ];
      const modules = json({ ok: true, data: {
        items: [
          { ...module, typeId: "type", enabled: false, connected: true },
          { id: "p", name: "Module-P", typeId: "type", status: "partial", enabled: true, connected: false },
          { id: connectionId, name: "Link", typeId: "external_vpn_module",
            status: "disabled", enabled: false, connected: null, lifecycleMode: "external" },
          ...lifecycleCases.map(([id, lifecycleMode]) => ({
            ...module, id: "module:" + id, typeId: "type",
            enabled: true, connected: true, lifecycleMode,
          })),
        ], types: [], complete: true,
      } });
      let finishFirst;
      replies.push(new Promise((resolve) => { finishFirst = resolve; }),
        json({ ok: true, data: { items, complete: false } }),
        json({ ok: true, data: { items: [client, client], complete: true } }), full,
        modules, json(null, 503), modules);
      const inventoryTabs = [elements.deviceTabs, elements.settingsClientTabs];
      const assertUnknownCounts = () => {
        for (const tabs of inventoryTabs) {
          assert.match(tabs.innerHTML, /class="seg__count">—</);
          assert.doesNotMatch(tabs.innerHTML, /class="seg__count">\d+</);
        }
      };
      const assertConfirmedCounts = () => {
        for (const tabs of inventoryTabs) {
          assert.match(tabs.innerHTML, /data-cat="network">.*?Сети и прочие<span class="seg__count">1</);
          assert.match(tabs.innerHTML, /data-cat="external">.*?Внешние<span class="seg__count">1</);
          const hostTab = tabs.innerHTML.split("</button>").find((tab) => tab.includes('data-cat="host"'));
          assert.match(hostTab, /class="seg__count">0</);
        }
      };
      renderDevices();
      renderDevices(true);
      assertUnknownCounts();
      const first = loadInitialInventory();
      assertUnknownCounts();
      assert.equal(loadInitialInventory(), first);
      changeLanguage("en");
      assert.equal(elements.localeName.textContent, "English");
      assert.match(elements.inventoryStatus.textContent, /Loading inventory/);
      assert.match(elements.settingsClientsRefresh.title, /Refresh/);
      assert.match(settings.innerHTML, /Loading data/);
      assert.match(elements.deviceCount.textContent, /—/);
      assert.equal(loadInventory(), first);
      finishFirst(full);
      assert.equal(await first, true);
      assert.match(settings.innerHTML, />Active</);
      assert.doesNotMatch(settings.innerHTML, /Активен/);
      changeLanguage("ru");
      assert.equal(loadInitialInventory(), undefined);
      assert.match(admin.innerHTML, /badge green/);
      assertConfirmedCounts();
      assert.match(settings.innerHTML, /Политика выхода/);
      const egressCells = /<td>(DIRECT|VPN)<\/td>/g;
      assert.deepEqual(settings.innerHTML.match(egressCells), ["<td>VPN</td>", "<td>DIRECT</td>"]);
      assert.doesNotMatch(admin.innerHTML, /snapshot-egress|<td>(DIRECT|VPN)<\/td>/);
      const beforeFilter = reads.length;
      const sortEgress = () => settings.click({ target: { closest: () => ({ dataset: { tableSort: "snapshot-egress" } }) } });
      sortEgress();
      assert.match(settings.innerHTML, /data-row-id="b".*data-row-id="c".*data-row-id="n"/s);
      sortEgress();
      sortEgress();
      for (const [value, id] of [["DIRECT", "b"], ["VPN", "c"]]) {
        filter(value, "snapshot-egress");
        assert.deepEqual([...settings.innerHTML.matchAll(/data-row-id="([^"]+)"/g)].map((m) => m[1]), [id]);
      }
      filter("", "snapshot-egress");
      assert.equal(reads.length, beforeFilter, "Sorting and filtering must not read the API");

      const partial = loadInventory();
      assertUnknownCounts();
      assert.equal(settings.innerHTML.match(egressCells), null, "Pending inventory is unclassified");
      assert.equal(await partial, false);
      changeLanguage("en");
      assert.match(elements.inventoryStatus.textContent, /Only part.*Showing stale data/);
      assert.match(elements.deviceCount.textContent, /—/);
      changeLanguage("ru");
      assert.match(elements.inventoryStatus.textContent, /часть инвентаря.*устаревшие/);
      assertUnknownCounts();
      assert.equal(settings.innerHTML.match(egressCells), null);
      assert.doesNotMatch(settings.innerHTML, /badge green/);
      filter("deviceActive");
      assert.doesNotMatch(settings.innerHTML, /LAN-client/);
      filter("deviceUnknown");
      assert.match(settings.innerHTML, /LAN-client/);
      assert.equal(await loadInventory(), false);
      assertUnknownCounts();
      const inventoryRetry = loadInventory();
      assert.doesNotMatch(admin.innerHTML, /badge green/);
      assert.match(elements.inventoryStatus.textContent, /устаревшие/);
      assert.equal(await inventoryRetry, true);
      assert.match(admin.innerHTML, /badge green/);
      assertConfirmedCounts();
      filter("");
      assert.deepEqual(settings.innerHTML.match(egressCells), ["<td>VPN</td>", "<td>DIRECT</td>"]);
      filter("module:active");
      assert.equal(await loadModules(), true);
      renderDevices(true);
      assert.match(settings.innerHTML, /data-inventory-module="m"/);
      const refreshingModules = loadModules();
      renderDevices(true);
      assert.doesNotMatch(settings.innerHTML, /data-inventory-module|badge green/);
      assert.equal(await refreshingModules, false);
      const reread = loadModules();
      assert.equal(moduleInventoryState().failed, true);
      renderDevices(true);
      assert.doesNotMatch(settings.innerHTML, /Module-M/);
      filter("module:unknown");
      assert.match(settings.innerHTML, /Module-M/);
      assert.doesNotMatch(settings.innerHTML, /badge green|data-inventory-module/);
      assert.equal(await reread, true);
      assert.equal(moduleInventoryState().failed, false);
      renderDevices(true);
      filter("module:active");
      assert.match(settings.innerHTML, /data-inventory-module="m"/);

      // A filtered page can have no visible matches while activity is unconfirmed.
      const many = Array.from({ length: 25 }, (_, i) => ({ ...client, id: "p" + i, name: "LAN-" + i }));
      const inventoryPage = (revision, items) => json({ ok: true, data: { revision, items, complete: true } });
      replies.push(inventoryPage(5, many), inventoryPage(4, many), inventoryPage(6, [{ ...client, active: "false" }]),
        json(null, 503), inventoryPage(6, many), inventoryPage(7, items));
      filter("deviceActive");
      assert.equal(await loadInventory(), true);
      settings.pager.click({ target: { closest: () => ({ dataset: { tablePage: "1" } }) } });
      assert.match(settings.innerHTML, /LAN-24/);
      for (const reason of [/более старый/, /Некорректный/, /Не удалось загрузить/]) {
        assert.equal(await loadInventory(), false);
        assert.match(elements.inventoryStatus.textContent, reason);
        assert.doesNotMatch(settings.innerHTML, /badge green/);
      }
      const pageRetry = loadInventory();
      changeLanguage("en");
      assert.equal(await pageRetry, true);
      assert.match(settings.innerHTML, /LAN-24/);
      assert.match(settings.innerHTML, />Active</);
      changeLanguage("ru");
      filter("module:active");
      assert.equal(await loadInventory(), true);

      // Reuse the same table hosts: createTable keeps them once mounted.
      const { readDenied } = await import("../static/js/core/backend.js");
      const { setupRecovery } = await import("../static/js/core/interaction.js");
      const { loadServerInventory, loadInitialServers, renderServerInventory } =
        await import("../static/js/admin/server-inventory.js");
      const { loadSubscriptions, renderSubscriptions, setupSubscriptions } =
        await import("../static/js/settings/subscriptions.js");
      const { loadPolicy, loadInitialPolicy, renderPolicy } =
        await import("../static/js/settings/rules.js");
      const { selectModuleFromInventory } = await import("../static/js/settings/modules.js");
      const { setupClientDetails, syncClientRow, renderClientDetails } =
        await import("../static/js/settings/client-details.js");
      const node = () => ({
        ...button(), ...table(), dataset: {}, parentElement: {}, value: "", innerHTML: "", textContent: "",
        classList: { toggle() {}, add() {}, remove() {} },
        append() {}, remove() {}, focus() {}, replaceChildren() {},
        querySelectorAll: () => [], querySelector: () => ({}),
      });
      const el = (id) => elements[id] ??= node();
      const drawer = el("clientDrawer");
      drawer.showModal = () => { drawer.open = true; };
      drawer.addEventListener = (_, close) => { drawer.close = () => { drawer.open = false; close(); }; };
      elements.moduleDetail.replaceChildren = () => {};
      let focused;
      elements.settingsClientsRefresh.focus = () => { focused = "settings"; };
      elements.adminDevicesRefresh.focus = () => { focused = "overview"; };
      admin.querySelectorAll = () => ["c", "b"].map((id) => ({
        dataset: { clientOpen: "id:" + id }, focus() { focused = id; },
      }));
      settings.querySelectorAll = () => [];
      document.getElementById = el;
      document.querySelectorAll = () => [];
      document.querySelector = node;
      document.createElement = node;
      const nav = Object.getOwnPropertyDescriptor(globalThis, "navigator");
      t.after(() => {
        if (nav) Object.defineProperty(globalThis, "navigator", nav);
        else delete globalThis.navigator;
        delete window.addEventListener;
        delete document.querySelectorAll;
        delete document.querySelector;
        delete document.getElementById;
        delete document.createElement;
      });
      Object.defineProperty(globalThis, "navigator", { configurable: true, value: { onLine: true } });
      const online = [];
      window.addEventListener = (name, fn) => { if (name === "online") online.push(fn); };
      let retry;
      t.mock.method(globalThis, "setInterval", (fn) => { retry = fn; });
      t.mock.method(globalThis, "setTimeout", (fn) => { fn(); });
      setupRecovery();
      setupClientDetails();
      const settle = () => new Promise(setImmediate);
      const noRetry = async (initial) => {
        const before = reads.length;
        initial?.();
        await retry();
        online.forEach((fn) => fn());
        await settle();
        assert.equal(reads.length, before);
      };
      const ok = (data) => json({ ok: true, data });
      const exercise = async (key, read, render, data, visible, initial, ...searchTables) => {
        const run = async (response, denied) => {
          replies.push(response);
          const result = await read();
          assert.equal(result?.status ?? result, key === "subscriptions"
            ? (denied ? "unknown" : "success") : !denied);
          render();
          assert.equal(readDenied(key), denied);
          assert.equal(visible(), !denied, key);
          if (denied) await noRetry(initial);
        };
        await run(json(null, 403), true);
        await run(ok({ ...data, revision: 10 }), false);
        const fields = searchTables.map(({ bar }) => {
          const input = { matches: (selector) => selector === "[data-table-search]" };
          bar.querySelector = (selector) => input.matches(selector) ? input : {};
          const type = (value) => {
            input.value = value;
            bar.input({ target: input });
          };
          // A locale redraw can also put the previous query in the value attribute.
          input.defaultValue = "previous-query";
          type("previous-query");
          return { bar, input, type };
        });
        await run(json(null, 401), true);
        if (fields.length) {
          state.locale = "en";
          render();
          for (const { bar, input, type } of fields) {
            assert.equal(input.value, "");
            assert.equal(input.defaultValue, "");
            assert.doesNotMatch(bar.innerHTML, /previous-query/);
            type("new-query");
          }
          state.locale = "ru";
          render();
        }
        await run(json(null, 503), true);
        for (const { input, type } of fields) {
          assert.equal(input.value, "new-query");
          type("");
        }
        await run(ok({}), true);
        await run(ok({ ...data, revision: 1 }), false);
      };
      const contains = (...ids) => ids.some((id) =>
        /private-/.test(el(id).textContent + el(id).innerHTML + el(id).value));
      const autoButton = el("serverAutoReturn"), serverTable = el("autoServerTable");
      const adminLink = el("serverAdminLink");
      const serverPage = await readFile(new URL("../index.html", import.meta.url), "utf8");
      assert.match(serverPage, /<a id="serverAdminLink"[^>]* hidden href="\/\?view=admin#admin-autolist" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer"/);
      serverTable.before = (bar) => {
        serverTable.bar = bar;
        bar.addEventListener = (name, fn) => { bar[name] = fn; };
      };
      const serverFilter = (tableFilter, value) =>
        serverTable.bar.change({ target: { dataset: { tableFilter }, value } });
      autoButton.setAttribute = (key, value) => { autoButton[key] = String(value); };
      autoButton.removeAttribute = (key) => { delete autoButton[key]; };
      await exercise("servers", loadServerInventory, renderServerInventory, {
        items: [{ id: "s", name: "private-server", countryCode: "de", providerName: "private-source",
          present: true, auto: { enabled: false, eligible: false } }],
        selection: { mode: "manual", targetServerId: "s" }, activeServerId: "s",
        routing: { mode: "VPN", vpnState: "up" },
        vpnAuto: { scope: { kind: "subscription", name: "private-scope" } },
      }, () => {
        const visible = contains("autoServerTable", "adminServerCurrent", "activeServerSource", "serverFeedback", "serverScope");
        assert.equal(adminLink.hidden, !visible);
        return visible;
      },
      loadInitialServers, serverTable);
      const feedback = el("serverFeedback"), source = el("activeServerSource");
      assert.match(serverTable.innerHTML, />Вручную<.*Выключено/s);
      assert.match(feedback.textContent, /Цель по снимку: private-server. Подключение не подтверждено/);
      assert.doesNotMatch(source.textContent, /private-source/);
      assert.match(adminLink.textContent, /VPN-auto/);
      assert.match(serverTable.bar.innerHTML, /data-table-filter="auto"/);
      serverFilter("auto", "off");
      assert.match(serverTable.innerHTML, /private-server/);
      serverFilter("auto", "");
      const twin = { name: "Twin", present: true, canSelect: true, providerName: "Provider" };
      const servers = {
        routing: { mode: "GLOBAL" }, vpnAuto: { scope: { kind: "subscription", name: "Scope" } },
        selection: { mode: "auto", targetServerId: "in", autoAvailable: true },
        items: [
          { ...twin, id: "out", auto: { enabled: true, eligible: false } },
          { ...twin, id: "in", auto: { enabled: true, eligible: true } },
          { ...twin, id: "bad", auto: { enabled: false, eligible: true } },
          { ...twin, id: "gone", present: false, auto: { enabled: true, eligible: true } },
        ],
      };
      const row = (key) => serverTable.innerHTML.split('data-row-id="' + key + '"')[1].split("</tr>")[0];
      const noSelection = () => {
        assert.doesNotMatch(serverTable.innerHTML, />Авто<|>Кандидат<|Provider/);
        assert.equal(autoButton["aria-pressed"], undefined);
        assert.equal(el("serverAutoText").textContent, "VPN-auto");
        assert.equal(el("modeTitle").textContent, "Режим неизвестен");
        assert.equal(el("serverScope").textContent, "Охват неизвестен");
        assert.doesNotMatch(source.textContent + feedback.textContent, /Авто|Twin|кандидатов/);
      };
      replies.push(ok(servers), json(null, 503), ok(servers));
      await loadServerInventory();
      assert.match(row("in"), />Авто<.*>Кандидат</s);
      assert.match(row("out"), />Включено, не кандидат</);
      assert.doesNotMatch(row("out"), />Авто</);
      for (const key of ["bad", "gone"]) assert.match(row(key), /server-auto-cell">Неизвестно</);
      assert.doesNotMatch(serverTable.innerHTML, /role="switch"|>Доступен<|>Текущий</);
      assert.equal(autoButton["aria-pressed"], "true");
      assert.equal(source.textContent, "Выбор по снимку: Авто");
      const serverReads = reads.length;
      const listed = () => Array.from(serverTable.innerHTML.matchAll(/data-row-id="([^"]+)"/g), (m) => m[1]);
      serverFilter("auto", "excluded");
      assert.deepEqual(listed(), ["out"]);
      serverFilter("auto", "unknown");
      assert.deepEqual(listed(), ["bad", "gone"]);
      serverFilter("auto", "candidate");
      serverFilter("availability", "unavailable");
      assert.deepEqual(listed(), []);
      serverFilter("availability", "unknown");
      assert.deepEqual(listed(), ["in"]);
      assert.equal(el("serverCount").textContent, "1 / 4 в списке");
      assert.equal(reads.length, serverReads);
      serverFilter("auto", "");
      serverFilter("availability", "");
      await loadServerInventory();
      noSelection();
      assert.equal(adminLink.hidden, true);
      serverFilter("auto", "candidate");
      assert.deepEqual(listed(), []);
      const reloadServers = loadServerInventory();
      noSelection();
      assert.match(feedback.textContent, /устарели/);
      assert.equal(await reloadServers, true);
      assert.equal(adminLink.hidden, false);
      assert.deepEqual(listed(), ["in"]);
      serverFilter("auto", "");
      assert.match(feedback.textContent, /Цель по снимку: Twin/);
      assert.equal(el("serverScope").textContent, "Источник: Scope");
      for (const targetServerId of ["out", "gone", "bad"]) {
        replies.push(ok({ ...servers, selection: { ...servers.selection, targetServerId } }));
        await loadServerInventory();
        assert.doesNotMatch(row(targetServerId), />Авто</);
        assert.match(feedback.textContent, /Цель не подтверждена/);
      }
      replies.push(ok({ ...servers, selection: { ...servers.selection, autoAvailable: false } }),
        json(null, 503), ok(servers));
      await loadServerInventory();
      assert.doesNotMatch(row("in"), />Авто<|>Кандидат</);
      assert.match(feedback.textContent, /нет подтверждённых кандидатов/);
      await loadServerInventory();
      noSelection();
      assert.equal(await loadServerInventory(), true);
      await t.test("read-only server rows show only confirmed latency without a selection button", async (clock) => {
        let now = Date.parse("2026-04-02T10:00:00Z"), expire;
        clock.mock.method(Date, "now", () => now);
        globalThis.setTimeout.mock.mockImplementationOnce((fn) => { expire = fn; });
        const observation = {
          state: "available", checkedAt: "2026-04-02T10:00:00Z", freshUntil: "2026-04-02T10:01:00Z",
        };
        const item = (id, check) => ({ ...twin, id, check: { ...observation, ...check } });
        replies.push(ok({ items: [
          { ...item("zero", { latencyMs: 0 }), auto: { priority: 0 } }, item("timed", { latencyMs: 17 }),
          item("missing", {}), item("invalid", { latencyMs: -1 }),
          item("unconfirmed", { latencyMs: 28, freshUntil: undefined }),
          item("failed", { latencyMs: 32, state: "failed" }),
          item("undated", { latencyMs: 43, checkedAt: null }),
          item("future", { latencyMs: 54, checkedAt: "2026-04-02T10:00:01Z", freshUntil: null }),
          item("bad-expiry", { latencyMs: 65, freshUntil: "invalid" }),
          item("empty-window", { latencyMs: 76, freshUntil: observation.checkedAt }),
        ] }), json(null, 503), ok(servers));
        assert.equal(await loadServerInventory(), true);
        // Check the visible cell separately from its hover title and accessible description.
        const cell = (id, index) => row(id).split("</td>")[index].replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
        const visible = (id) => cell(id, 1);
        const caption = (id) => {
          const html = row(id).split("</td>")[1];
          const title = / title="([^"]+)"/.exec(html)?.[1];
          assert.ok(title, id);
          assert.equal(/ aria-label="([^"]+)"/.exec(html)?.[1], title, id);
          return title;
        };
        assert.doesNotMatch(serverTable.innerHTML, /data-server-trigger|data-priority|role="button"|Ручной выбор недоступен/);
        assert.equal(cell("zero", 3), "0");
        assert.equal(cell("timed", 3), "—");
        assert.equal(visible("zero"), "Доступен 0 мс");
        assert.equal(visible("timed"), "Доступен 17 мс");
        assert.equal(visible("missing"), "Доступен Нет данных");
        assert.equal(visible("invalid"), "Доступен Нет данных");
        assert.equal(visible("unconfirmed"), "Неизвестно Ранее: 28 мс");
        assert.match(caption("unconfirmed"), /В кэше: Доступен/);
        for (const id of ["undated", "future", "bad-expiry", "empty-window"]) {
          assert.equal(visible(id), "Неизвестно");
          assert.doesNotMatch(caption(id), /В кэше:|Ранее:/);
        }
        assert.equal(visible("failed"), "Ошибка проверки");
        const beforeExpiry = reads.length;
        now = Date.parse(observation.freshUntil);
        expire();
        assert.equal(visible("timed"), "Неизвестно Ранее: 17 мс");
        assert.match(caption("timed"), /В кэше: Доступен/);
        assert.match(caption("failed"), /В кэше: Ошибка проверки/);
        assert.equal(reads.length, beforeExpiry);
        assert.equal(await loadServerInventory(), false);
        assert.equal(visible("timed"), "Неизвестно");
        assert.doesNotMatch(caption("timed"), /В кэше:|Ранее:/);
        assert.doesNotMatch(caption("failed"), /В кэше:|Ранее:/);
        assert.equal(await loadServerInventory(), true);
      });
      await exercise("subscriptions", loadSubscriptions, renderSubscriptions, {
        sources: [{ id: "s", name: "private-subscription" }], vpnAutoSourceId: "s",
      }, () => contains("subscriptionsList", "subscriptionDetail", "subscriptionsSummary"));
      setupSubscriptions();
      const list = el("subscriptionsList"), scope = el("subscriptionsSummary");
      list.querySelector = () => null;
      const a = { id: "ref-a", name: "Twin" }, b = { id: "ref-b", name: "Twin", enabled: false };
      const restricted = { sources: [a, b], vpnAutoSourceId: b.id, vpnAutoScope: { kind: "subscription" } };
      replies.push(ok(restricted), json(null, 503), ok({ ...restricted, sources: [b, a] }),
        ok({ ...restricted, vpnAutoScope: { kind: "all" } }), ok({ ...restricted, sources: [a] }));
      const marked = () => list.innerHTML.split("</button>").filter(Boolean).map((s) => s.includes("Ограничение VPN-auto"));
      await loadSubscriptions();
      assert.match(list.innerHTML, /data-source="0" aria-pressed="true"/);
      assert.doesNotMatch(list.innerHTML, /ref-a|ref-b/);
      assert.deepEqual(marked(), [false, true]);
      list.onclick({ target: { closest: () => ({ dataset: { source: "1" } }) } });
      assert.match(list.innerHTML, /data-source="1" aria-pressed="true"/);
      assert.deepEqual(marked(), [false, true]);
      await loadSubscriptions();
      assert.match(scope.textContent, /неизвестно/);
      assert.doesNotMatch(list.innerHTML, /Ограничение VPN-auto/);
      await loadSubscriptions();
      assert.deepEqual(marked(), [true, false]);
      await loadSubscriptions();
      assert.match(scope.textContent, /неизвестно/);
      assert.doesNotMatch(list.innerHTML, /Ограничение VPN-auto/);
      await loadSubscriptions();
      assert.doesNotMatch(list.innerHTML, /Ограничение VPN-auto/);
      const details = el("subscriptionDetail");
      const counted = { sources: [
        { ...a, enabled: true, serverCount: 0 },
        { ...b, serverCount: -1 },
        { id: "large", name: "Large", serverCount: Number.MAX_SAFE_INTEGER + 1 },
      ] };
      replies.push(ok(counted), json(null, 503), ok({ sources: [{ ...a, enabled: false, serverCount: 3 }] }));
      await loadSubscriptions();
      assert.match(list.innerHTML, /Серверов: 0</);
      assert.equal(list.innerHTML.match(/Серверов: —</g)?.length, 2);
      assert.match(details.innerHTML, /Источник включён<\/dt><dd>Да<.*Серверов в инвентаре<\/dt><dd>0</);
      await loadSubscriptions();
      assert.match(el("subscriptionFeedback").textContent, /данные устарели/);
      assert.doesNotMatch(list.innerHTML, /Серверов: \d/);
      assert.match(details.innerHTML, /Источник включён<\/dt><dd>Нет данных<.*Серверов в инвентаре<\/dt><dd>Нет данных</);
      list.onclick({ target: { closest: () => ({ dataset: { source: "1" } }) } });
      assert.doesNotMatch(details.innerHTML, /<dd>Нет<\/dd>|<dd>-1</);
      await loadSubscriptions();
      assert.match(list.innerHTML, /Серверов: 3</);
      assert.match(details.innerHTML, /Источник включён<\/dt><dd>Нет<.*Серверов в инвентаре<\/dt><dd>3</);
      replies.push(ok({ sources: [] }), json(null, 503), ok({ sources: [] }));
      await loadSubscriptions();
      assert.match(list.innerHTML, /Нет сохранённых источников/);
      await loadSubscriptions();
      assert.match(list.innerHTML, /Нет данных/);
      assert.equal(details.innerHTML, "");
      await loadSubscriptions();
      assert.match(list.innerHTML, /Нет сохранённых источников/);
      await exercise("rules", loadPolicy, renderPolicy, {
        groups: { manual: { source: "private-source" } },
        refilter: { source: "private-filter" }, rawRules: "private-raw",
      }, () => contains("refilterFacts", "rulesPolicyView", "rulesText"), loadInitialPolicy);
      assert.equal(el("rawRulesEditor").hidden, true);
      assert.equal(el("rulesText").value, "");
      assert.equal(el("updateRefilter").hidden, true);
      assert.equal(el("rulesEditorLink").hidden, false);
      const policyWith = (refilter, configuration, decision) => ok({
        groups: {
          protected: { decision: "DIRECT", configuration: "unknown" },
          default: { decision, configuration, runtime: "applied" },
        },
        refilter: { configuration: refilter, runtime: "unknown" },
      });
      const operation = el("refilterFacts"), policyView = el("rulesPolicyView");
      const defaultRow = () => policyView.innerHTML.split('data-block="default"')[1] || "";
      const unconfirmed = () => {
        assert.match(defaultRow(), /Сохранённый выбор: Нет данных.*Сохранение не подтверждено/);
        assert.doesNotMatch(defaultRow(), /DIRECT|VPN|Выбор по умолчанию сохранён|Применено/);
      };
      const unknownOperation = () => {
        assert.match(operation.innerHTML, /Результат обновления правил.*Нет данных/);
        assert.doesNotMatch(operation.innerHTML, /Выполнялась|Завершилась|Сохранена|Применено|badge green/);
      };
      replies.push(policyWith("not_configured", "saved", "DIRECT"), json(null, 503),
        policyWith("running", "unknown", "DIRECT"), policyWith("failed", "saved", { mode: "VPN" }),
        policyWith("success", "saved", "VPN"), json(null, 403));
      await loadPolicy();
      assert.match(policyView.innerHTML, /Встроенное правило/);
      assert.match(defaultRow(), /Сохранённый выбор: DIRECT.*Выбор по умолчанию сохранён/);
      assert.doesNotMatch(defaultRow(), /Применено/);
      unknownOperation();
      await loadPolicy();
      assert.match(el("refilterProgress").textContent, /устаревшие данные/);
      unconfirmed();
      const rereadPolicy = loadPolicy();
      assert.match(el("refilterProgress").textContent, /устаревшие данные/);
      assert.equal(await rereadPolicy, true);
      assert.equal(el("refilterProgress").textContent, "");
      unconfirmed();
      unknownOperation();
      await loadPolicy();
      unconfirmed();
      unknownOperation();
      await loadPolicy();
      assert.match(defaultRow(), /Сохранённый выбор: VPN.*Выбор по умолчанию сохранён/);
      assert.doesNotMatch(defaultRow(), /Применено/);
      unknownOperation();
      await loadPolicy();
      assert.equal(policyView.innerHTML, "");
      unknownOperation();
      replies.push(policyWith("unknown", "unknown", "VPN"));
      assert.equal(await loadPolicy(), true);
      unconfirmed();
      unknownOperation();
      replies.push(ok({ groups: {}, refilter: { lastUpdate: "saved" } }), json(null, 503),
        policyWith("unknown", "unknown", "VPN"));
      await loadPolicy();
      assert.match(operation.innerHTML, /Сохранено, применение не подтверждено/);
      await loadPolicy();
      unknownOperation();
      assert.equal(await loadPolicy(), true);
      unknownOperation();
      filter("");
      for (const [id, name, status, configured] of [
        ["p", "Module-P", "Частично работает", "Включён"],
        [connectionId, "Link", "Неизвестно", "Выключен"],
        ["m", "Module-M", "Активен", "Выключен"],
      ]) {
        selectModuleFromInventory(id);
        const detail = elements.moduleDetail.innerHTML;
        assert.ok(detail.includes(`<h4>${name}</h4>`));
        assert.ok(detail.split("</div>")[0].includes(`>${status}</span>`));
        assert.ok(detail.includes(`>${configured}</span>`));
        assert.match(detail, /Связь и доступность.*Не подтверждены/);
        assert.doesNotMatch(detail, /Установлено|Нет соединения|>Доступен<|>Недоступен</);
        if (id === connectionId) {
          assert.match(detail, /Внешняя регистрация/);
          assert.match(detail, /Внешний VPN-модуль/);
          assert.doesNotMatch(detail, /data-module-action|>Отключён<|Кто управляет/);
        }
      }
      for (const [id, , owner] of lifecycleCases) {
        selectModuleFromInventory("module:" + id);
        const detail = elements.moduleDetail.innerHTML;
        assert.ok(detail.includes(`<dt>Кто управляет</dt><dd>${owner}</dd>`));
        assert.match(detail, /<span class="badge green">Активен<\/span>/);
        assert.match(detail, /Связь и доступность.*Не подтверждены/);
        assert.doesNotMatch(detail, /data-module-action|fixture-private-mode/);
      }
      assert.equal(elements.moduleAdd.disabled, true);
      await exercise("modules", loadModules, () => renderDevices(true), {
        items: [{ ...module, typeId: "type" }], types: [], complete: true,
      }, () => /data-inventory-module/.test(settings.innerHTML));
      assert.equal(moduleInventoryState().selectedId, null);
      assert.equal(elements.moduleDetail.innerHTML, "");
      assert.match(settings.innerHTML, /LAN-client/);

      const bounds = (day) => new Date(Date.UTC(2025, 0, day)).toISOString();
      const bucket = (n) => ({ startAt: bounds(n + 1), endAt: bounds(n + 2),
        rxBytes: n === 0 ? 123 : null, txBytes: n === 0 ? 0 : null, coveredSeconds: n === 0 ? 30 : 0 });
      const measuredData = { schema_version: 1, source: "fw_metrics", scope: "client", status: "ok",
        clientId: "b", empty: false, complete: false,
        period: { startAt: bounds(1), endAt: bounds(8), stepSeconds: 86400 },
        totals: { rxBytes: 123, txBytes: 0, coveredSeconds: 30 },
        buckets: Array.from({ length: 7 }, (_, i) => bucket(i)) };
      // An old accounting key can link only to its current profile, never a name match.
      {
        const { enterTraffic, setupTraffic } = await import("../static/js/core/traffic.js");
        document.documentElement.dataset.view = "statistics";
        setupTraffic();
        const monthly = el("monthlyTrafficTable");
        el("monthlyTrafficRefresh").focus = () => { focused = "monthly"; };
        const opener = (index) => ({
          ...node(), isConnected: true, dataset: { monthlyCard: String(index) },
        });
        const click = (button) => monthly.onclick({ target: { closest: () => button } });
        replies.push(ok({ ...measuredData, scope: "wan", clientId: null }),
          ok({ aggregation: "subject-calendar-month", complete: false,
          items: ["n", "e", "m", "missing"].map((subject_id, i) => ({
            subject_id, subjectName: "Twin", period_month: i ? "2026-06" : "2026-05",
          })) }));
        assert.equal(await enterTraffic(), true);
        assert.match(el("trafficMetrics").innerHTML, /123 B/);
        assert.equal(el("trafficPeriodControls").hidden, true);
        assert.equal(el("trafficMeasuredControls").hidden, false);
        assert.match(monthly.innerHTML, /data-monthly-card="1">Текущая карточка/);
        assert.match(el("monthlyTrafficStatus").textContent, /устройство могло быть другим/);

        let resolveProfile;
        replies.push(full, new Promise((resolve) => { resolveProfile = resolve; }));
        const second = opener(1);
        await Promise.all([click(opener(0)), click(second)]);
        assert.equal(drawer.open, true);
        assert.match(el("clientProfileStatus").textContent, /Загрузка/);
        assert.doesNotMatch(el("clientDetailName").textContent, /Twin/);
        resolveProfile(ok({ id: "e", name: "Current", category: "external" }));
        await settle();
        assert.equal(el("clientDetailName").textContent, "Current");
        for (const response of [json(null, 404), ok({ id: "n", name: "Twin" }), json(null, 403)]) {
          replies.push(response);
          await el("clientProfileRefresh").onclick();
          assert.doesNotMatch(el("clientDetailName").textContent, /Current|Twin/);
          assert.match(el("clientProfileStatus").textContent, /недоступны/);
        }
        second.isConnected = false;
        drawer.close();
        assert.equal(focused, "monthly");
        await click(opener(1)); // A denied profile cannot be revived by the monthly table.
        assert.equal(drawer.open, false);

        replies.push(ok({ items, complete: false }), ok({ items: [...items, client], complete: true }), full, full);
        for (const index of [0, 0, 3, 2]) {
          await click(opener(index));
          assert.equal(drawer.open, false);
        }
        replies.push(full, full);
        const first = opener(0);
        const previous = click(first);
        el("monthlyTrafficMonth").value = "2026-06";
        el("monthlyTrafficMonth").onchange();
        first.isConnected = false;
        await previous;
        assert.equal(drawer.open, false);
        el("monthlyTrafficMonth").value = "";
        el("monthlyTrafficMonth").onchange();
        const leaving = click(opener(0));
        document.documentElement.dataset.view = "admin";
        await leaving;
        assert.equal(drawer.open, false);
      }

      // Only a native button opens a card from the overview. Same name, distinct IDs.
      const activate = (host, id, viaButton = true) => {
        const key = "id:" + id;
        const opener = { dataset: { clientOpen: key } };
        const row = { dataset: { clientRow: key } };
        host.onclick({ target: { closest: (selector) =>
          selector === "[data-client-open]" && viaButton ? opener
            : selector === "[data-client-row]" ? row : null } });
      };
      assert.match(admin.innerHTML, /<button [^>]*data-client-open="id:c"/);
      assert.match(admin.innerHTML, /data-client-open="id:b"/);
      assert.doesNotMatch(settings.innerHTML, /data-client-open="id:(m|connection:[0-9a-f]{24})"/);
      await noRetry(() => {
        renderDevices();
        activate(admin, "c", false);
        activate(admin, "missing");
        activate(settings, "m");
        activate(settings, connectionId);
      });
      const profile = { id: "c", name: "private-card", address: "private-address", category: "network",
        desiredMode: "GLOBAL", egress: "VPN", appliedMode: "DIRECT", applyState: "pending" };
      const refresh = el("clientProfileRefresh").onclick;
      const hidden = () => {
        renderClientDetails();
        assert.equal(contains("clientDetailName", "clientOverview", "clientExtras"), false);
        assert.doesNotMatch(el("clientDetailName").textContent, /LAN-client/);
        assert.doesNotMatch(el("clientOverview").innerHTML, /Сети и прочие|Networks and other entries/);
        assert.match(elements.deviceTabs.innerHTML, /Сети и прочие/);
        assert.match(el("clientProfileStatus").textContent, /недоступны/);
        assert.match(settings.innerHTML, /LAN-client/);
      };
      replies.push(ok(profile), json(null, 403));
      const beforeCard = reads.length;
      activate(settings, "c");
      await settle();
      assert.equal(reads.length, beforeCard + 1);
      assert.equal(el("clientPeriodControls").hidden, true);
      assert.equal(el("clientPeriod").innerHTML, "");
      assert.equal(el("clientPeriod").onchange, undefined);
      assert.equal(el("clientRefresh").onclick, undefined);
      assert.equal(el("clientProfileRefresh").hidden, false);
      assert.match(el("clientTrafficStatus").textContent, /Детализация трафика для этого клиента недоступна/);
      assert.equal(el("clientTrafficBody").innerHTML, "");
      assert.match(el("clientDomainRows").innerHTML, /Статистика DNS для этого клиента недоступна/);
      assert.equal(el("clientDetailName").textContent, profile.name);
      assert.match(el("clientOverview").innerHTML, /Сети и прочие/);
      assert.match(el("clientOverview").innerHTML, /Сохранённый режим<\/dt><dd>GLOBAL/);
      assert.match(el("clientOverview").innerHTML, /Политика выхода<\/dt><dd>VPN/);
      assert.match(el("clientOverview").innerHTML, /Последний применённый режим<\/dt><dd>DIRECT/);
      assert.match(el("clientOverview").innerHTML, /Ожидает применения/);
      assert.match(el("clientOverview").innerHTML, /Наблюдаемый выход<\/dt><dd>Неизвестно/);
      state.locale = "en";
      renderDevices();
      renderClientDetails();
      assert.match(elements.deviceTabs.innerHTML, /Networks and other entries/);
      assert.match(el("clientOverview").innerHTML, /Networks and other entries/);
      state.locale = "ru";
      renderDevices();
      await refresh();
      syncClientRow({ ...client, address: "private-fallback" });
      hidden();
      drawer.close();
      assert.equal(focused, "settings");
      replies.push(ok({ id: "b", name: "other", category: "external" }));
      activate(admin, "b");
      await settle();
      assert.equal(el("clientDetailName").textContent, "other");
      assert.match(el("clientOverview").innerHTML, /Внешние/);
      assert.match(el("clientOverview").innerHTML, /Последний применённый режим<\/dt><dd>Неизвестно/);
      assert.doesNotMatch(el("clientOverview").innerHTML, /DIRECT|VPN|GLOBAL/);
      renderDevices();
      drawer.close();
      assert.equal(focused, "b");
      await noRetry(() => activate(admin, "c"));
      hidden();
      for (const response of [json(null, 503), ok({ ...profile, id: "b" })]) {
        replies.push(response);
        await refresh();
        hidden();
        await noRetry();
      }
      replies.push(ok(profile));
      await refresh();
      assert.equal(el("clientDetailName").textContent, profile.name);

      selectModuleFromInventory("m");
      let release;
      replies.push(new Promise((resolve) => { release = resolve; }));
      const pending = refresh();
      await exercise("inventory", loadInventory, () => {
        renderDevices();
        renderDevices(true);
        assert.equal(moduleInventoryState().selectedId, null);
        if (readDenied("inventory")) assert.equal(settings.innerHTML.match(egressCells), null);
        assert.equal(moduleInventoryState().items.length, 1);
      }, { items, complete: true }, () => /LAN-client|Module-M/.test(admin.innerHTML + settings.innerHTML),
      loadInitialInventory, admin, settings);
      release(ok(profile));
      await pending;
      assert.equal(drawer.open, false);
      assert.equal(focused, "overview");
      assert.equal(contains("clientDetailName", "clientOverview", "clientExtras"), false);
      assert.equal(elements.moduleDetail.innerHTML, "");

      // The confirmed profile opts into DNS. A bounded page must be sorted at source.
      const period = { weeks: 1, startAt: "2026-04-01T00:00:00Z", endAt: "2026-04-08T00:00:00Z" };
      const domain = { domain: "zero.example", queries: 3, lastSeenAt: period.startAt,
        trafficBytes: 0, trafficAttribution: "measured" };
      const report = { clientId: "b", period, complete: true, dns: { trafficAttribution: "unavailable",
        items: [domain, { ...domain, domain: "unknown.example", trafficAttribution: undefined, trafficBytes: 42 }] } };
      replies.push(ok({ id: "b", name: "Current B", dnsAvailable: true }), ok(report));
      activate(settings, "b");
      await settle();
      const domains = el("clientDomainRows");
      assert.equal(el("clientPeriodControls").hidden, false);
      assert.match(domains.innerHTML, /zero.example.*>0 B</);
      assert.match(domains.innerHTML, /unknown.example/);
      assert.doesNotMatch(domains.innerHTML, /42 B/);
      const reloadDns = el("clientRefresh").onclick;
      for (const bad of [{ ...report, clientId: "c" }, { ...report, complete: false }]) {
        replies.push(ok(bad));
        await reloadDns();
        assert.doesNotMatch(domains.innerHTML, /zero.example/);
        assert.match(el("clientTrafficStatus").textContent, /Не удалось/);
      }
      const page = { ...report, complete: false, dns: { truncated: true,
        items: Array.from({ length: 500 }, (_, i) => ({ ...domain, domain: "example" + i + ".org" })) } };
      replies.push(ok(page), ok(report), json(null, 403));
      await reloadDns();
      assert.match(domains.innerHTML, /example0.org/);
      assert.match(el("clientDnsNote").textContent, /часть доменов/);
      await domains.onclick({ target: { closest: () => ({ dataset: { dnsSort: "domain" } }) } });
      assert.match(domains.innerHTML, /unknown.example.*zero.example/);
      await reloadDns();
      assert.doesNotMatch(domains.innerHTML, /zero.example/);
      assert.match(el("clientTrafficStatus").textContent, /Нет доступа/);
      await noRetry();
      drawer.close();
      assert.equal(domains.innerHTML, "");

      // A pending/failed refresh is not proof this open client disappeared.
      replies.push(ok({ id: "b", name: "Current B", category: "lan", active: true,
        desiredMode: "VPN", egress: "VPN", appliedMode: "DIRECT", applyState: "pending" }), ok(measuredData));
      activate(settings, "b");
      await settle();
      assert.equal(drawer.open, true);
      assert.match(el("clientOverview").innerHTML, /Активен|VPN/);

      assert.match(el("clientMeasuredTraffic").innerHTML, /123 B/);
      assert.match(el("clientMeasuredTraffic").innerHTML, /Покрытие периода/);
      const { validateMeasuredPeriod } = await import("../static/js/core/traffic-report.js");
      const validate = (data) => validateMeasuredPeriod(data, { weeks: 1, subjectId: "b" });
      assert.throws(() => validate({ ...measuredData, clientId: "c" }));
      assert.throws(() => validate({ ...measuredData, totals: { ...measuredData.totals, rxBytes: 124 } }));
      assert.throws(() => validate({ ...measuredData, complete: true }));
      const noBytes = { rxBytes: null, txBytes: null, coveredSeconds: 0 };
      const crossing = measuredData.buckets.map((b, i) => i === 0 ? { ...b, ...noBytes, coveredSeconds: 2 }
        : i === 1 ? { ...b, rxBytes: 123, txBytes: 0, coveredSeconds: 28 } : b);
      assert.equal(validate({ ...measuredData, buckets: crossing }).buckets[0].rxBytes, null);
      assert.throws(() => validate({ ...measuredData, buckets: [crossing[0], ...measuredData.buckets.slice(1)] }));
      assert.equal(validate({ ...measuredData, empty: true, totals: noBytes,
        buckets: measuredData.buckets.map((b) => ({ ...b, ...noBytes })) }).empty, true);

      const withoutClient = items.filter(({ id }) => id !== "b");
      let settlePartial;
      replies.push(new Promise((resolve) => { settlePartial = resolve; }));
      const incomplete = loadInventory();
      assert.equal(drawer.open, true);
      assert.doesNotMatch(settings.innerHTML + admin.innerHTML, /badge green/);
      assert.match(el("clientProfileStatus").textContent, /Инвентарь обновляется/);
      assert.doesNotMatch(el("clientOverview").innerHTML, /Активен|VPN|DIRECT/);
      settlePartial(ok({ items: withoutClient, complete: false }));
      assert.equal(await incomplete, false);
      assert.equal(drawer.open, true);
      assert.match(el("clientProfileStatus").textContent, /Снимок инвентаря устарел/);
      assert.doesNotMatch(el("clientOverview").innerHTML, /Активен|VPN|DIRECT/);

      replies.push(ok({ items: withoutClient, complete: true }));
      assert.equal(await loadInventory(), true);
      assert.equal(drawer.open, false);
      assert.equal(focused, "settings");
      assert.doesNotMatch(el("clientDetailName").textContent, /Current B/);
    });

    await t.test("only a valid observation window can establish a current state", async () => {
      const { serverStatus, latencyOf, availabilityColumn } =
        await import("../static/js/admin/server-inventory.js");
      const { checkState } = await import("../static/js/settings/health.js");
      const times = { checkedAt: "2026-04-02T10:00:00Z", freshUntil: "2026-04-02T10:01:00Z" };
      const at = Date.parse(times.checkedAt), end = Date.parse(times.freshUntil);
      const check = { ...times, state: "available", latencyMs: 0 };
      const row = { present: true, check };
      assert.equal(serverStatus(row, false, at), "available");
      assert.equal(serverStatus(row, false, end - 1), "available");
      assert.equal(serverStatus(row, false, end), "unknown");
      assert.equal(serverStatus(row, false, end + 1), "unknown");
      assert.equal(serverStatus(row, true, at), "unknown");
      assert.equal(serverStatus({ ...row, present: false }, false, end), "removed");
      assert.equal(checkState({ ...times, state: "ok" }, at), "ok");
      assert.equal(checkState({ ...times, state: "ok" }, end), "unknown");
      assert.equal(checkState({ ...times, state: "ok" }, at, true), "unknown");
      assert.equal(checkState({ ...times, state: "stale" }, at), "unknown");
      for (const bad of [{ checkedAt: times.freshUntil }, { checkedAt: null },
        { freshUntil: undefined }, { freshUntil: "tomorrow" },
        { checkedAt: "2026-02-30T10:00:00Z" }, { checkedAt: "2026-04-02T10:00:01Z" }]) {
        assert.equal(serverStatus({ check: { ...check, ...bad } }, false, at), "unknown");
        assert.equal(checkState({ ...times, ...bad, state: "ok" }, at), "unknown");
      }
      const unknown = { check: { ...check, freshUntil: undefined } };
      const removed = { ...row, present: false };
      assert.equal(latencyOf(unknown), null);
      const { orderRows } = await import("../static/js/core/table.js");
      assert.equal(availabilityColumn.sort(unknown), "Неизвестно");
      assert.deepEqual(orderRows([removed, unknown], availabilityColumn, "asc"), [unknown, removed]);
      assert.deepEqual(orderRows([unknown, removed], availabilityColumn, "desc"), [removed, unknown]);
    });

    await t.test("read-only UI leaves out the unsupported external IP section", async (t) => {
      const { renderEgress } = await import("../static/js/admin/egress.js");
      const section = { hidden: false };
      const elements = {
        refreshEgress: { closest: () => section, toggleAttribute() {}, removeAttribute() {} },
        egressDirectIp: {}, egressVpnIp: {}, egressStatus: {},
      };
      const previousGetById = Object.getOwnPropertyDescriptor(document, "getElementById");
      t.after(() => {
        if (previousGetById) Object.defineProperty(document, "getElementById", previousGetById);
        else delete document.getElementById;
      });
      document.getElementById = (id) => elements[id] ?? null;

      renderEgress();
      assert.equal(section.hidden, true);
    });

    await t.test("a Mihomo observation is not the selected server or proof of a working VPN", async (t) => {
      const { renderServerObservation } = await import("../static/js/admin/server-inventory.js");
      const heading = {}, badge = {}, name = {}, flag = {};
      const elements = { adminVpnState: badge, adminServerCurrent: name, activeFlag: flag };
      document.getElementById = (id) => elements[id];
      document.querySelector = () => heading;
      t.after(() => { delete document.getElementById; delete document.querySelector; });
      const snapshot = {
        selection: { targetServerId: "b" },
        items: [
          { id: "a", name: "cached", countryCode: "de", present: true },
          { id: "b", name: "target", countryCode: "nl", present: true },
          { id: "removed", name: "gone", countryCode: "fi", present: false },
          { id: "unconfirmed", name: "unconfirmed", countryCode: "fr" },
          { id: "invalid", name: "invalid", countryCode: "de", present: "true" },
        ],
      };
      const pastUp = "Ранее Mihomo был запущен (кэш)";
      const pastDown = "Ранее: ошибка Mihomo (кэш)";
      const unknown = "Неизвестно";
      for (const [mode, vpnState, stale, activeServerId, expected, shown] of [
        ["GLOBAL", "up", false, "a", pastUp, true],
        ["GLOBAL", "up", true, "a", unknown, false],
        ["VPN", "up", false, "a", pastUp, true],
        ["VPN", "up", false, "removed", pastUp, false],
        ["VPN", "up", false, "unconfirmed", pastUp, false],
        ["VPN", "up", false, "invalid", pastUp, false],
        ["DIRECT", "up", false, "a", unknown, false],
        ["SELECTIVE", "down", false, "a", pastDown, false],
        ["VPN", undefined, false, "a", unknown, false],
        ["VPN", "up", false, undefined, pastUp, false],
        ["VPN", "up", false, "unmatched", pastUp, false],
        ["unknown", "up", false, "a", unknown, false],
      ]) {
        renderServerObservation({ ...snapshot, activeServerId, routing: { mode, vpnState } }, stale);
        assert.equal(heading.textContent, "Сервер по прошлому наблюдению Mihomo");
        assert.equal(badge.textContent, expected);
        assert.equal(badge.className, "badge neutral");
        assert.equal(name.textContent, shown ? "cached" : "—");
        assert.equal(flag.hidden, !shown);
        assert.equal(flag.className.trim(), shown ? "flag de" : "flag");
      }
    });

    await t.test("cached Mihomo and Xray details do not imply fresh component health", async (t) => {
      const { loadHealth, loadInitialHealth, renderHealth, setupHealth } = await import("../static/js/settings/health.js");
      const { setupRecovery } = await import("../static/js/core/interaction.js");
      // Keep this synthetic table and selected tab local to the health fixture.
      const { setupJournal, loadVisibleJournal } = await import("../static/js/settings/journal.js?health-expiry");
      const openDetail = { dataset: { block: "database" }, open: true };
      const elements = {
        healthTitle: {}, healthSummary: {}, healthProgress: {}, healthTechnical: {},
        runDiagnostics: {},
        healthComponents: { querySelectorAll: () => [openDetail] },
        settingsSourceTabs: { querySelector: () => null }, settingsSectionTitle: {},
        settingsDiagnosticsPane: { hidden: true }, settingsRulesPane: {}, settingsControlsPane: {},
        adminEventsSearch: { value: "" }, adminEventsLevel: { value: "" },
        journalReset: {}, journalFilters: {}, journalTableStatus: {}, contextBody: {},
        adminLogsRefresh: { classList: { toggle() {} }, toggleAttribute() {}, setAttribute() {}, removeAttribute() {} },
        adminEventsList: { after() {}, addEventListener() {}, contains: () => false, setAttribute() {} },
      };
      const checkedAt = "2026-04-02T10:00:00Z";
      const deadline = "2026-04-02T10:01:00Z";
      const nextDeadline = "2026-04-02T10:02:00Z";
      let now = Date.parse(checkedAt);
      t.mock.method(Date, "now", () => now);
      let online, retry;
      const timers = new Set();
      const fixtureDocument = document;
      const createElement = Object.getOwnPropertyDescriptor(fixtureDocument, "createElement");
      const nav = Object.getOwnPropertyDescriptor(globalThis, "navigator");
      t.after(() => {
        if (nav) Object.defineProperty(globalThis, "navigator", nav);
        else delete globalThis.navigator;
        delete window.addEventListener;
        delete document.getElementById;
        if (createElement) Object.defineProperty(fixtureDocument, "createElement", createElement);
        else delete fixtureDocument.createElement;
        delete document.visibilityState;
        state.locale = "ru";
      });
      Object.defineProperty(globalThis, "navigator", { configurable: true, value: { onLine: true } });
      window.addEventListener = (name, fn) => { if (name === "online") online = fn; };
      document.visibilityState = "visible";
      document.getElementById = (id) => elements[id] ?? null;
      document.createElement = () => ({ remove() {}, addEventListener() {}, contains: () => false });
      t.mock.method(globalThis, "setInterval", (fn) => { retry = fn; });
      // The VM adapter captured its own request timers. Track only expiry redraws.
      t.mock.method(globalThis, "setTimeout", (fn) => { timers.add(fn); return fn; });
      t.mock.method(globalThis, "clearTimeout", (fn) => timers.delete(fn));
      setupRecovery();
      setupHealth(() => true);
      setupJournal();
      assert.equal(elements.runDiagnostics.hidden, true);
      assert.equal(elements.runDiagnostics.onclick, undefined);
      const denied = async () => {
        const readsBefore = reads.length;
        assert.equal(timers.size, 0);
        renderHealth();
        assert.equal(elements.runDiagnostics.disabled, true);
        assert.match(elements.healthSummary.textContent, /0 \/ 6/);
        assert.doesNotMatch(elements.healthSummary.textContent, /Показан снимок|Snapshot shown/);
        assert.match(elements.healthProgress.textContent, /^(Сведения о состоянии недоступны|Health data unavailable)\.$/);
        assert.doesNotMatch(elements.healthComponents.innerHTML, /retained|В кэше|Cached|badge (green|error)/);
        assert.doesNotMatch(elements.healthTechnical.textContent, /retained/);
        loadInitialHealth();
        await retry();
        online();
        await new Promise(setImmediate);
        assert.equal(reads.length, readsBefore);
      };
      replies.push(json(null, 403));
      const firstHealth = loadHealth();
      assert.match(elements.healthProgress.textContent, /Чтение снимка/);
      assert.equal(await firstHealth, false);
      await denied();
      replies.push(json({ ok: true, data: { components: {
        vpn: { state: "ok" }, clients: { state: "failed", checkedAt: "2026-04-02T10:00:00Z" },
      } } }));
      const afterDenial = loadHealth();
      assert.match(elements.healthProgress.textContent, /Сведения о состоянии недоступны/);
      assert.equal(await afterDenial, true);
      assert.equal(elements.healthTitle.textContent, "Неизвестно");
      assert.match(elements.healthSummary.textContent, /0 \/ 6/);
      assert.match(elements.healthSummary.textContent, /Показан снимок.*без запуска диагностики/);
      const html = elements.healthComponents.innerHTML;
      assert.match(html, /В кэше Mihomo: Работает/);
      assert.match(html, /В кэше Xray: Не работает/);
      assert.match(html, /Состояние Mihomo/);
      assert.doesNotMatch(html, />VPN<\/strong>/);
      assert.match(html, /Служба Xray/);
      assert.doesNotMatch(html, /Клиенты и источники/);
      assert.doesNotMatch(html, /badge (green|error)/);

      const snapshot = (checkedAt, freshUntil) => json({ ok: true, data: {
        components: { database: {
          state: "ok", checkedAt, freshUntil,
          summary: "retained-summary", issues: [{ name: "retained-issue", reason: "retained-reason" }],
        } },
        technical: "retained-technical",
      } });
      const reopenAtExpiry = (at, reopen) => {
        assert.match(elements.healthSummary.textContent, /1 \/ 6/);
        assert.match(elements.healthComponents.innerHTML, /badge green/);
        const readsBefore = reads.length;
        const expiry = [...timers][0];
        now = Date.parse(at);
        assert.ok(timers.has(expiry), "The deadline passed before the scheduled redraw ran");
        reopen();
        assert.match(elements.healthSummary.textContent, /0 \/ 6/);
        assert.doesNotMatch(elements.healthComponents.innerHTML, /badge green/);
        assert.match(elements.healthComponents.innerHTML, /Устаревшие данные|Stale data/);
        assert.equal(reads.length, readsBefore);
      };
      replies.push(snapshot(checkedAt, deadline), json(null, 401), json(null, 503));
      assert.equal(await loadHealth(), true);
      assert.equal(timers.size, 1);
      assert.match(elements.healthComponents.innerHTML, /retained-issue/);
      assert.equal(elements.healthTechnical.textContent, "retained-technical");
      reopenAtExpiry(deadline, () => {
        elements.settingsSourceTabs.onclick({ target: {
          closest: () => ({ dataset: { eventTab: "diagnostics" } }),
        } });
        assert.equal(elements.settingsDiagnosticsPane.hidden, false);
      });
      assert.equal(await loadHealth(), false);
      await denied();
      // A manual failure after denial cannot opt the view back into retries.
      state.locale = "en";
      assert.equal(await loadHealth(), false);
      await denied();

      replies.push(snapshot(deadline, nextDeadline), json(null, 503), json(null, 403));
      assert.equal(await loadHealth(), true);
      assert.equal(elements.healthProgress.textContent, "");
      assert.match(elements.healthSummary.textContent, /Snapshot shown.*without running diagnostics/);
      assert.match(elements.healthComponents.innerHTML, /Mihomo runtime/);
      assert.match(elements.healthComponents.innerHTML, /Xray runtime/);
      // The settings route calls this same hook with Diagnostics retained.
      reopenAtExpiry(nextDeadline, loadVisibleJournal);
      assert.equal(await loadHealth(), false);
      assert.match(elements.healthProgress.textContent, /stale data/);
      assert.match(elements.healthComponents.innerHTML, /retained-issue/);
      const retrying = retry(); // Ordinary transient failures still register recovery.
      await Promise.resolve();
      assert.match(elements.healthProgress.textContent, /stale data/);
      await retrying;
      await denied();
      replies.push(json({ ok: true, data: { components: {} } }));
      assert.equal(await loadHealth(), true);
      assert.equal(elements.healthProgress.textContent, "");
      assert.doesNotMatch(elements.healthComponents.innerHTML, /retained/);
    });

    await t.test("the journal window and its time column order real instants, unknowns last", async () => {
      const { eventWindow, eventTimeColumn, eventTimeLabel, filterEvents } =
        await import("../static/js/settings/journal.js");
      const { orderRows } = await import("../static/js/core/table.js");
      const rows = eventWindow([
        { id: "no-zone", category: "diagnostic", time: "2026-04-02 16:00:00" },
        { id: "offset", category: "diagnostic", time: "2026-04-02T13:00:00+03:00" },
        { id: "audit", category: "audit", time: "2026-04-02 11:00:00" },
        { id: "ops", category: "operational", time: "2026-04-02 09:00:00" },
        { id: "bad-day", category: "audit", time: "2026-02-30 10:00:00" },
        { id: "bad-iso", category: "diagnostic", time: "2026-02-30T10:00:00Z" },
      ]);
      assert.deepEqual(rows.map((e) => [e.id, e.time]), [
        ["audit", "2026-04-02T11:00:00.000Z"], ["offset", "2026-04-02T10:00:00.000Z"],
        ["ops", "2026-04-02T09:00:00.000Z"], ["no-zone", null],
        ["bad-day", null], ["bad-iso", null],
      ]);
      assert.deepEqual(orderRows(rows, eventTimeColumn, "asc").map((e) => e.id),
        ["ops", "offset", "audit", "no-zone", "bad-day", "bad-iso"]);
      assert.deepEqual(rows.map(eventTimeLabel), [
        "02.04.26 11:00:00 UTC", "02.04.26 10:00:00 UTC", "02.04.26 09:00:00 UTC",
        "Неизвестно", "Неизвестно", "Неизвестно",
      ]);
      const shifted = eventWindow([
        { id: "offset", category: "diagnostic", time: "2026-04-03T01:15:05+03:00" },
        { id: "utc", category: "diagnostic", time: "2026-04-02T21:15:05Z" },
      ]);
      assert.deepEqual(shifted.map(eventTimeLabel), ["02.04.26 22:15:05 UTC", "02.04.26 21:15:05 UTC"]);
      for (const q of ["02.04.26 22:15:05 UTC", "2026-04-02T22:15:05.000Z"])
        assert.deepEqual(filterEvents(shifted, "diagnostic", "", q), [shifted[0]]);
      assert.deepEqual(filterEvents(rows, "diagnostic", "", "Неизвестно"), [rows[3], rows[5]]);
      assert.deepEqual(filterEvents(rows, "all", "", "Неизвестно"), [rows[4]]);
      state.locale = "en";
      assert.equal(eventTimeLabel(rows[3]), "Unknown");
      assert.equal(eventTimeLabel(shifted[0]), "02.04.26 22:15:05 UTC");
      assert.deepEqual(filterEvents(rows, "diagnostic", "", "Unknown"), [rows[3], rows[5]]);
      assert.deepEqual(filterEvents(rows, "all", "", "Unknown"), [rows[4]]);
      state.locale = "ru";
    });

    await t.test("journal filters combine class, severity and localized search", async () => {
      const { filterEvents } = await import("../static/js/settings/journal.js");
      const events = ["audit", "operational", "diagnostic"].map((category, i) => ({
        category, message: "FWRouter", level: i === 1 ? "error" : "info",
      }));
      for (const e of events) {
        assert.deepEqual(filterEvents(events, e.category, e.level, "fwrouter"), [e]);
        assert.deepEqual(filterEvents(events, e.category, "warning", ""), []);
      }
      const technicalError = { ...events[2], level: "error" };
      const combined = [...events, technicalError];
      assert.deepEqual(filterEvents(combined, "all", "", ""), events.slice(0, 2));
      assert.deepEqual(filterEvents(combined, "error", "", ""), [events[1]]);
      assert.deepEqual(filterEvents(combined, "error", "", "рабочие"), [events[1]]);
      assert.deepEqual(filterEvents(combined, "diagnostic", "error", ""), [technicalError]);
      assert.deepEqual(filterEvents(events, "diagnostics", "", ""), []);
      state.locale = "en";
      assert.deepEqual(filterEvents(events, "all", "info", "diagnostic events"), []);
      assert.deepEqual(filterEvents(events, "diagnostic", "info", "diagnostic events"), [events[2]]);
      state.locale = "ru";
    });

    await t.test("journal retries are explicit and revoked windows cannot reappear", async (t) => {
      const { setupJournal, loadVisibleJournal } = await import("../static/js/settings/journal.js");
      const { setupRecovery } = await import("../static/js/core/interaction.js");
      let pager;
      const table = {
        after(el) { pager = el; }, addEventListener() {}, contains: () => false, setAttribute() {},
      };
      const status = {}, search = { value: "", focus() {} };
      const refresh = {
        classList: { toggle() {} }, toggleAttribute() {}, setAttribute() {}, removeAttribute() {},
      };
      const elements = {
        adminEventsList: table, journalTableStatus: status, adminLogsRefresh: refresh,
        adminEventsSearch: search, adminEventsLevel: { value: "" }, journalReset: {},
        settingsSourceTabs: { querySelector: () => null }, settingsSectionTitle: {},
        journalFilters: {}, settingsRulesPane: {}, settingsDiagnosticsPane: {},
        settingsControlsPane: {}, contextBody: {}, connectionWarning: {},
        toast: { classList: { add() {}, remove() {} }, append() {} },
      };
      let online, retry;
      const nav = Object.getOwnPropertyDescriptor(globalThis, "navigator");
      t.after(() => {
        if (nav) Object.defineProperty(globalThis, "navigator", nav);
        else delete globalThis.navigator;
        delete window.addEventListener;
        delete document.getElementById;
        delete document.createElement;
        delete document.visibilityState;
        state.locale = "ru";
      });
      Object.defineProperty(globalThis, "navigator", { configurable: true, value: { onLine: true } });
      window.addEventListener = (name, fn) => { if (name === "online") online = fn; };
      document.visibilityState = "visible";
      document.getElementById = (id) => elements[id] ?? null;
      document.createElement = () => ({
        contains: () => false, remove() {},
        addEventListener(name, fn) { this[name] = fn; },
      });
      t.mock.method(globalThis, "setInterval", (fn) => { retry = fn; });
      t.mock.method(globalThis, "setTimeout", (close) => { close(); });
      setupRecovery();
      setupJournal();

      let now = Date.parse("2026-04-02T11:35:10Z");
      t.mock.method(Date, "now", () => now);
      const row = (id) => ({ id, message: id, level: "info", category: "audit" });
      const windowOf = (revision, ...ids) =>
        json({ ok: true, data: { revision, complete: true, items: ids.map(row) } });
      const manual = async (reply) => {
        assert.equal(refresh.disabled, false);
        replies.push(reply);
        await refresh.onclick();
      };
      const noRetry = async () => {
        const count = reads.length;
        assert.equal(loadVisibleJournal(), undefined);
        await retry();
        online();
        await new Promise(setImmediate);
        assert.equal(reads.length, count);
      };
      const revoked = async () => {
        assert.match(status.textContent, /^(Журнал недоступен|Journal unavailable)\.$/);
        assert.doesNotMatch(table.innerHTML, /data-row-id|Нет записей|No records/);
        assert.equal(search.value, "");
        assert.equal(search.defaultValue, "");
        search.value = "entry";
        search.oninput();
        elements.settingsSourceTabs.onclick({ target: {
          closest: () => ({ dataset: { eventTab: "audit" } }),
        } });
        elements.journalReset.onclick();
        assert.doesNotMatch(table.innerHTML, /data-row-id|entry/);
        await noRetry();
      };

      replies.push(json(null, 403));
      assert.equal(await loadVisibleJournal(), false);
      await revoked();
      assert.match(elements.settingsSourceTabs.innerHTML, /Основные события/);
      await manual(windowOf(8, "entry-old", ...Array.from({ length: 30 }, (_, i) => "other-" + i)));
      assert.match(status.textContent, /В выборке: 31\. По фильтрам: 31/);
      const firstReceipt = /Выборка получена: 02\.04\.26 11:35:10 UTC/;
      assert.match(status.textContent, firstReceipt);
      now += 60_000;
      const pageTwo = { closest: () => ({ dataset: { tablePage: "1" } }) };
      pager.click({ target: pageTwo });
      assert.match(pager.innerHTML, /21–31 \/ 31/);
      assert.doesNotMatch(table.innerHTML, /entry-old/);
      search.value = "other-";
      search.oninput();
      assert.match(pager.innerHTML, /1–20 \/ 30/);
      assert.match(table.innerHTML, /data-row-id="other-0"/);
      search.value = "not-in-window";
      search.oninput();
      assert.match(status.textContent, /В выборке: 31\. По фильтрам: 0/);
      assert.match(status.textContent, firstReceipt);
      assert.match(table.innerHTML, /Ничего не найдено/);
      search.value = search.defaultValue = "entry-";
      search.oninput();
      assert.match(table.innerHTML, /entry-old/);
      for (const failure of [
        json(null, 503),
        json({ ok: true, data: { items: [] } }),
        json({ ok: true, data: { complete: false, items: [] } }),
        windowOf(10, "duplicate", "duplicate"),
      ]) {
        await manual(failure);
        assert.match(status.textContent, /устаревшие/);
        assert.match(status.textContent, firstReceipt);
        assert.equal(search.value, "entry-");
        assert.match(status.textContent, /В выборке: 31\. По фильтрам: 1/);
        assert.match(table.innerHTML, /entry-old/);
        assert.doesNotMatch(table.innerHTML, /duplicate/);
        await noRetry();
      }
      let release;
      const pending = manual(new Promise((resolve) => { release = resolve; }));
      assert.equal(refresh.disabled, true);
      assert.match(status.textContent, /Чтение журнала.*устаревшие/);
      assert.match(status.textContent, /В выборке: 31\. По фильтрам: 1/);
      assert.match(table.innerHTML, /entry-old/);
      assert.match(status.textContent, firstReceipt);
      now += 60_000;
      release(windowOf(9, "entry-new"));
      await pending;
      assert.match(table.innerHTML, /entry-new/);
      assert.doesNotMatch(table.innerHTML, /entry-old/);
      assert.match(status.textContent, /Выборка получена: 02\.04\.26 11:37:10 UTC/);
      assert.doesNotMatch(status.textContent, /устаревшие/);

      state.locale = "en";
      await manual(json(null, 401));
      await revoked();
      await manual(windowOf(1, "entry-restored"));
      assert.match(table.innerHTML, /entry-restored/);
      assert.doesNotMatch(table.innerHTML, /entry-new/);
      await manual(json(null, 403));
      await revoked();
      await manual(windowOf(1));
      search.value = "not-in-window";
      search.oninput();
      assert.match(table.innerHTML, /No records/);
      assert.doesNotMatch(table.innerHTML, /No matches found/);
      assert.match(status.textContent, /Bounded snapshot: 0\. Matching entries: 0/);
      assert.match(status.textContent, /Snapshot received: 02\.04\.26 11:37:10 UTC/);
      assert.equal(elements.connectionWarning.hidden, true);

      const select = (eventTab) => elements.settingsSourceTabs.onclick({ target: {
        closest: () => ({ dataset: { eventTab } }),
      } });
      const auditOf = (...ids) =>
        json({ ok: true, data: { window: "audit", complete: true, items: ids.map(row) } });
      search.value = "";
      search.oninput();
      // Restoring the general window does not grant access to the revoked audit window.
      const beforeAudit = reads.length;
      select("audit");
      await new Promise(setImmediate);
      assert.equal(reads.length, beforeAudit);
      assert.match(status.textContent, /^Journal unavailable\.$/);
      await manual(windowOf(1, "wrong-general-window"));
      assert.match(status.textContent, /does not support a separate audit window/);
      assert.doesNotMatch(table.innerHTML, /wrong-general-window/);
      await manual(auditOf());
      assert.match(table.innerHTML, /No records/);
      await manual(auditOf("audit-only"));
      assert.match(table.innerHTML, /data-row-id="audit-only"/);
      select("all");
      assert.doesNotMatch(table.innerHTML, /audit-only/);

      // A late successful general response cannot repopulate either cache after audit denial.
      const lateGeneral = manual(new Promise((resolve) => { release = resolve; }));
      select("audit");
      assert.match(table.innerHTML, /data-row-id="audit-only"/);
      await manual(json(null, 403));
      await revoked();
      release(windowOf(2, "late-general"));
      await lateGeneral;
      assert.match(status.textContent, /^Journal unavailable\.$/);
      assert.doesNotMatch(table.innerHTML, /data-row-id|late-general|audit-only/);
      await noRetry();
    });
    assert.deepEqual(reads, [
      ...Array(6).fill("/api/v2/ui-next/api/traffic-monthly"),
      ...Array(4).fill("/api/v2/ui-next/api/inventory?includeInactive=true"),
      ...Array(3).fill("/api/v2/ui-next/api/modules"),
      ...Array(6).fill("/api/v2/ui-next/api/inventory?includeInactive=true"),
      // Access lifecycle, selection states, then three latency-window reads.
      ...Array(6 + 9 + 3).fill("/api/v2/ui-next/api/servers"),
      // Access lifecycle, restricted sources, counted sources and empty sources.
      ...Array(6 + 5 + 3 + 3).fill("/api/v2/ui-next/api/subscriptions"),
      ...Array(16).fill("/api/v2/ui-next/api/rules"),
      ...Array(6).fill("/api/v2/ui-next/api/modules"),
      "/api/v2/ui-next/api/traffic/period?weeks=1",
      "/api/v2/ui-next/api/traffic-monthly",
      "/api/v2/ui-next/api/inventory?includeInactive=true",
      ...Array(4).fill("/api/v2/ui-next/api/client/e"),
      ...Array(6).fill("/api/v2/ui-next/api/inventory?includeInactive=true"),
      ...["c", "c", "b", "c", "c", "c", "c"].map((id) => "/api/v2/ui-next/api/client/" + id),
      ...Array(6).fill("/api/v2/ui-next/api/inventory?includeInactive=true"),
      "/api/v2/ui-next/api/client/b",
      ...Array(4).fill("/api/v2/ui-next/api/client/b/traffic?weeks=1&limit=500&sort=queries&direction=desc"),
      ...Array(2).fill("/api/v2/ui-next/api/client/b/traffic?weeks=1&limit=500&sort=domain&direction=asc"),
      "/api/v2/ui-next/api/client/b",
      "/api/v2/ui-next/api/traffic/period?weeks=1&subject_id=b",
      ...Array(2).fill("/api/v2/ui-next/api/inventory?includeInactive=true"),
      ...Array(9).fill("/api/v2/ui-next/api/health"),
      ...Array(11).fill("/api/v2/ui-next/api/events"),
      ...Array(3).fill("/api/v2/ui-next/api/events?window=audit"),
      "/api/v2/ui-next/api/events",
      "/api/v2/ui-next/api/events?window=audit",
    ]);
    await t.test("domain history is opt-in, sorted at source and cleared on close or denial", async () => {
      const { setupTraffic, closeDomains } = await import("../static/js/core/traffic.js");
      const elements = {};
      const el = (id) => elements[id] ??= { setAttribute() {}, querySelector() { return null; } };
      document.getElementById = el;
      const before = reads.length;
      setupTraffic();
      assert.equal(reads.length, before);
      const period = { weeks: 1, startAt: "2026-04-01T00:00:00Z", endAt: "2026-04-08T00:00:00Z" };
      const row = { clientId: "client:" + "a".repeat(24), clientName: "<device>", domain: "a.test",
        queries: 0, lastSeenAt: period.startAt, trafficAttribution: "measured",
        trafficScope: "observed_flows", trafficBytes: 0 };
      const page = (item) => json({ ok: true, data: { period, complete: true, dns: { items: [item] } } });
      const table = el("domainsTable");
      const unknown = { ...row, domain: null, trafficScope: "unattributed_flows", trafficBytes: 15 };
      replies.push(page(row), page(unknown), page({ ...unknown, domain: "cover.test" }),
        page({ ...row, clientId: "raw" }), json(null, 403));
      await el("domainsToggle").onclick();
      assert.match(table.innerHTML, /&lt;device&gt;.*a\.test.*>0 B</);
      await table.onclick({ target: { closest: () => ({ dataset: { domainSort: "client" } }) } });
      assert.match(reads.at(-1), /traffic\/domains\?weeks=1&limit=500&sort=client&direction=asc$/);
      assert.match(table.innerHTML, /Домен не установлен|Domain unknown/);
      assert.match(table.innerHTML, />15 B</);
      await el("domainsRefresh").onclick();
      assert.equal(table.innerHTML, "");
      await el("domainsRefresh").onclick();
      assert.equal(table.innerHTML, "");
      await el("domainsRefresh").onclick();
      assert.equal(table.innerHTML, "");
      let resolve;
      replies.push(new Promise((done) => { resolve = done; }));
      const pending = el("domainsRefresh").onclick();
      closeDomains();
      resolve(page(row));
      await pending;
      assert.equal(table.innerHTML, "");
      assert.equal(el("domainsContent").hidden, true);
    });
  } finally {
    delete globalThis.document;
    delete globalThis.window;
  }
});
