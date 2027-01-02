import { dictionary, locales } from "../locales/index.js";
import { state } from "./state.js";

export function t(key, locale = state.locale) {
  const values = dictionary(locale);
  if (Object.hasOwn(values, key) && typeof values[key] === "string") return values[key];
  if (typeof key === "string" && key.startsWith("week_")) return values.week_other ?? locales.en.week_other;
  return Object.hasOwn(locales.en, key) && typeof locales.en[key] === "string" ? locales.en[key] : key;
}

// Interpolate only named fields. The caller escapes the final text for its DOM sink.
export const formatMessage = (key, fields) =>
  t(key).replace(/\{(\w+)\}/g, (match, name) => Object.hasOwn(fields, name) ? fields[name] : match);

// Existing paired captions are addressable by their English source in other dictionaries.
export function tr(ru, en) {
  const values = dictionary(state.locale);
  if (values === locales.ru) return ru;
  const messages = values.messages;
  return messages && Object.hasOwn(messages, en) && typeof messages[en] === "string" ? messages[en] : en;
}
