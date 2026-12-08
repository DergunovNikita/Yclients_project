# 17. Модуль фильтров и окон `dashboard_filters.py`

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | M | низкий | 01, 16 | DS-2, RP-7, DS-14, DS-17d |

## Проблема

`dashboard_service.py` — 9295 строк, и 17 его приватных имён (`_staff_match`, `_company_scope_clause`, `_appt_revenue_filters`, …) — по сути публичный API для 16 соседних модулей: `reports_*`, `report_common`, `payment_methods`, `yandex_pay_daily`, `kpi_group_admin`, `dashboard_routes`, `dashboard_reports`, `api.py`, два скрипта и 10 тестовых файлов. Подчёркивание говорит «приватное», а каждая правка 9-тысячной простыни, которой они зависят, — риск для отчётов. При этом эти имена — **замкнутый лист**: чистые SQL-предикаты, окно отчётности, `DateRange`, фильтры выручки/товаров, маркеры названий; им не нужно ничего из остального файла.

Проверено AST-скриптом замыкания (`ds_closure.py`) на `44b924a`: 55 имён и 753 строки определений от корней, названных в DS-2; плюс то, что скрипт **не видит**, потому что оно не упоминается по имени (регистрация `@compiles`, `if … raise` при загрузке модуля): итого **61 определение, ≈ 800 строк** (а с пустыми строками и декораторами ≈ 870 строк файла). Нужны им только `models`, `config`, `clock` (после задачи 16 — только `import clock`, да и тот лишь для `factual_now`), `plan_config`-констант нет, `kpi_groups` не нужен (замыкание его не использует).

Зачем это сейчас: задачи 19 (раскол остатка) и 28 (модули отчётов) невозможны, пока отчёты ходят за предикатами в `dashboard_service`, а каждое из 17 имён живёт под «приватным» именем, которое «не принято» менять.

## Где

Что переезжает (символы с текущими строками; всё — `dashboard_service.py`):

- **Константы и типы** (`:104–:124`): `GOODS_SALE_TYPE_ID`, `SERVICE_SOLD_ITEM_TYPE`, `GOODS_SOLD_ITEM_TYPE`, `COMPLETED_ATTENDANCE`, `PERSONAL_ACCOUNT_TYPES`, `PERSONAL_ACCOUNT_EXPENSE_MARKERS`, `NON_CASH_ACCOUNT_MARKERS`, `NON_COSMETICS_GOODS_MARKERS`, а также `MIN_REPORT_DATE` / `MAX_REPORT_DATE` (`:119–:120`; замыкание их не требует, но это границы календаря рядом с `DateRange` — AGENTS.md, «Окно вне 2000…2099», называет их с файлом).
- **Блок пресетов** (`:150–:156`): `OverviewPeriodPreset`, `PRESET_MONTHS_BACK` **и следующий за ними `if set(get_args(OverviewPeriodPreset)) != {…}: raise RuntimeError(…)`** — скрипт замыкания эту проверку не видит, а без неё пара перестала бы защищаться от расхождения.
- `shift_months_back` (`:159`), `PeriodOutOfRangeError` (`:167`), `DateRange` (`:172`), `StaffSelection` (`:529`).
- Предикаты по сотруднику и визитам (`:532–:757`): `_staff_match`, `_staff_in`, `_business_staff_id_condition`, `business_appointment_condition`, `_financial_appointment_direct_condition`, `_financial_appointment_fallback_condition`, `financial_appointment_match_condition`, `_financial_appointment_branches_union`, `financial_goods_transaction_match_condition`, `_goods_seller_staff_id`, `_financial_attributed_staff_id`, `_business_financial_master_condition`, `_coerce_date`, `_company_scope_clause`, `day_window`.
- Окно отчётности (`:794–:974`): `ReportingWindow`, `_reporting_day`, `reporting_window_clause`, `branches_not_yet_left`, `branch_window_overlap_clause`, `fetch_reporting_windows`, `factual_now`, `factual_branch_date`, `_appointment_factual_at_condition`; рядом `_coerce_time` (`:977`) остаётся в `dashboard_service` до задачи 19 (его потом берёт блок часовых поясов).
- Фильтры выручки и товаров (`:992–:1405`): `_appt_revenue_filters`, `_goods_revenue_filters`, `_title_contains_marker`, `cosmetics_goods_clause`, `_service_paid_filters`, `_goods_paid_filters`, `_financial_staff_attribution_condition`, `_physical_account_condition`, `_personal_account_condition`, `_service_revenue_union`, `_direct_payment_filters`, `_direct_revenue_classifiers`, `_direct_revenue_stmt`.
- **Пользовательские SQL-конструкции, которых нет в замыкании по именам** (их цепляет только декоратор): `_TitleContains` (`:1043`), `_render_pattern` (`:1063`), `_compile_title_contains` и `_compile_title_contains_sqlite` (`:1067–:1084`, `@compiles`). Забыть `_render_pattern` или компиляторы — `_TitleContains` не скомпилируется (`NotImplementedError`/`NameError` только при выполнении запроса).
- `_service_group_key` (`:1852`), `_financial_account_join` (`:1874`), `_transaction_service_catalog_join` (`:1881`), `_financial_service_catalog_join` (`:1888`).
- **`_DayShift`** (`:3386`) и два его `@compiles` (`:3405–:3415`) — **решение этой задачи, расходящееся с DS-5b**: аудит оставлял его с ОПЗ, но это такая же листовая SQL-конструкция без зависимостей (только SQLAlchemy), и ей пользуются **два** слоя — префильтр ОПЗ (`_booked_within_anchor_reach`) и `reports_clients.py:19, :627–:628` (выручка под риском оттока). Положить её в `opz_events.py` значило бы заставить отчёт клиентов импортировать глубокий модуль ради одного SQL-конструктора. Кладём рядом с `_TitleContains`, переименовав в `DayShift`.

