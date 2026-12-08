# 28. Модули отчётов

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | M | низкий | 17 | RP-6, RP-2 (часть этапа 1), RP-8, RP-10, RP-12 (выборочно) |

## Проблема

1. **RP-6.** `reports_finance.py` — 1508 строк и три отчётные темы (финобзор, «Сравнение по годам», формы оплаты/Яндекс Пэй).
2. **RP-2 (этап 1).** `dashboard_routes.py` (1668 строк) держит pydantic-модели тел запросов и редакцию денег рядом с маршрутами.
3. **RP-8.** Три реализации оси месяцев с разными текстами ошибки.
4. **RP-10.** `_value_error_as_400` глотает причину 400 без следа в логах.
5. **RP-12 (выборочно).** Повторяющийся try/except/rollback в `kpi_group_admin.py`, текст `Payment row is not open for entry` в двух местах.

## Где

- RP-6: `build_financial_overview` (`reports_finance.py:83`) и `_aggregate_daily` (`:182`) остаются. Кластер «год к году» `:203-919`:
  `_year_over_year_activity_bounds`, `_year_over_year_source_states`, `_year_over_year_missing_sources`, `OPZ_SPLIT_METRICS` (`:392`),
  `_mask_unknown_year_metrics`, `_year_periods`, `_year_row`, `_monthly_yoy_rows`, `_period_shape`, `_with_year_changes`,
  `YEAR_OVER_YEAR_CHART_METRICS`, `_year_and_month_charts`, `build_year_over_year`; `YOY_SOURCES` (`:77`). Кластер платежей `:920-1508`:
  `build_payment_methods`, `_unapplied_phrases`, `_data_through_note`, `_YANDEX_PAY_EARLIER_POINTER`, `build_yandex_pay_shifts`,
  `_add_yandex_pay_shift_notes`. Билдеры подключены в `dashboard_reports.py:109,122,137,150` через `import reports_finance`.
  Тесты импортируют: `tests/test_dashboard_api.py:18` (`OPZ_SPLIT_METRICS` — 3605, 3826; `_with_year_changes` — 4026);
  `tests/test_yandex_pay_daily.py:14` (`_unapplied_phrases` — 1348, 1351). Упоминания в AGENTS.md: строки ~85 и ~468 (`reports_finance.py`,
  `YOY_SOURCES`); комментарий `dashboard_service.py:647`.
- RP-2: модели `dashboard_routes.py` ~`:141-315` вместе с `MAX_FILTER_IDS`, `RETIRED_GROUP_PCT_FIELDS`, `ISO_DAY`/`_iso_day`. Редакция
  `:479-577`: `REVENUE_BLOCK_COUNT_FIELDS`, `_hide_summary_financials`, `_strip_plan_fact_financials`, `_hide_plan_fact_financials`,
  `_remove_table_field`, `_hide_staff_leaderboard_financials` (использует `deepcopy`). Тест: `from dashboard_routes import
  _hide_staff_leaderboard_financials` (`test_administrator_staff_view.py:7`). Тесты обращаются к `dashboard_routes`: `get_dashboard_access`
  (27 раз, dependency override — остаётся), `save_plan_settings`, `log_portal_audit`, `get_async_db`, `METRIC_VISIBILITY_CONFLICT_DETAIL`.
  В модуле `from __future__ import annotations` — модели обязаны быть импортированы в `dashboard_routes` явно.
- RP-8: `reports_clients._month_starts` (`:55-64`, генератор; сообщение `period is too long: choose a shorter one`; вызовы `:438`, `:562` в
  `list`); `report_common.period_starts` ветка месяца (`:82-104`; `period is too long for granularity {g}: choose a coarser one or a shorter
  period` — для месяца подсказка неверна); `payment_methods.fetch_payment_breakdown` `:521` (встроенный подсчёт) и `_month_slices`
  (`dashboard_service:4109`). Предел `MAX_PERIOD_BUCKETS` = 6000. Тесты ловят только `too long`: `test_payment_methods.py:226` (с `db=None`,
  ошибка обязана быть до запроса; также `test_month_axis_is_bounded…`), `test_reports_clients.py:274`, `test_reports_operations.py:141,152`.
- RP-10: `_value_error_as_400` (`dashboard_routes.py:692-704`), логгер `yclients.dashboard`; 13 использований `with _value_error_as_400()`.
- RP-12: `kpi_group_admin.py` — `try/except IntegrityError → rollback → KpiGroupsConflict` и `except Exception: rollback; raise` и
  `finally clear_group_cache`, трижды (`create_group` ~`:164`, `update_groups` ~`:241`, `save_service_management` ~`:522`).
  `dashboard_routes.py:1353` и `:1433` — `Payment row is not open for entry` (SPA печатает дословно); рядом `:1237` — `Manual fact row is not open for entry`.

## Что сделать

Каждый шаг — отдельный коммит; после каждого `scripts/report_payload_snapshot.py` (до/после, на локальном staging).

