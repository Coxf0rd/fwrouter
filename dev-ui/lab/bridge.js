/* Fixture adapter, injected only by lab/serve.py. No outbound requests. */
(() => {
  const methods =
    "getServerInventory setServerSelection setRoutingSettings setServerAuto checkServers getServerOperation getEgressIps getInventory updateInventoryDevice getClientDetails getClientTraffic getTrafficReport getSubscriptions addSubscription removeSubscription refreshSubscriptions applySubscriptionChanges setVpnAutoSubscription setSubscriptionSchedule setSubscriptionProvider getRules saveRawRules applyRawRules startRefilterUpdate getRefilterOperation getEvents getHealth runHealthCheck getModules runModuleAction getModuleOperation getExternalConnectionTypes createExternalConnection getExternalConnectionOperation setDemoFailure getDemoState".split(
      " ",
    );
  const call = async (method, args) => {
    const response = await fetch("./lab/rpc", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-FWRouter-Lab": "1" },
      body: JSON.stringify({ method, args }),
      signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) throw new Error("Тестовый сервер недоступен");
    return response.json();
  };
  window.FWRouterBackend = Object.fromEntries(
    methods.map((method) => [method, (...args) => call(method, args)]),
  );
  const panel = document.createElement("section");
  panel.className = "fixture-banner";
  panel.ariaLabel = "Тестовое окружение";
  panel.innerHTML = `<div><strong>ТЕСТОВЫЙ СТЕНД · SQLite</strong><p>Все данные, Ping, DNS и операции синтетические. Реальная сеть не затрагивается.</p></div><label><span>Следующий тестовый отказ</span><select id="fixtureFailure" class="input"><option value="none">Не имитировать</option><option value="routing">Маршрут или выбор сервера</option><option value="priority">Участие или приоритет VPN-auto</option><option value="ping">Команда Ping</option><option value="rules">Источники правил</option><option value="module">Операция модуля</option><option value="report">Отчёт трафика</option></select></label><p class="fixture-note" role="status"></p>`;
  document.querySelector("main").prepend(panel);
  const select = panel.querySelector("select"),
    note = panel.querySelector(".fixture-note");
  let working = false;
  const refresh = async () => {
    if (working || document.hidden) return;
    try {
      const data = await call("getDemoState", []);
      if (working) return;
      select.value = data.nextFailure;
      note.textContent =
        data.applyState === "running"
          ? `Маршрутизация: запрошен ${data.desired}, применён ${data.mode}`
          : data.applyState === "failed"
            ? `Тестовый отказ · применяется ${data.mode}`
            : "";
    } catch {
      note.textContent = "Тестовый сервер недоступен";
    }
  };
  select.addEventListener("change", async () => {
    working = true;
    select.disabled = true;
    try {
      const answer = await call("setDemoFailure", [select.value]);
      if (answer.state !== "succeeded") throw Error();
    } catch {
      note.textContent = "Не удалось переключить тестовый сценарий";
    } finally {
      working = false;
      select.disabled = false;
      refresh();
    }
  });
  refresh();
  setInterval(refresh, 1400);
})();
