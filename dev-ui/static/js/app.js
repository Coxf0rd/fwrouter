import {
  setupConfirmation,
  setupRecovery,
  showPending,
  renderConnection,
} from "./core/interaction.js";
import { notify } from "./core/activity.js";
import {
  setupExternalConnections,
  renderExternalConnectionButton,
} from "./settings/external-connections.js";
import {
  renderModules,
  setupModules,
  loadModules,
} from "./settings/modules.js";
import { renderLanguage, setupLanguage } from "./core/language.js";
import { closeDomains, renderTraffic, setupTraffic, enterTraffic } from "./core/traffic.js";
import {
  renderSubscriptions,
  loadSubscriptions,
  setupSubscriptions,
} from "./settings/subscriptions.js";
import {
  loadServerInventory,
  loadInitialServers,
} from "./admin/server-inventory.js";
import { $ } from "./core/dom.js";
import { t, tr as l } from "./core/i18n.js";
import { state } from "./core/state.js";
import { api, readOnly, readDenied } from "./core/backend.js";
import { touch, announce, renderUpdated } from "./core/activity.js";
import { setupRouting, renderRouting } from "./admin/routing.js";
import {
  setupEgress,
  renderEgress,
  loadInitialEgress,
  loadEgress,
} from "./admin/egress.js";
import { renderClientDetails } from "./settings/client-details.js";
import { setupInventory, renderDevices, loadInventory, loadInitialInventory } from "./inventory.js";
import {
  setupJournal,
  renderEvents,
  isHealthTab,
  loadVisibleJournal,
  loadJournal,
} from "./settings/journal.js";
import { setupHealth, renderHealth, loadHealth } from "./settings/health.js";
import { setupRules, renderPolicy, loadPolicy } from "./settings/rules.js";
import { setupControls, renderProxies } from "./settings/controls.js";
let section = "admin";
const viewScroll = { admin: 0, settings: 0, statistics: 0 };
const route = () =>
  location.hash === "#settings"
    ? "settings"
    : location.hash === "#statistics"
      ? "statistics"
      : "admin";