Что **остаётся** в `dashboard_service` (было в «кластере»): `_source_coverage_status`, `_personal_account_coverage` (читают БД, тянут `_appointment_company_ids` и `branch_company_ids` — это слой выше), `_appointment_company_ids`, `OPZ_SURVIVOR_ID_LIMIT`, `OpzEvent`, `MAX_INPUT_VALUE`, `PLAN_SETTINGS_SOURCE`, `FIRED_STAFF_MONTHS_PER_QUERY`.

Кто импортирует (подтверждено AST-обходом по всем `*.py`, включая `tests/`, `scripts/`, `alembic/`): `reports_finance`, `reports_clients`, `reports_goods`, `reports_services`, `reports_operations`, `reports_feedback`, `report_common`, `report_payload`, `reports_team`, `report_usage`, `dashboard_reports`, `dashboard_routes`, `payment_methods`, `yandex_pay_daily`, `kpi_group_admin`, `api.py` (`PeriodOutOfRangeError`), `scripts/set_reporting_window.py`, `scripts/backfill_staff_schedules.py`; тесты: `test_dashboard_service_w3` (`DateRange`, `PeriodOutOfRangeError`), `test_dashboard_api`, `test_yandex_pay_daily`, `test_payment_methods`, `test_branch_order`, `test_report_usage`, `test_set_reporting_window`, `test_multiselect_filters`, `test_financial_join_equivalence`, `test_opz_events_prefilter` (`_DayShift`). Упоминания в `alembic/versions/0048` и `0064` — комментарии, не импорты.

## Что сделать

Порядок коммитов (после задач 16 и 01): **0 → 1 → 2 → 3**, каждый с полным прогоном и золотым прогоном (кроме 0 и 3, где золотой лишь для спокойствия).

**Коммит 0 — страховочные тесты** (см. «Тесты»).

**Коммит 1 — дословный перенос + явный реэкспорт.**

1. Создать `dashboard_filters.py`; **первая строка кода — `from __future__ import annotations`** (как в `dashboard_service.py:3`: `DateRange._preceding_window -> DateRange` ссылается на класс до его завершения). Перенести определения **без правки тел**, в прежнем порядке (зависимости идут сверху вниз, как в исходнике — ничего переставлять не нужно).
2. Недостающие/лишние импорты в обоих файлах находит `ruff check .` (`F821`/`F401`) — угадывать их вручную не нужно. `dashboard_filters` импортирует только внешние пакеты, `models`, `config` (`DEFAULT_BRANCH_TIMEZONE`) и `clock`; **он не импортирует `dashboard_service`** (ни прямо, ни косвенно) — иначе цикл на загрузке.
3. В `dashboard_service.py` — один явный блок `from dashboard_filters import (…)  # noqa: F401` со **всеми** перенесёнными именами (`*` нельзя): так 40+ мест импорта и `dashboard_service.<имя>` в тестах продолжают работать без правок. Имена, которыми сам `dashboard_service` не пользуется, ruff без `noqa` пометил бы `F401` — поэтому комментарий.
4. Прогнать: `ruff`, весь `pytest`, золотой прогон (до/после, см. brief проекта; `--out`, не только `--compare`).