1. **RP-6.** (Задача 25, шаг 9, кладёт в `reports_year_over_year.py` ещё и читатели `fetch_year_over_year_facts` / `fetch_opz_year_facts` — после этого шага; здесь их не трогать.) Вынести кластеры в `reports_year_over_year.py` (`build_year_over_year` и всё `:203-919`, `YOY_SOURCES`, `OPZ_SPLIT_METRICS`) и
   `reports_payments.py` (`build_payment_methods`, Яндекс Пэй и их помощники). В `reports_finance.py` остаётся финобзор. Обновить
   `dashboard_reports.py:109,122,137,150`, импорты тестов (`OPZ_SPLIT_METRICS`, `_with_year_changes`, `_unapplied_phrases`) и упоминания
   в AGENTS.md и `dashboard_service.py:647`. Модуль билдера не импортирует `dashboard_reports`.
2. **RP-2 (этап 1).** Вынести модели тел в `dashboard_payloads.py` и редакцию денег в `dashboard_redaction.py`; `dashboard_routes`
   импортирует имена явно (из-за `from __future__ import annotations`). Реэкспортировать `_hide_staff_leaderboard_financials` или поправить
   импорт теста. Переносится только код; этап 2 (`_tenant_sync_health`, коммит видимости в роуте) не входит.
3. **RP-8.** `month_starts(start, end)` в `report_common` (арифметика год/месяц, без импорта `dashboard_service`); единый текст для месяца
   `period is too long: choose a shorter one` (для дней и недель длинный текст остаётся); удалить `reports_clients._month_starts`; заменить
   встроенный подсчёт в `payment_methods`. Проверка предела — до любого запроса (тест с `db=None`).
4. **RP-10.** Один `logger.info` в `_value_error_as_400`: класс исключения и сообщение (контекст-менеджер запроса не получает, при
   необходимости добавить имя маршрута аргументом). Без ПДн.
5. **RP-12.** Один асинхронный контекстный менеджер-страж в `kpi_group_admin.py` вместо трёх копий (rollback, конфликт, сброс кэша групп
   в `finally`). Константа для `Payment row is not open for entry`; рядом — для `Manual fact row is not open for entry`; текст остаётся
   тем же.

## Тесты (сначала)

1. Золотой прогон `scripts/report_payload_snapshot.py` до правок на тех же окнах (слеп к ролям/редакции денег, POST и блокам сравнения).
2. Для RP-2: тест редакции (скрытая выручка у менеджера, личная роль) — существующие `test_administrator_staff_view.py`,
   `test_dashboard_routes_refactor.py` должны пройти без правки ассертов.
3. RP-8: параметризованный тест «слишком длинная ось месяцев → `ReportInputError` / 400» для `period_starts`, клиентских отчётов и форм
   оплаты; ошибка поднимается без запроса к БД.
4. RP-10: `caplog` — 400 пишет одну строку уровня info в `yclients.dashboard` без значений из тела.
5. RP-12: конфликт первой строки членства даёт 409 (`KpiGroupsConflict`), `clear_group_cache` вызывается и при исключении.

## Подводные камни

- Тексты ошибок оси и `detail` строк «not open for entry» читает SPA или тесты — менять только оговорённое.
- `DAILY_ENTRY_FROM`, `fetch_yandex_pay_daily_entries`, `_cashless_days` расположены так нарочно (избегание циклов импорта): при переносе
  платежей не разрывать.
- Реэкспорт нужен только пока тест импортирует приватное имя; лучше поправить тест.
- Месячная ветка `period_starts` ловит `OverflowError`, недостижимый при окне 2000–2099: не усложнять.

## Готово, когда

- [ ] `wc -l reports_finance.py dashboard_routes.py` заметно меньше; новые модули подключены.
- [ ] Золотой diff пуст по всем шагам.
- [ ] `.venv/bin/python -m pytest tests/ -q`, `.venv/bin/ruff check .` чисты.
- [ ] AGENTS.md: структура модулей, упоминания `reports_finance.py`/`YOY_SOURCES` обновлены.

## Не делать

- `window is None or window.covers(...)` (×6: payment_methods 225, 577, 581; dashboard_service 5398; yandex_pay_daily 157, 323) — однострочники,
  а `dashboard_service` в зоне задач 17/19.
- Помощник `note()` для ~47 словарей заметок (reports_clients 9, goods 3, feedback 2, operations 6, services 4, finance 19, team 4) — класса
  багов нет; возможно позже вместе с 36.
- Перенос `DAILY_ENTRY_FROM` — AGENTS называет домом `payment_methods`.
- Объединение парсеров чисел (сообщения видны SPA), хук редакции `staff_leaderboard`, `report_usage.drain` (только тесты).
- Роли-литералы `_require_visibility_admin` — в задаче 27 (AU-7).
- Часть этапа 2 RP-2.