const viewName = {
  admin: "overview",
  settings: "settings",
  statistics: "trafficNav",
};
function switchView() {
  section = route();
  document.documentElement.dataset.view = section;
  Object.keys(viewName).forEach((k) => ($(k + "-top").hidden = k !== section));
  document.querySelectorAll(".nav-btn[data-view]").forEach((b) => {
    const active = b.dataset.view === section;
    b.classList.toggle("is-active", active);
    b.setAttribute("aria-label", t(viewName[b.dataset.view]));
    if (active) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  });
  $("breadcrumb").textContent = t(viewName[section]);
}
function render() {
  document.documentElement.lang = state.locale;
  document.title = "FWRouter — " + t("dashboard");
  document
    .querySelectorAll("[data-t]")
    .forEach((e) => (e.textContent = t(e.dataset.t)));
  document
    .querySelectorAll("[data-title]")
    .forEach((e) => (e.title = t(e.dataset.title)));
  document.querySelectorAll("[data-aria]").forEach((el) =>
    el.setAttribute("aria-label", t(el.dataset.aria)));
  renderLanguage();
  $("trafficToggle").setAttribute("aria-label", t("trafficTitle"));
  switchView();
  renderRouting();
  renderDevices();
  renderDevices(true);
  renderClientDetails();
  renderEvents();
  renderTools();
  renderProxies();
  renderSubscriptions();
  renderModules();
  renderExternalConnectionButton();
  renderTraffic();
  renderUpdated();
  renderConnection();
}
function renderTools() {
  renderEgress();
  $("proxyForm").closest("details").hidden = readOnly;
  $("subscriptionForm").hidden = $("subscriptionsRefreshAll").hidden = readOnly;
  if (readOnly) {
    document.documentElement.classList.add("read-only-mode");
    const badge = $("readOnlyBadge");
    badge.hidden = false;
    badge.textContent = l("Только чтение", "Read-only");
    $("settingsProxyList").replaceChildren();
    document.querySelector("[data-t=footerDemo]").textContent = l(
      "Показаны только доступные данные FWRouter",
      "Only available FWRouter data is shown",
    );
    document.querySelector("[data-t=systemOk]").textContent = "FWRouter";
    document.querySelector("[data-t=demoMode]").textContent = api?.unavailable
      ? l("Источник данных недоступен", "Data source unavailable")
      : l("Режим чтения", "Read-only mode");
    document.querySelector("[data-t=subtitle]").textContent = l(
      "Снимки данных FWRouter. Время проверки указано, когда оно известно.",
      "FWRouter snapshots. Check times are shown where available.",
    );
    document.querySelectorAll("[data-t=deviceSubtitle]").forEach((el) => {
      el.textContent = l(
        "Группы указаны по данным API. Трафик за неделю недоступен.",
        "Groups are reported by the API. Weekly traffic is unavailable.",
      );
    });
    document.querySelector("[data-t=trafficIntro]").textContent = l(
      "Итоги трафика доступны по календарным месяцам. Для произвольного периода итогов нет.",
      "Traffic totals are available by calendar month only.",
    );
  }
  if (api) {
    if (!readOnly) {
      document.querySelector("[data-t=footerDemo]").textContent = l(
        "Форма прокси использует демо-данные",
        "The proxy form uses demo data",
      );
      document.querySelector("[data-t=systemOk]").textContent = "FWRouter UI";
      document.querySelector("[data-t=demoMode]").textContent = l(
        "Адаптер API настроен",
        "API adapter configured",
      );
    }
  }
  renderHealth();
  renderPolicy();
}
function enterView() {
  const previous = section,
    next = route();
  if (previous !== next) viewScroll[previous] = window.scrollY;
  if (previous === "statistics" && next !== previous) closeDomains();
  switchView();
  if (previous !== next)
    window.scrollTo({ top: viewScroll[next], behavior: "instant" });
  if (section === "settings") {
    if (!readDenied("inventory")) loadInventory();
    if (!readDenied("modules")) loadModules();
    loadVisibleJournal();
  } else if (section === "statistics") enterTraffic();
  else {
    loadInitialEgress();
    loadInitialServers();
    if (readOnly) loadInitialInventory();
  }
}
document.querySelectorAll(".nav-btn[data-view]").forEach((b) => {
  b.onclick = () => {
    location.hash = b.dataset.view;
  };
});
window.addEventListener("hashchange", enterView);
$("refreshAll").onclick = $("refreshSettings").onclick = async (e) => {
  const button = e.currentTarget;
  const settings = button.id === "refreshSettings";
  if (button.disabled) return;
  if (!api) {
    touch("refreshed");
    render();
    announce("refreshed");
    return;
  }
  button.disabled = true;
  showPending(button, true);
  try {
    const reads = settings
      ? [
          loadInventory,
          loadModules,
          loadJournal,
          loadSubscriptions,
          loadPolicy,
          loadHealth,
        ]
      : readOnly
        ? [loadServerInventory, loadInventory]
        : [loadServerInventory, loadInventory, loadEgress];
    const states = await Promise.allSettled(
      reads.map((read) => Promise.resolve().then(() => read())),
    );
    if (
      states.some(
        (s) =>
          s.status === "rejected" ||
          s.value === false ||
          s.value?.status === "unknown" ||
          (readOnly && s.value !== true && s.value?.status !== "success"),
      )
    )
      notify(
        l("Часть данных не обновилась", "Some data could not be refreshed"),
        { kind: "error" },
      );
    else if (
      states.some((s) => s.value === true || s.value?.status === "success")
    ) {
      if (readOnly) notify(l("Данные раздела считаны", "Section data read"));
      else {
        touch("refreshed");
        notify(t("refreshed"));
      }
    } else
      notify(
        l("Не удалось запустить новое чтение", "No new read was started"),
        {
          kind: "notice",
        },
      );
  } finally {
    button.disabled = false;
    showPending(button, false);
  }
};
setupConfirmation();
setupRecovery();
setupRouting();
setupEgress();
setupInventory();
setupExternalConnections(loadInventory);
setupJournal();
setupHealth(() => section === "settings" && isHealthTab());
setupRules();
setupControls();
setupTraffic();
setupLanguage(render);
setupSubscriptions(loadServerInventory);
setupModules(() => renderDevices(true));
render();
enterView();
if (!readOnly && section === "admin") loadInventory();
