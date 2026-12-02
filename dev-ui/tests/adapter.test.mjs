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

test("adapter exposes only same-origin GET projections", async () => {
  const calls = [];
  const api = loadAdapter(async (url, options) => {
    calls.push([String(url), options]);
    return json({ ok: true, data: { items: [] } });
  });

  assert.equal(api.readOnly, true);
  assert.deepEqual(Object.keys(api).sort(), [
    "getClientDetails",
    "getEvents",
    "getHealth",
    "getInventory",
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
  await api.getMonthlyTraffic();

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
      "/api/v2/ui-next/api/traffic-monthly",
    ],
  );
  for (const [, options] of calls) {
    assert.equal(options.method, "GET");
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