**Коммит 2 — репойнт и публикация имён.**

1. Во всех перечисленных выше файлах заменить импорт из `dashboard_service` на импорт из `dashboard_filters`.
2. Переименовать (убрать `_`) имена, которыми пользуются **другие модули**, — 17 штук, одним коммитом по всему репозиторию (`ruff`/`pytest` ловят пропуски): `_staff_match` → `staff_match`, `_staff_in` → `staff_in`, `_company_scope_clause` → `company_scope_clause`, `_coerce_date` → `coerce_date`, `_appointment_factual_at_condition` → `appointment_factual_at_condition`, `_appt_revenue_filters` → `appt_revenue_filters`, `_goods_revenue_filters` → `goods_revenue_filters`, `_goods_paid_filters` → `goods_paid_filters`, `_service_paid_filters` → `service_paid_filters`, `_service_revenue_union` → `service_revenue_union`, `_direct_revenue_classifiers` → `direct_revenue_classifiers`, `_physical_account_condition` → `physical_account_condition`, `_business_financial_master_condition` → `business_financial_master_condition`, `_financial_appointment_branches_union` → `financial_appointment_branches_union`, `_service_group_key` → `service_group_key`, `_transaction_service_catalog_join` → `transaction_service_catalog_join`, `_DayShift` → `DayShift`. Остальные имена (`_reporting_day`, `_direct_payment_filters`, `_render_pattern`, …) остаются приватными: ими пользуется только сам `dashboard_filters` или `dashboard_service` (последнему они нужны — импортирует их по имени, подчёркивание у импорта допустимо; если захочется публичности, переименовать так же).
3. **Докстринги `staff_match` / `staff_in` не трогать**: в них записано правило «`StaffSelection` нельзя сравнивать через `==` и `int()`» (AGENTS.md «Фильтры… (API)»).
4. Удалить из блока реэкспорта в `dashboard_service` имена, которых там никто не использует (ruff `F401` без `noqa` покажет; оставить `noqa` только тем, что реально читают другие модули через `dashboard_service.`). Цель — реэкспорт почти пуст.
5. `_iso_datetime` (`dashboard_service.py:1965`, одна строка; единственный пользователь — `kpi_group_admin.py`) перенести в `kpi_group_admin.py` (DS-17d).
6. Синхронно с кодом — AGENTS.md (см. «Подводные камни»).

**Коммит 3 — `ReportingWindow.left_before` (маленький).**

Проверка «филиал ушёл до дня X» написана инлайном; строгое `<` — условие (последний день окна ещё свой):

```python
def left_before(self, day: date) -> bool:
    """The branch's last day is earlier than `day`: it had left the tenant by then."""
    return self.end is not None and self.end < day
```

Заменить:
- `save_plan_settings` (`dashboard_service.py:7617`): `if window is not None and window.left_before(period_start):`
- `_write_manual_facts` (`:8583`) и `yandex_pay_daily.py:449` (`target`), `kpi_group_admin.py:416` (`factual_branch_date()`);
- `branches_not_yet_left` (`dashboard_filters`, бывш. `:873–:880`): условие в списковом выражении становится `window is None or not window.left_before(start)` (три ветки `None`/`end is None`/`end >= start` сворачиваются без смены смысла);
- `reports_clients._branch_horizons` (`:95–:98`): `if window.left_before(today)` (значение словаря остаётся `window.end`).
Пять мест в записи + `branches_not_yet_left` + вариант в `reports_clients` — всего семь замен. **Не** трогать `window.covers(day)` (ручные факты `:8348`, `yandex_pay_daily.py:157, :323`, `payment_methods`) — это обратная сторона, иное условие: `covers` проверяет и начало.

## Тесты (сначала)

Политика владельца: поведение, а не текст; существующие тесты — основной рубеж.

