const sprite = new URL("../../img/icons.svg", import.meta.url).href;
export const $ = (id) => document.getElementById(id),
  icon = (name, cls = "") =>
    `<svg class="icon ${cls}" aria-hidden="true"><use href="${sprite}#i-${name}"/></svg>`,
  esc = (s) =>
    String(s).replace(
      /[&<>"']/g,
      (x) =>
        ({
          "&": "&amp;",
          "<": "&lt;",
          ">": "&gt;",
          '"': "&quot;",
          "'": "&#39;",
        })[x],
    );
