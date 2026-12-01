import { api, has } from "../core/backend.js";
import { $, esc } from "../core/dom.js";
import { tr as l } from "../core/i18n.js";
export function renderContext(journalTab) {
  const legend = [
    [
      "error",
      "Ошибка",
      "Error",
      "Зафиксировано нарушение работы.",
      "A failure was detected.",
    ],
    [
      "warn",
      "Предупреждение",
      "Warning",
      "Работа возможна, но обнаружено отклонение.",
      "The component may still work, but a deviation was detected.",
    ],
    [
      "neutral",
      "Нет данных",
      "No data",
      "Состояние не установлено.",
      "The state could not be determined.",
    ],
    [
      "warn",
      "Устаревшие данные",
      "Stale data",
      "Последняя проверка уже не гарантирует актуальность.",
      "The previous check is no longer reliably current.",
    ],
  ];
  let rows;
  if (journalTab === "diagnostics")
    rows = legend.map(([c, r, e, rd, ed]) => [
      `<span class="badge ${c}">${l(r, e)}</span>`,
      l(rd, ed),
    ]);
  else if (journalTab === "rules")
    rows = [
      [
        l("Сохранённая конфигурация", "Saved configuration"),
        l(
          "Показывает правила, записанные в конфигурации.",
          "Shows the rules stored in configuration.",
        ),
      ],
      [
        l("Применение в runtime", "Runtime application"),
        l(
          "Показывает правила, которые backend подтвердил как действующие.",
          "Shows rules the backend confirmed are in effect.",
        ),
      ],
      [
        l("Обновление Re-filter", "Re-filter update"),
        l(
          "Загрузка, генерация и применение — отдельные этапы. При обновлении UI не отправляет ручные правила и настройки.",
          "Download, generation, and application are separate phases. The UI does not submit manual rules or preferences when updating.",
        ),
      ],
    ];
  else if (journalTab === "controls")
    rows = [
      [
        l("Источник и серверы", "Source and servers"),
        l(
          "Обновление источника меняет инвентарь. Проверяйте состояние применения в runtime отдельно.",
          "Refreshing a source updates the inventory. Check runtime application separately.",
        ),
      ],
      [
        l("VPN-auto", "VPN-auto"),
        l(
          "Ограничение по источнику влияет только на автоматический выбор. Доступность для ручного выбора определяет backend.",
          "Source scope only affects automatic selection. The backend determines whether manual selection is allowed.",
        ),
      ],
      [
        l("Секретные URL", "Secret URLs"),
        l(
          "После сохранения показывается только замаскированный адрес, переданный backend.",
          "After saving, only the masked URL returned by the backend is displayed.",
        ),
      ],
    ];
  else
    rows = [
      [
        l("Источник журнала", "Journal source"),
        l(
          api
            ? has("getEvents")
              ? "Записи загружаются из FWRouter. Журнал не определяет состояние системы."
              : "API журнала не подключён."
            : "Здесь показаны демонстрационные события. Журнал не определяет состояние системы.",
          api
            ? has("getEvents")
              ? "Entries are loaded from FWRouter. The journal does not determine system health."
              : "The journal API is not connected."
            : "These are demo events. The journal does not determine system health.",
        ),
      ],
      [
        l("Фильтры", "Filters"),
        l(
          "Категория, уровень и поиск работают вместе. Очистите поиск, чтобы снова увидеть все записи категории.",
          "Category, level and search are combined. Clear search to show all entries in the category.",
        ),
      ],
      [
        l("Фактическое состояние", "Actual state"),
        l(
          "Откройте «Здоровье» для диагностики компонентов или «Правила» для проверки применения политики.",
          "Open Health for component checks or Rules to inspect the applied policy.",
        ),
      ],
    ];
  $("contextBody").innerHTML = rows
    .map(
      ([title, description]) =>
        `<div class="context-item"><h4>${title}</h4><p class="note">${esc(description)}</p></div>`,
    )
    .join("");
}
