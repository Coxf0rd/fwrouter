import {
  watchForm,
  showFieldError,
  confirmAction,
} from "../core/interaction.js";
import { notify } from "../core/activity.js";
import { $, esc } from "../core/dom.js";
import { t, tr as l } from "../core/i18n.js";
import { state, save } from "../core/state.js";
import { announce } from "../core/activity.js";
import { readOnly } from "../core/backend.js";
export function renderProxies() {
  if (readOnly) {
    $("settingsProxyList").replaceChildren();
    return;
  }
  $("settingsProxyList").innerHTML = state.proxies
    .map(
      (p, i) =>
        `<div class="split my-small"><span>${esc(p.name)} · ${esc(p.type)} · ${esc(p.host)}:${esc(p.port)}</span><button type="button" class="btn" data-remove-proxy="${i}">${t("remove")}</button></div>`,
    )
    .join("");
}
export function setupControls() {
  if (readOnly) return;
  const form = $("proxyForm"),
    tracker = watchForm(form);
  tracker.update();
  form.onreset = () =>
    queueMicrotask(() => {
      for (const f of form.querySelectorAll("input,select"))
        showFieldError(f, "");
      tracker.update();
    });
  $("proxyForm").onsubmit = (e) => {
    e.preventDefault();
    for (const key of ["Name", "Host"]) {
      const field = $("settingsProxy" + key);
      if (!field.value.trim()) {
        showFieldError(field, l("Заполните поле", "Fill in this field"));
        return;
      }
    }
    state.proxies.push(
      Object.fromEntries(
        ["Name", "Type", "Host", "Port"].map((k) => [
          k.toLowerCase(),
          $("settingsProxy" + k).value,
        ]),
      ),
    );
    save();
    e.target.reset();
    tracker.commit();
    renderProxies();
    announce("saved");
  };
  $("settingsProxyList").onclick = (e) => {
    const b = e.target.closest("[data-remove-proxy]");
    if (!b) return;
    const row = state.proxies[Number(b.dataset.removeProxy)];
    if (!row) return;
    confirmAction({
      object: row.name,
      description: l(
        "Прокси будет удалён из демо-списка.",
        "The proxy will be removed from the demo list.",
      ),
      trigger: b,
      perform: () => {
        const i = state.proxies.indexOf(row);
        if (i >= 0) state.proxies.splice(i, 1);
        save();
        renderProxies();
        $("settingsProxyName").focus({ preventScroll: true });
        return {
          status: "success",
          message: l("Прокси удалён", "Proxy deleted"),
        };
      },
    });
  };
}
