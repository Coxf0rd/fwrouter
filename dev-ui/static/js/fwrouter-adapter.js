// Read-only same-origin facade for the secondary FWRouter UI.
// Deliberately exposes no method that can change router state.
(() => {
  const timeoutMs = 8000;
  const base = "/api/v2/ui-next/api/";

  async function read(resource, query = "") {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    try {
      let response, body;
      try {
        response = await fetch(`${base}${resource}${query}`, {
          method: "GET",
          mode: "same-origin",
          redirect: "error",
          credentials: "same-origin",
          cache: "no-store",
          headers: { Accept: "application/json" },
          signal: controller.signal,
        });
        if (response.ok) body = await response.json();
      } catch (error) {
        // A transport error can include the request URL or response text.
        if (controller.signal.aborted || error?.name === "AbortError")
          throw new Error("FWRouter data request timed out.");
        throw new Error("FWRouter data could not be loaded.");
      }
      if (!response.ok || body?.ok === false) {
        const error = new Error(`FWRouter data request failed (${response.status}).`);
        // These views discard snapshots on loss of access. Never retain the response.
        if (resource !== "traffic-monthly" &&
            !response.ok && Number.isInteger(response.status))
          error.status = response.status;
        throw error;
      }
      if (body?.ok !== true || !body.data ||
          typeof body.data !== "object" || Array.isArray(body.data))
        throw new Error("FWRouter data response was invalid.");
      return body.data;
    } finally {
      clearTimeout(timeout);
    }
  }

  function clientPath(id) {
    if (typeof id !== "string" || !id.trim() || id === "." || id === "..")
      throw new Error("FWRouter client ID was invalid.");
    return `client/${encodeURIComponent(id)}`;
  }

  function dnsQuery({ weeks = 1, sort = "queries", direction = "desc" } = {}, global = false) {
    const keys = ["queries", "domain", "traffic_bytes", "last_seen_at"];
    if (global) keys.push("client");
    if (!Number.isInteger(weeks) || weeks < 1 || weeks > 12 ||
        !keys.includes(sort) || !["asc", "desc"].includes(direction))
      throw new Error("FWRouter DNS options were invalid.");
    return "?" + new URLSearchParams({ weeks, limit: 500, sort, direction });
  }

  window.FWRouterBackend = Object.freeze({
    readOnly: true,
    getServerInventory: () => read("servers"),
    getInventory: ({ includeInactive = true } = {}) =>
      read("inventory", `?includeInactive=${encodeURIComponent(String(includeInactive))}`),
    getSubscriptions: () => read("subscriptions"),
    getModules: () => read("modules"),
    getEvents: (options) => read("events", options?.window === "audit" ? "?window=audit" : ""),
    getHealth: () => read("health"),
    getRules: () => read("rules"),
    getClientDetails: async (id) => read(clientPath(id)),
    getClientTraffic: async (id, options) => read(clientPath(id) + "/traffic", dnsQuery(options)),
    getDomainTraffic: async (options) => read("traffic/domains", dnsQuery(options, true)),
    getMonthlyTraffic: () => read("traffic-monthly"),
    getMeasuredTraffic: async (options = { weeks: 1 }) => {
      const params = new URLSearchParams();
      const weeks = options.weeks;
      const custom = Number.isSafeInteger(options.start) && Number.isSafeInteger(options.end) &&
        options.end > options.start && options.end - options.start <= 84 * 86400;
      if (Number.isInteger(weeks) && weeks >= 1 && weeks <= 12 && options.start === undefined && options.end === undefined) {
        params.set("weeks", String(weeks));
      } else if (weeks === undefined && custom && options.start >= 0 && options.end <= Date.now() / 1000) {
        params.set("start", String(options.start));
        params.set("end", String(options.end));
      } else throw new Error("FWRouter measured traffic range was invalid.");
      if (options.subjectId !== undefined) {
        if (typeof options.subjectId !== "string" || !options.subjectId.trim())
          throw new Error("FWRouter client ID was invalid.");
        params.set("subject_id", options.subjectId);
      }
      return read("traffic/period", "?" + params);
    },
  });
})();