1. **`test_title_contains_compiles_per_dialect`** (коммит 0; рядом с `test_day_shift_renders_postgres_date_arithmetic`, `tests/test_opz_events_prefilter.py:137`): `select(_TitleContains(literal('x'), 'сертификат'))` компилируется `postgresql.dialect()` в строку с `ILIKE` и без падения, а `sqlite.dialect()` — в три `LIKE` без `ILIKE`. Сегодня PG-ветка в CI не исполняется вовсе (`_compile_title_contains` покрыта 0 из 7 строк, DS-1); после переноса именно `@compiles` — то, что легче всего потерять. Не зависит от PostgreSQL-сервера.
2. **`test_day_shift_*`** (`:137`, `:143`) переезжают на `dashboard_filters.DayShift` в коммите 2 — они же проверяют `inherit_cache`/`_traverse_internals` (кэш-ключ статемента зависит от `days`).
3. **`test_reporting_window_left_before`** (коммит 3, чистый юнит): `end=None` → `False` для любого дня; `end == day` → `False` (последний день ещё свой); `end == day - 1` → `True`; `start` на результат не влияет.
4. Существующие, обязанные остаться зелёными: `tests/test_dashboard_api.py` (окна отчётности: `test_reporting_end_*`, `test_manual_facts_respect_the_branch_reporting_end`, `test_dashboard_branch_scope_applies_to_plan_settings_write`), `test_kpi_group_api.py`/`test_kpi_group_facts.py` (отбой записи для ушедшего филиала), `test_yandex_pay_daily.py`, `test_financial_join_equivalence.py`, `test_report_comparison.py`, `test_branch_order.py`.
5. **Золотой прогон** (`scripts.report_payload_snapshot`): до — на `:8020`, после — worktree на `:8021`, uvicorn перезапускать; `--out` в файлы и разбирать расхождения (в `--compare` видны только 20). Слепые зоны: роли и скрытие денег, POST-пути (запись плана/ручных фактов), блоки сравнения — их держат эндпоинт-тесты из п. 4.

## Подводные камни

- **Патч реэкспорта не достаёт перенесённый код.** Между коммитами 1 и 2 `dashboard_service.<имя>` — лишь ссылка на объект из `dashboard_filters`. `monkeypatch.setattr(dashboard_service, 'factual_now', …)` сдвигает только это ссылочное имя, а все вызовы внутри `dashboard_filters` (`factual_branch_date`) ищут `factual_now` в **своём** модуле. Именно поэтому задача 16 — предусловие: после неё патчи идут по `clock.utcnow`. Остальные патчи `dashboard_service` в тестах (`yclients_analytics.fetch_record_stats` — 13 мест; `OPZ_SURVIVOR_ID_LIMIT`; `_stored_manual_facts`; `_extra_service_revenue_by_staff`) переносимых имён не касаются. `OPZ_SURVIVOR_ID_LIMIT` **остаётся с `_opz_events`** (задача 19) — не класть его в `dashboard_filters`, тест `test_opz_events_prefilter.py:56` патчит модуль, который его читает.
- **`inherit_cache` и `_traverse_internals`** у `_TitleContains` (`marker`, `dp_string`) и `_DayShift` (`days`, `dp_plain_obj`): переносить класс **целиком, с атрибутами**. Без `_traverse_internals` два сдвига на разное число дней делили бы один скомпилированный SQL из кэша (комментарий в коде и AGENTS.md «Якорный визит ОПЗ»).
- **`from __future__ import annotations`** в новом файле обязательна (см. выше); `@dataclass(frozen=True)` у `DateRange` и `ReportingWindow` — вместе с `from dataclasses import dataclass`.
- **Цикл импортов.** `dashboard_filters` не должен импортировать `dashboard_service` и `kpi_groups`-цепочку, зависящую от него (сегодня `kpi_groups` лишь `plan_config` и `models` — безопасно; замыкание его не использует). Все пользователи — односторонние (`dashboard_service` → `dashboard_filters`, а не наоборот); проверка — просто `python -c "import dashboard_filters"` в чистом процессе: при цикле он упадёт сразу.
- **AGENTS.md — обязательно, в том же PR.** Файл называется с `dashboard_service.py` ровно в пяти местах: `reporting_window_clause()` (`:252`), `MIN_REPORT_DATE` / `MAX_REPORT_DATE` (`:925`), а в задаче 19 — `MAX_INPUT_VALUE` (`:530`), `_period_relevant_staff_clause` (`:979`), `branch_order_by()` (`:1139`). В этой задаче правятся `:252` и `:925` → `dashboard_filters.py`; плюс строка «Структура» про `dashboard_routes.py / dashboard_service.py` (`:79`) получает новую строку про `dashboard_filters.py` («предикаты и окна, без БД-чтения кроме `fetch_reporting_windows`»). Упоминания **без файла** (`_staff_match` — `:1028–:1029`, `_staff_in` — `:1028, :1085, :1131`, `_company_scope_clause` — `:280`, `_appt_revenue_filters` — `:507`, `_service_revenue_union` — `:956, :1190`, `_physical_account_condition` — `:1195`, `_DayShift` — `:1403, :1407`) верны и после переноса — правятся только **переименованные** (без `_`): быстрый способ — `grep -nE '_staff_match|_staff_in|_company_scope_clause|_appt_revenue_filters|_service_revenue_union|_physical_account_condition|_DayShift' AGENTS.md`.
- **`fetch_reporting_windows` возвращает только филиалы с непустым окном** (`!= ReportingWindow()`), поэтому в местах `left_before` проверка `window is not None` сохраняется — `windows.get(id)` даёт `None` для филиала без окна.
- **Два варианта «покрытия окна»:** `window_covers`/`window_covers_day` в `payment_methods` и `yandex_pay_daily` — свой слой (с отсутствующим окном = «покрыто»); не сливать с `left_before` (другая половина условия).
- **PostgreSQL vs SQLite.** `_TitleContains` компилируется по диалектам; тест коммита 0 фиксирует обе формы. Сам перенос не меняет SQL — это проверяет золотой прогон на копии прода (PG) и `pytest` (SQLite).
- Регистрация `@compiles` происходит при импорте модуля, где определён класс; `dashboard_service` импортирует `dashboard_filters` в начале, поэтому к первому запросу всё зарегистрировано.
- `scripts/set_reporting_window.py` и `scripts/backfill_staff_schedules.py` — вне тестового покрытия импортов: переписать вручную и запустить `python -c "import scripts.set_reporting_window, scripts.backfill_staff_schedules"`.

