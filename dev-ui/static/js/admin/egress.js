import { notify } from "../core/activity.js";
import { reportRead, showPending } from "../core/interaction.js";
import { $ } from "../core/dom.js";
import { tr as l } from "../core/i18n.js";
import { api, has, isObj, invalid, errorText, readOnly } from "../core/backend.js";
import { egressSample } from "../demo/data.js";
import { stamp, na } from "../core/format.js";
let egress = null,
  egressBusy = false,
  egressError = "";
export function renderEgress() {
  const btn = $("refreshEgress");
  const unsupported = readOnly && !has("getEgressIps");
  btn.closest(".egress").hidden = unsupported;
  if (unsupported) return;
  const result = api ? egress : egressSample;
  for (const k of ["direct", "vpn"]) {
    const output = $(k === "direct" ? "egressDirectIp" : "egressVpnIp");
    output.textContent = result?.[k] || "—";
    output.title = result?.[k] ? result[k] : na();
  }
  btn.disabled = !has("getEgressIps") || egressBusy;
  showPending(btn, egressBusy);
  btn.title = !has("getEgressIps")
    ? l("API проверки IP не подключён", "IP check API is not connected")
    : l("Обновить адреса", "Refresh addresses");
  $("egressStatus").textContent = !api
    ? l("Демо · примеры адресов", "Demo · example addresses")
    : !has("getEgressIps")
      ? l("API проверки IP не подключён", "IP check API is not connected")
      : egressError
        ? (egress ? l("Предыдущие данные · ", "Previous data · ") : "") +
          egressError
        : egress?.checkedAt && stamp(egress.checkedAt) !== na()
          ? l("Проверено: ", "Checked: ") + stamp(egress.checkedAt)
          : !egress || (!egress.direct && !egress.vpn)
            ? na()
            : "";
}
export async function loadEgress() {
  if (!has("getEgressIps") || egressBusy) return;
  egressBusy = true;
  renderEgress();
  try {
    const data = await api.getEgressIps();
    if (
      !isObj(data) ||
      (!Object.hasOwn(data, "direct") && !Object.hasOwn(data, "vpn"))
    )
      throw invalid();
    const value = (v) =>
      typeof v === "string" &&
      v.length <= 45 &&
      /^[0-9a-f:.]+$/i.test(v) &&
      (v.includes(":") || v.split(".").length === 4)
        ? v
        : null;
    egress = {
      direct: value(data.direct),
      vpn: value(data.vpn),
      checkedAt: data.checkedAt,
    };
    egressError = "";
    reportRead("egress", null, loadEgress);
    return true;
  } catch (e) {
    reportRead("egress", e, loadEgress);
    egressError =
      l("Не удалось проверить IP: ", "IP check failed: ") + errorText(e);
    return false;
  } finally {
    egressBusy = false;
    renderEgress();
  }
}
export function setupEgress() {
  $("refreshEgress").onclick = async () => {
    const ok = await loadEgress();
    if (ok !== undefined)
      notify(ok ? l("Адреса обновлены", "Addresses refreshed") : egressError, {
        kind: ok ? "success" : "error",
      });
  };
}
export function loadInitialEgress() {
  if (!egress) loadEgress();
}
