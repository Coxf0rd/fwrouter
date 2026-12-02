import { $ } from "./dom.js";
import { t } from "./i18n.js";
import { state, save } from "./state.js";

const languages = { ru: "Русский", en: "English" };
export function renderLanguage() {
  const name = languages[state.locale] ?? languages.ru;
  $("localeName").textContent = name;
  $("localeName").lang = state.locale;
  $("localeToggle").setAttribute("aria-label", `${t("language")}: ${name}`);
  $("languageOptions").setAttribute("aria-label", t("language"));
  $("languageOptions")
    .querySelectorAll("[data-locale]")
    .forEach((b) =>
      b.setAttribute("aria-pressed", b.dataset.locale === state.locale),
    );
}
export function setupLanguage(onChange) {
  const trigger = $("localeToggle"),
    picker = $("languagePicker"),
    options = $("languageOptions");
  function toggle(open, restore = false) {
    options.hidden = !open;
    trigger.setAttribute("aria-expanded", open);
    if (open) options.querySelector("[aria-pressed=true]")?.focus();
    else if (restore) trigger.focus();
  }
  trigger.onclick = () => toggle(options.hidden);
  options.onclick = (e) => {
    const locale = e.target.closest("[data-locale]")?.dataset.locale;
    if (!Object.hasOwn(languages, locale)) return;
    state.locale = locale;
    save();
    toggle(false, true);
    onChange();
  };
  picker.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !options.hidden) {
      e.preventDefault();
      toggle(false, true);
    }
  });
  document.addEventListener("click", (e) => {
    if (!options.hidden && !picker.contains(e.target)) toggle(false);
  });
  picker.addEventListener("focusout", (e) => {
    if (e.relatedTarget && !picker.contains(e.relatedTarget)) toggle(false);
  });
}