## Готово, когда

- [ ] `dashboard_filters.py` существует, ни `dashboard_filters` не импортирует `dashboard_service`, ни обратный реэкспорт не содержит `*`.
- [ ] `grep -rnE "from dashboard_service import|dashboard_service\.(_staff_match|_staff_in|_company_scope_clause|_appt_revenue_filters|_coerce_date|factual_|DateRange|ReportingWindow)" --include=*.py . | grep -v '^./.venv'` — нет ни одного импорта перенесённых имён из `dashboard_service` (реэкспорт в `dashboard_service` либо пуст, либо ограничен именами, которые читают только тесты, с комментарием).
- [ ] `.venv/bin/ruff check .` и `.venv/bin/python -m pytest` зелёные после каждого из коммитов 1, 2, 3; `pytest --collect-only -q | tail -1` — число тестов выросло ровно на новые тесты.
- [ ] Золотой прогон: 0 расхождений (или расхождения классифицированы как «движение по времени»: окна, включающие сегодня, и `revenue_at_risk`).
- [ ] AGENTS.md обновлён (5 мест с файлом, `Структура`, переименованные имена); `wc -l dashboard_service.py` ≈ 8400–8500.
- [ ] Семь замен `left_before` сделаны; `grep -rn "window.end < " --include=*.py .` пуст вне `dashboard_filters`.

## Не делать

- Не использовать `from dashboard_filters import *` ни в реэкспорте, ни в репойнте — теряется список публичных имён, и пропадает защита ruff.
- Не «чинить заодно»: не менять сигнатуры, не объединять `_staff_match`/`_staff_in`, не трогать `_direct_payment_filters` и `fetch_reporting_windows` (кэш/запрос). Перенос дословный; рефакторинг — отдельным коммитом после зелёного золотого прогона.
- Не переименовывать `company_ids` → `allowed_company_ids` в этом PR (это шаг в задаче 19, после всех переносов): сигнатуры `_service_revenue_union` и `_direct_payment_filters` меняются там один раз.
- Не тащить в модуль `_source_coverage_status`, `_personal_account_coverage`, `_appointment_company_ids` (читают БД и тянут `branch_company_ids` — это цепочка филиалов) и `_coerce_time` (уйдёт блоком часовых поясов в задаче 19).
- Не вводить объект `Scope`/dataclass для `(company_id, staff_id, allowed_company_ids, factual_at)` — этап 2 (S2-06).
- Не публиковать имена, которыми пользуется один `dashboard_service` (`_reporting_day`, `_render_pattern`): подчёркивание — честное описание.
