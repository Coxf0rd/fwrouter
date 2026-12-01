import ru from "../locales/ru.js";
import en from "../locales/en.js";
import { state } from "./state.js";
export const t = (key, locale = state.locale) =>
  (locale === "ru" ? ru : en)[key] || en[key] || key;
export const tr = (r, e) => (state.locale === "ru" ? r : e);
