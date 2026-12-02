import { esc } from "../core/dom.js";
import { tr as l } from "../core/i18n.js";

const supported = new Set([
  "text",
  "host",
  "url",
  "number",
  "integer",
  "boolean",
  "select",
  "secret",
  "password",
]);
const validKey = (key) =>
  typeof key === "string" &&
  /^[a-zA-Z0-9_.-]{1,70}$/.test(key) &&
  !["__proto__", "prototype", "constructor"].includes(key);
export const isSecret = (f) =>
  f.secret === true ||
  f.writeOnly === true ||
  ["secret", "password"].includes(f.kind);
const choices = (f) =>
  Array.isArray(f.options)
    ? f.options.filter(
        (o) => typeof o?.value === "string" && typeof o?.label === "string",
      )
    : [];
export function getModuleFields(type, editing = false, module = null) {
  const fields = Array.isArray(type?.fields) ? type.fields : [];
  const allowed = Array.isArray(module?.editableFields)
    ? new Set(module.editableFields)
    : null;
  const visible = fields.filter(
    (f) =>
      f &&
      (!editing || (f.editable !== false && (!allowed || allowed.has(f.key)))),
  );
  const usable = (f) =>
    validKey(f.key) &&
    typeof f.label === "string" &&
    supported.has(f.kind) &&
    (f.kind !== "select" || choices(f).length > 0);
  const result = visible.filter(usable);
  return {
    fields: result,
    supported:
      !visible.some((f) => f.required === true && !usable(f)) &&
      new Set(result.map((f) => f.key)).size === result.length,
  };
}
function bool(value) {
  return value === true
    ? l("Да", "Yes")
    : value === false
      ? l("Нет", "No")
      : "—";
}
function safeValue(value) {
  return typeof value === "string" ||
    (typeof value === "number" && Number.isFinite(value))
    ? value
    : "";
}
const configField = (module, key) =>
  module?.config && Object.hasOwn(module.config, key)
    ? module.config[key]
    : undefined;
export function publicModuleConfig(type, module) {
  return Object.fromEntries(
    getModuleFields(type)
      .fields.filter((f) => !isSecret(f) && f.readable !== false)
      .flatMap((f) => {
        const value = configField(module, f.key);
        return typeof value === "boolean" ||
          typeof value === "string" ||
          (typeof value === "number" && Number.isFinite(value))
          ? [[f.key, value]]
          : [];
      }),
  );
}
export function summarizeConfig(type, module) {
  return getModuleFields(type)
    .fields.filter((f) => f.readable !== false || isSecret(f))
    .map((f) => {
      if (isSecret(f))
        return [
          f.label,
          esc(
            Array.isArray(module.configuredSecrets) &&
              module.configuredSecrets.includes(f.key)
              ? l("Задано · скрыто", "Set · hidden")
              : l("Скрыто", "Hidden"),
          ),
        ];
      const value = configField(module, f.key);
      const display =
        f.kind === "boolean"
          ? bool(value)
          : f.kind === "select"
            ? (choices(f).find((x) => x.value === value)?.label ??
              safeValue(value))
            : safeValue(value);
      return [f.label, display === "" ? "—" : esc(display)];
    });
}
export function renderModuleFields(fields, module) {
  return fields
    .map((f, i) => {
      const id = `moduleField${i}`,
        secret = isSecret(f),
        value = secret ? "" : module ? configField(module, f.key) : f.default;
      const required =
        f.required === true &&
        (!secret ||
          !module ||
          !(
            Array.isArray(module.configuredSecrets) &&
            module.configuredSecrets.includes(f.key)
          ));
      const req = required ? "required" : "";
      const locked =
        f.kind === "boolean"
          ? `<select class="input" id="${id}" ${req}><option value="" ${value == null ? "selected" : ""}>—</option><option value="true" ${value === true ? "selected" : ""}>${l("Да", "Yes")}</option><option value="false" ${value === false ? "selected" : ""}>${l("Нет", "No")}</option></select>`
          : f.kind === "select" && !secret
            ? `<select class="input" id="${id}" ${req}><option value="">—</option>${choices(
                f,
              )
                .map(
                  (o) =>
                    `<option value="${esc(o.value)}" ${value === o.value ? "selected" : ""}>${esc(o.label)}</option>`,
                )
                .join("")}</select>`
            : "";
      const num = f.kind === "number" || f.kind === "integer";
      const bounds =
        num && !secret
          ? `${Number.isFinite(f.min) ? ` min="${f.min}"` : ""}${Number.isFinite(f.max) ? ` max="${f.max}"` : ""} step="${f.kind === "integer" ? 1 : "any"}"`
          : "";
      const max =
        !num && Number.isSafeInteger(f.maxLength) && f.maxLength > 0
          ? ` maxlength="${f.maxLength}"`
          : "";
      const field =
        locked && !secret
          ? locked
          : `<input class="input" id="${id}" type="${secret ? "password" : num ? "number" : f.kind === "url" ? "url" : "text"}" ${req}${bounds}${max} autocomplete="${secret ? "new-password" : "off"}" ${secret ? 'spellcheck="false"' : ""} value="${esc(safeValue(value))}">`;
      return `<label class="field"><span>${esc(f.label)}${required ? " *" : ""}</span>${field}${f.help ? `<small>${esc(f.help)}</small>` : ""}${secret && module && !required ? `<small>${l("Оставьте пустым, чтобы сохранить прежнее значение.", "Leave blank to keep the existing value.")}</small>` : ""}</label>`;
    })
    .join("");
}
export function readModuleFields(fields, root) {
  const config = Object.create(null),
    secrets = [];
  for (const [i, f] of fields.entries()) {
    const el = root.querySelector(`#moduleField${i}`);
    const value = el.value;
    if (isSecret(f)) {
      if (value !== "") {
        config[f.key] = value;
        secrets.push(value);
      }
      continue;
    }
    const trimmed = value.trim();
    if (el.required && !trimmed) {
      el.setCustomValidity(l("Заполните это поле.", "Complete this field."));
      el.reportValidity();
      el.setCustomValidity("");
      return null;
    }
    config[f.key] =
      f.kind === "boolean"
        ? value === ""
          ? null
          : value === "true"
        : f.kind === "number" || f.kind === "integer"
          ? value === ""
            ? null
            : Number(value)
          : f.kind === "select"
            ? value
            : trimmed;
  }
  return { config, secrets };
}
