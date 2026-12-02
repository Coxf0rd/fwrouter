// Read-only same-origin facade for the secondary FWRouter UI.
// Deliberately exposes no method that can change router state.
(() => {
  const timeoutMs = 8000;
  const base = "/api/v2/ui-next/api/";

  async function read(resource, query = "") {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(`${base}${resource}${query}`, {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
        headers: { Accept: "application/json" },
        signal: controller.signal,
      });
      let body;
      try {
        body = await response.json();
      } catch {
        throw new Error("FWRouter data response was not valid JSON.");
      }
      if (!response.ok || body?.ok === false) {
        // Do not echo backend exception text: it may contain source URLs,
        // credentials, tokens, or other private configuration.
        throw new Error(`FWRouter data request failed (${response.status}).`);
      }
      return body?.ok === true && body.data && typeof body.data === "object"
        ? body.data
        : body;
    } catch (error) {
      if (error?.name === "AbortError")
        throw new Error("FWRouter data request timed out.");
      throw error instanceof Error
        ? error
        : new Error("FWRouter data could not be loaded.");
    } finally {
      clearTimeout(timeout);
    }
  }

  window.FWRouterBackend = Object.freeze({
    readOnly: true,
    getServerInventory: () => read("servers"),
    getInventory: ({ includeInactive = true } = {}) =>
      read("inventory", `?includeInactive=${encodeURIComponent(String(includeInactive))}`),
    getSubscriptions: () => read("subscriptions"),
    getModules: () => read("modules"),
    getEvents: () => read("events"),
    getHealth: () => read("health"),
    getRules: () => read("rules"),
    getClientDetails: (id) =>
      read(`client/${encodeURIComponent(String(id ?? ""))}`),
    getMonthlyTraffic: () => read("traffic-monthly"),
  });
})();
