import ru from "./ru.js";
import en from "./en.js";

// Add a dictionary import here and register its BCP 47 language tag.
export const locales = Object.freeze({ ru, en });
export const defaultLocale = "ru";
export const supported = (tag) => typeof tag === "string" && Object.hasOwn(locales, tag);
export const dictionary = (tag) => supported(tag) ? locales[tag] : locales.en;
export const dateLocale = (tag) => dictionary(tag).dateLocale ?? (supported(tag) ? tag : "en");
