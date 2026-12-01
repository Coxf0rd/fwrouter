import { icon, esc } from "../core/dom.js";
import { tr as l } from "../core/i18n.js";
const pick = (map, key) => (Object.hasOwn(map, key) ? map[key] : map.unknown);
export const label = (a) => l(a[0], a[1]);
export const badgeOf = (set, k) => {
  let a = pick(set, k);
  return `<span class="badge ${a[2]}">${esc(label(a))}</span>`;
};
export const facts = (items) =>
  items.map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${v}</dd></div>`).join("");
export const detail = (id, title, caption, badges, inside) =>
  `<details class="tool-detail" data-block="${id}"><summary class="card-footer"><span><strong class="tool-row-title">${esc(title)}</strong>${caption ? `<span class="tool-row-caption">${caption}</span>` : ""}</span><span class="tool-right">${badges}${icon("down", "chev")}</span></summary><div class="details-content stack">${inside}</div></details>`;
export function updateDetails(el, value) {
  const open = new Set(
    [...el.querySelectorAll("details[open]")].map((x) => x.dataset.block),
  );
  el.innerHTML = value;
  el.querySelectorAll("details").forEach(
    (x) => (x.open = open.has(x.dataset.block)),
  );
}
