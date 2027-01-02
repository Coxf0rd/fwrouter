import { $ } from "./dom.js";
import { t } from "./i18n.js";
import { state, save } from "./state.js";
import { locales, supported } from "../locales/index.js";

export function renderLanguage() {
  const name = t("languageName");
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
  for (const tag of Object.keys(locales)) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "language-option";
    button.dataset.locale = button.lang = tag;
    const name = document.createElement("strong"), code = document.createElement("small");
    name.textContent = t("languageName", tag);
    code.textContent = tag.toUpperCase();
    button.append(name, code);
    options.append(button);
  }
  function toggle(open, restore = false) {
    options.hidden = !open;
    trigger.setAttribute("aria-expanded", open);
    if (open) options.querySelector("[aria-pressed=true]")?.focus();
    else if (restore) trigger.focus();
  }
  trigger.onclick = () => toggle(options.hidden);
  options.onclick = (e) => {
    const locale = e.target.closest("[data-locale]")?.dataset.locale;
    if (!supported(locale)) return;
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
