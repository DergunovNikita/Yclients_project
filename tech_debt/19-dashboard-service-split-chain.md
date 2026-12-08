# 19. Дальнейший раскол `dashboard_service`

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | L (девять коммитов по S–M) | низкий на шаг | 17, 18 (для шага e), 16 | DS-5 a–e, DS-18 (часть этапа 1), DS-17c |

> В README зависимость указана «17»; шаг **e** дополнительно требует **18** (`plan_values` использует `derive_metric_values` и `round_*` из `plan_fact_payload`), а шаг **a** — предварительного переноса из шага «pre». Порядок ниже — единственный, при котором нет обратных ссылок.

## Проблема

После задач 17 и 18 в `dashboard_service.py` остаётся ≈ 8000 строк. Ниже — слои, которые вынимаются **переносом без переписывания**, потому что каждый замкнут над уже вынесенным нижним слоем. Проверено AST-скриптами (`ds_closure.py`, `ds_graph.py`, мои пересчёты замыканий с «остановкой» на уже перенесённых именах) на `44b924a`:

| Шаг | Модуль | Имён | Строк определений | Откуда |
|---|---|---|---|---|
| pre | `dashboard_filters` (+ месячные и часовые помощники) | 4 + 6 | 24 + 55 | `:4109, :7054–:7075`; `:977, :3654–:3668, :4032–:4059, :4436` |
| a | `staff_roles.py` | 13 | 454 | `:111, :4126–:4435, :6106–:6280` |
| b | `opz_events.py` | 9 | 345 | `:240, :113, :1639–:1694, :3418–:3738` |
| d | `branches.py` | 7 | 121 | `:9163–:9295` |
| c1 | `manual_fact_values.py` | 11 | 259 | `:5435–:5715` |
| c2 | `manual_fact_editor.py` | 20 | 691 | `:7970–:8700` |
| e1 | `plan_values.py` | 13 | 240 | `:116, :126–:141, :7076–:7370` (часть) |
| e2 | `plan_settings.py` | 8 | 639 | `:7125–:7969` (остаток) |

Итого переезжает ≈ 2 800 строк определений (вместе с 17 и 18 — ≈ 4 000 из 8 661). Это **не** этап 2: ни одна сигнатура не меняется, нет новых абстракций.

## Где

Ниже по шагам: что едет, кто импортирует снаружи, какие патчи тестов переезжают, какие обратные ссылки надо разрешить заранее. Номера строк — `44b924a`.

### Шаг pre — вниз, в `dashboard_filters`, всё, на что ссылаются будущие модули

Месячные помощники (чистые): `_month_slices` (`:4109`), `_plan_month_range` (`:7054`), `_month_value` (`:7064`), `_month_window` (`:7068`). Часовые пояса — замкнутый лист из 6 имён, 55 строк: `_coerce_time` (`:977`), `_company_timezone_names` (`:3654`, читает `Company`, кэш `db.info['company_timezone_names']`), `_branch_timezone` (`:4032`), `_local_event_moment` (`:4039`), `_schedule_slot_covers_local_moment` (`:4046`), `_local_moment` (`:4436`). Решение аудита: месячные помощники — в `dashboard_filters`; **часовые добавлены мной**: DS-5b относил их к ОПЗ, но ими пользуются `yandex_pay_daily` и `reports_operations` (не про ОПЗ), и `_opz_events` нужен только `_coerce_time`/`_local_event_moment` — их нижняя граница естественно в `dashboard_filters`, рядом с `factual_branch_date` (тоже филиальное время).

- Импортёры снаружи: `payment_methods.py` (`_month_slices`, `_month_value`, `_plan_month_range`), `yandex_pay_daily.py` (`_month_window`; часовые: `_branch_timezone`, `_company_timezone_names`, `_local_event_moment`, `_schedule_slot_covers_local_moment`), `reports_operations.py` (`_branch_timezone`, `_company_timezone_names`, `_local_moment`), тест `tests/test_fired_staff_history.py` (`_month_slices`).
- Имена публикуются без `_` (все пересекают границу модуля): `month_slices`, `plan_month_range`, `month_value`, `month_window`, `coerce_time`, `company_timezone_names`, `branch_timezone`, `local_event_moment`, `schedule_slot_covers_local_moment`, `local_moment`.
- Это ровно тот шаг, что разрешает обратные ссылки `role_periods → plan_settings (_month_window)`, `manual_readers → plan_settings (_month_window)`, `staff_listings → plan_settings (_month_window)`, `plan_payload → plan_settings (_month_window)`, `opz → admin_events_sched (_branch_timezone, _local_event_moment)`.

### Шаг a — `staff_roles.py` (роли сотрудников по месяцам)

13 имён, 454 строки: `FIRED_STAFF_MONTHS_PER_QUERY`, `_staff_role_segments`, `_administrator_role_periods_by_company`, `RolePeriods`, `_drop_role_period_caches`, `_staff_role_periods_by_company`, `_staff_role_periods_by_staff`, `_fired_staff_active_months`, `_resolve_staff_role_periods`, `_staff_category`, `_admin_staff_ids_by_company`, `_counts_as_staff`, `_period_relevant_staff_clause` (последние четыре лежат сегодня в кластере «staff context», `:6106–:6280`, но замыкание их требует — переезжают вниз). Нужны им только `dashboard_filters`, `models`, `plan_config`.

- Импортёры снаружи: `yandex_pay_daily.py:39–40` (`_admin_staff_ids_by_company`, `_administrator_role_periods_by_company`); тесты `test_fired_staff_history.py` (`:253`, `:333`: `_administrator_role_periods_by_company`, `_fired_staff_active_months`), `test_dashboard_service_w3.py:191`.
- Внутри `dashboard_service` их зовут (из других функций): `_staff_role_periods_by_staff` ×2, `_administrator_role_periods_by_company` ×4, `_period_relevant_staff_clause` ×3, `_staff_role_segments` ×3, `_counts_as_staff` ×3, `_admin_staff_ids_by_company` ×3, `_staff_category`, `_staff_role_periods_by_company`, `_drop_role_period_caches`. Эти имена пересекают границу — публикуются без `_`; остальные (`_resolve_staff_role_periods`, `_fired_staff_active_months`…) — только если их импортирует кто-то снаружи (тест → да для `_fired_staff_active_months`).
- Кэши `db.info` (`'administrator_role_periods'`, `'staff_role_periods'`) принадлежат этому модулю. **Но `_drop_role_period_caches` (`:4226`) чистит ещё два чужих ключа по строковому имени**: `'staff_opz_segments'` (кэш остаётся в `dashboard_service`, `:6445`) и `'current_month_administrator_keys'` (кэш переедет в `manual_fact_editor`, шаг c2, `:8083`). Перенос ничего не ломает (ключи — строки), но связь невидима: переименовать ключ в одном месте — значит получить «устаревшую роль после сохранения плана». Зовут её обе записи: `save_plan_settings` (`:7580` и `:7961`).
- Реэкспорт не нужен: внешних импортёров ≤ 3, репойнтим сразу в этом же коммите.

### Шаг b — `opz_events.py` (только ядро)

9 имён, 345 строк: `OPZ_SURVIVOR_ID_LIMIT` (`:113`), `OpzEvent` (`:240`), `_first_visit_days` (`:1639`), `_first_visit_join` (`:1667`), `_booked_within_anchor_reach` (`:3418`), `_visit_order_key` (`:3431`), `_opz_events` (`:3441`, 211 строк), `_scope_opz_events` (`:3671`), `_first_visit_count` (`:3708`). Всё над `dashboard_filters` (включая `DayShift`, `coerce_time`, `local_event_moment`).

- **`_opz_split_metrics` (`:3781`) и `fetch_opz_year_facts` (`:3839`) остаются в `dashboard_service`.** Причина — обратные ссылки, которые нельзя разрешить переносом: `_opz_split_metrics` зовёт `_staff_opz_window_facts` (`:6531`, слой «staff context») и `_resolve_plan_period` (`:5716`), `fetch_opz_year_facts` — `_manual_opz_by_month` и цепочку плана; вместе с ними замыкание тянет 89 имён и ≈ 2 200 строк (DS-5b). Остаются там, где лежат.
- Импортёры снаружи: только тесты — `test_opz_events_prefilter.py` (3 вызова `_opz_events`, патч `OPZ_SURVIVOR_ID_LIMIT`), `test_opz_split.py` (1). `reports_finance` берёт `fetch_opz_year_facts`/`_opz_split_fields` из `dashboard_service` — остаются.
- **Патч, который переезжает:** `monkeypatch.setattr(dashboard_service, 'OPZ_SURVIVOR_ID_LIMIT', …)` (`tests/test_opz_events_prefilter.py:56`) → `opz_events`: константу читает `_opz_events` из **своего** модуля; патч старого адреса молча перестанет работать (и тест, проверяющий сужение при превышении лимита, пройдёт «вхолостую» или упадёт на размере). `OPZ_SURVIVOR_ID_LIMIT` **остаётся с `_opz_events`** (не в `dashboard_filters`).
- Кэш `db.info['opz_events']` (`:3460`) — внутри модуля. `_first_visit_join` и `_first_visit_count` уходят вместе: в `dashboard_service` их зовут обзор (`:2606`), администраторские факты (`:4976`), `_opz_split_metrics` (`:3808`), сегменты (`:6546`); теперь они импортируются.
- `OpzEvent` — frozen-датакласс, используется 8 функциями выше по стеку; его публикуют из `opz_events`.

### Шаг d — `branches.py` (ДО c и e)

7 имён, 121 строка: `UNDEFINED_TABLE_SQLSTATE`, `branch_order_by`, `branch_company_ids`, `_resolve_allowed_company_ids`, `fetch_tenant_branch_order`, `save_branch_order`, `fetch_branches`. Нужен только `branches_not_yet_left` и `factual_branch_date` из `dashboard_filters` + `models` + `sqlalchemy.exc.ProgrammingError`.

- **Почему раньше c и e:** граф показывает обратные ссылки `plan_settings → branches (_resolve_allowed_company_ids, fetch_branches)`, `manual_edit → branches (то же)`, `plan_fact → branches (fetch_branches)`, `staff_listings → branches (_resolve_allowed_company_ids, branch_order_by)`; пока `branches` не вынесен, модули c и e пришлось бы импортировать из `dashboard_service` назад.
- Импортёры снаружи: `dashboard_routes` (`fetch_branches`, `fetch_tenant_branch_order`, `save_branch_order`), `reports_finance`, `payment_methods`, `yandex_pay_daily` (`fetch_branches`, `_resolve_allowed_company_ids`), `kpi_group_admin` (`branch_order_by`), тесты `test_postgres_integration.py` (`fetch_branches`, `fetch_tenant_branch_order`, `save_branch_order` ×3), `test_dashboard_api.py` (`branch_company_ids` ×2), `test_branch_order.py`.
- Реэкспорт можно оставить на один коммит (модуль ничего не импортирует из `dashboard_service`), затем убрать.
- **Прослойка `branch_company_ids` (`except ProgrammingError … UNDEFINED_TABLE_SQLSTATE`) переносится как есть.** Её удаление — задача 08 (DS-17a); если 08 уже влита, переносится уже упрощённая функция; не смешивать эти правки в одном коммите.
- AGENTS.md: `branch_order_by()` (`:1139`) → `branches.py`.
- Тест-страховка на PostgreSQL: `test_postgres_integration.py` (порядок филиалов, `save_branch_order`) — прогнать через `TEST_DATABASE_URL` (после задачи 01 это же делает CI).

### Шаг c1 — `manual_fact_values.py` (чтение ручных фактов, НИЖЕ план/факта)

11 имён, 259 строк: `_countable_manual_months`, `_manual_row_counts_clause`, `_manual_row_counts`, `_manual_fact_values_by_staff`, `_manual_fact_rows_for_role_periods`, `_manual_fact_values_for_role_periods`, `_manual_opz_scope_keys`, `_administrator_role_periods_for_keys`, `_manual_opz_by_month`, `_manual_opz_scope_total`, `_apply_manual_opz`. Замкнуто над `dashboard_filters` + `staff_roles` + `opz_events`; нужен ли им `branches` — нет.

- Зовут их `fetch_plan_fact`, `_staff_plan_groups_for_branch`, `fetch_summary` (дельта ОПЗ), `fetch_year_over_year_facts`/`fetch_opz_year_facts` — **всё в `dashboard_service`**, поэтому модуль лежит ниже, и `dashboard_service` его импортирует.
- Импортёры снаружи: только `tests/test_dashboard_service_audit.py` (`_countable_manual_months`).
- Правило подсчёта «одно на все витрины» (`_manual_row_counts_clause` в SQL и Python-близнец `_manual_row_counts`) — AGENTS.md «Ручные факты»: **оба близнеца переезжают вместе**, в одном файле, рядом.

### Шаг c2 — `manual_fact_editor.py` (запись и редакторы, ВЫШЕ план/факта)

20 имён, 691 строка: `MANUAL_DAY_FORMAT`, `_parse_manual_day`, `_not_mirror_row_clause`, `_stored_manual_facts`, `_manual_month_values`, `current_month_administrator_keys`, `manual_fact_entry_keys`, `_attach_manual_fact_authors`, `_fetch_manual_facts`, `fetch_manual_review_facts`, `_admin_opz_current_values`, `_countable_manual_opz_keys`, `fetch_manual_opz_facts`, `MANUAL_FACT_CONFLICT_DETAIL`, `ManualFactConflict`, `ManualFactRowNotOpen`, `_stored_manual_value`, `_parse_manual_value`, `_write_manual_facts`, `save_manual_facts`.

- **Он зависит от остатка `dashboard_service`**: через замыкание тянутся `_admin_opz_by_staff_for_period`, `_branch_staff_role_context`, `_admin_event_context`/`_admin_event_assignments`, `_resolve_plan_period`, `_plan_metric_components_by_staff`, `_staff_metric_values_from_input`, `MAX_INPUT_VALUE`, `STAFF_INPUT_FIELDS`, `BRANCH_SETTING_FIELDS`, `_derive_metric_values`, `_round_half_up_int`, `_fetch_company_staff` и др. (19 имён, 569 строк). Поэтому **редактор лежит выше**, и он **не может быть реэкспортирован из `dashboard_service`** (цикл: редактор импортирует `dashboard_service`, а тот — редактор). Проверено: ни одна функция `dashboard_service` вне этого набора не ссылается на его имена (скрипт «кто использует»: пусто), так что реэкспорт и не нужен — **репойнтим всех импортёров в том же коммите**.
- Импортёры: `dashboard_routes.py` (`fetch_manual_review_facts`, `fetch_manual_opz_facts`, `save_manual_facts`, `manual_fact_entry_keys`, `ManualFactConflict`, `ManualFactRowNotOpen`, `MANUAL_FACT_CONFLICT_DETAIL`), `auth_routes.py:73` (`manual_fact_entry_keys`), `yandex_pay_daily.py` (`_attach_manual_fact_authors`, `_not_mirror_row_clause`, `_parse_manual_day`, `current_month_administrator_keys`), `payment_methods.py` (`_attach_manual_fact_authors`, `_not_mirror_row_clause`), тесты `test_dashboard_api.py` (`manual_fact_entry_keys` ×6, `fetch_manual_review_facts` ×2, `save_manual_facts` ×2), `test_dashboard_service_audit.py` (3 + `ManualFactRowNotOpen`), `test_dashboard_service_w1.py`, `test_portal_mirror_staff.py`.
- **Патчи, которые переезжают:** `monkeypatch.setattr(dashboard_service, '_stored_manual_facts', …)` в `tests/test_dashboard_api.py:9652` (`stored_then_concurrent_write`) и `:9707` (`stored_then_concurrent_insert`) → патчить `manual_fact_editor._stored_manual_facts`: `_write_manual_facts` берёт имя из своего модуля. Оба — тесты оптимистичной блокировки (гонка между чтением и записью): патч старого адреса не вызвал бы гонку, и тест, проверяющий **409**, получил бы **200** — то есть «пройдёт навыворот», упадёт громко, но при внимательном чтении подсказки ошибки легко принять за регрессию.
- Кэш `db.info['current_month_administrator_keys']` переезжает; `_drop_role_period_caches` (staff_roles) продолжает чистить его по строке (см. шаг a).
- AGENTS.md: оставляет верными все упоминания без файла (`_write_manual_facts`, `_stored_manual_facts`, `_fetch_manual_facts`, `_countable_manual_opz_keys`).

### Шаг e1 — `plan_values.py` (чистые правила плана, НИЖЕ `_plan_metric_components_by_staff`)

13 имён, 240 строк: `MAX_INPUT_VALUE`, `BRANCH_SETTING_FIELDS`, `PERCENT_SETTING_FIELDS`, `STAFF_INPUT_FIELDS`, `_parse_setting_number`, `_plan_staff_category`, `_setting_has_values`, `_setting_display_value`, `_staff_metric_values_from_input`, `_branch_metric_values_from_staff`, `_metric_preview`, `_calculate_plan_settings_metrics`, `_normalize_plan_settings_payload`. Нужны только `plan_fact_payload` (`derive_metric_values`, `round_*`, `round_optional` — **поэтому зависимость от 18**) и `plan_config`.

- Почему отдельно от `plan_settings`: чистую часть зовут два слоя ниже сохранения — `_plan_metric_components_by_staff` (`:5343`, слой «компоненты факта/плана», использует `_staff_metric_values_from_input` и константы полей) и `_plan_rules_for_branch` (`:5313`, использует `_setting_display_value`). Лежи они в `plan_settings`, `dashboard_service` и `plan_settings` импортировали бы друг друга.
- **Дополнительная польза** (но не цель шага): функции чистые, и именно их DS-19 просит покрыть табличными тестами (`_parse_setting_number`, `_normalize_plan_settings_payload`: `1e9+1`, `nan`, `True`, `''`, `-1`, `'12,5'`) — это задача 15/23; здесь только публикуются имена, пригодные для юнит-теста.
- `MAX_INPUT_VALUE` (1e9; AGENTS.md «Потолок набранных чисел») лежит в этом модуле: его читают `_parse_setting_number`, ручные факты (`_parse_manual_value` в редакторе) и `payment_methods.MAX_AMOUNT`. Импортёры: `payment_methods.py`, `tests/test_dashboard_input_ceiling.py` (2) — репойнт; правка AGENTS.md `:530` (файл → `plan_values.py`).
- Импортёры снаружи: только перечисленные; в `dashboard_service` имена импортируются явно (реэкспорт здесь допустим: `plan_values` не импортирует `dashboard_service`).
- **Порядок c2 → e1:** `manual_fact_editor` (c2) к моменту своего переноса берёт `MAX_INPUT_VALUE` ещё из `dashboard_service` (`_parse_manual_value`; проверено AST-замыканием: из остатка редактору нужны ровно `MAX_INPUT_VALUE`, `_admin_opz_by_staff_for_period` и `_resolve_plan_period`, остальное уже в нижних модулях). В коммите e1 этот импорт в `manual_fact_editor` перевести на `plan_values` — иначе цикл не возникнет, но остаётся ссылка на реэкспорт.

### Шаг e2 — `plan_settings.py` (чтение, превью и запись плана; ВЫШЕ план/факта)

8 имён, 639 строк: `_payload_branch_setting`, `_payload_staff_input`, `_plan_settings_snapshot`, `fetch_plan_settings`, `PLAN_SETTINGS_CONFLICT_DETAIL`, `PLAN_SETTINGS_LOCK_NAMESPACE`, `PlanSettingsConflict`, `save_plan_settings` (404 строки; **разбор самой `save_plan_settings` на части — задача 22, не здесь**). Как и редактор, лежит выше остатка (нужны `fetch_staff`, `_staff_positions_for_period`, `_group_plan_pcts`, `level_key`, `_staff_label_categories`, `PLAN_SETTINGS_SOURCE`, `branches`) и **не реэкспортируется** (тот же цикл).

- Импортёры: `dashboard_routes.py` (`save_plan_settings`, `fetch_plan_settings`, `PlanSettingsConflict`, `PLAN_SETTINGS_CONFLICT_DETAIL`), тесты `test_dashboard_service_audit.py` (`save_plan_settings` ×2, `PlanSettingsConflict` ×2, `PLAN_SETTINGS_CONFLICT_DETAIL` ×2), `test_kpi_group_plan.py`, `test_dashboard_api.py` (`save_plan_settings` ×5, `fetch_plan_settings` ×2), `test_dashboard_service_w1.py` (×2), `test_portal_mirror_staff.py`.
- Блокировка `pg_advisory_xact_lock(PLAN_SETTINGS_LOCK_NAMESPACE, год*12+месяц)` и порядок «снимок после замка» — не трогать (AGENTS.md «Сохранение плана»). `PLAN_SETTINGS_LOCK_NAMESPACE` и `KPI_GROUPS_LOCK_NAMESPACE` — две соседние константы разных модулей, значения 7301/7302 не менять.
- Тест-страховка PostgreSQL: advisory-замок исполняется только на PG (`test_postgres_integration.py`); после задачи 06 он в CI.

### Шаг rename — `company_ids` → `allowed_company_ids` (часть DS-18, этап 1)

Аудит назвал «6 функций»; **по коду правило другое, и 6 — неточно**. Различие осмысленное: `allowed_company_ids: Optional[list[int]]` — *область запроса*, `None` = без ограничений; `company_ids: list[int]` — *уже разрешённый конкретный список*. Переименовать нужно только там, где `company_ids` объявлен как **`Optional`** (то есть несёт семантику «область», называясь иначе) — восемь функций:

- `_service_revenue_union` (`dashboard_filters`), `_direct_payment_filters` (`dashboard_filters`),
- `_completed_visit_counts` (`:1408`), `_average_check_block` (`:1450`), `_client_recency_metrics` (`:2151`), `_extra_service_revenue_by_staff` (`:3301`, аннотация `list[int] | None`),
- `_first_visit_join` (`opz_events`, `:1667`), `_first_visit_count` (`opz_events`, `:3708`).

Остальные `company_ids: list[int]` (`_opz_split_metrics`, `_scope_opz_events`, `_manual_opz_*`, `_resolve_plan_period`, `_admin_staff_ids_by_company`, `_plan_settings_snapshot`, `_stored_manual_facts`, `_countable_manual_opz_keys`, `fetch_reporting_windows`, `fetch_revenue_by_account_type` …) **не трогать**: имя `company_ids` для готового списка — верное, а переименование стёрло бы различие, на котором держится правило.

Вызовы по ключевому имени `company_ids=`: только `_average_check_block` — `reports_finance.py:93`, `dashboard_service.py:2303, :2312` (остальные вызовы позиционные: AST-проверка; тесты вызывают `_extra_service_revenue_by_staff` позиционно — `test_kpi_group_facts.py:118`, `test_dashboard_service_audit.py:179`; патч `unavailable(*args, **kwargs)` не зависит от имён). В AGENTS.md добавить одну строку к разделу про мультивыбор (API): «`allowed_company_ids` — `Optional`-область запроса, `None` = без ограничения; `company_ids` — уже разрешённый список».

## Что сделать

Один PR на шаг (или стопка из 9 коммитов в одной ветке — порядок обязателен): **pre → a → b → d → c1 → c2 → e1 → e2 → rename**. После **каждого**: `ruff check .`, полный `pytest`, золотой прогон (старый сервер `:8020`, новый из worktree `:8021`, перезапуск uvicorn перед прогоном, `--out` в файлы и разбор расхождений). Для шагов с PostgreSQL-кодом (d, e2, a) — ещё `test_postgres_integration.py` (`TEST_DATABASE_URL=…/yclients_pg_test`).

Для каждого шага один и тот же механизм:
1. создать модуль с `from __future__ import annotations`; перенести определения дословно, в прежнем порядке; импорты добить по `ruff` (`F821`/`F401`);
2. в `dashboard_service` добавить явный `from <модуль> import (...)` — нужных ему имён (не реэкспорт для внешних, **кроме** шагов, где модуль **не** импортирует `dashboard_service` — pre, a, b, d, c1, e1; там внешних импортёров ≤ 3–6, их репойнтят сразу);
3. репойнт внешних импортёров из списка шага; публикация (без `_`) имён, пересекающих границу модуля;
4. перенос патчей тестов (`OPZ_SURVIVOR_ID_LIMIT` → b; `_stored_manual_facts` → c2);
5. AGENTS.md: строка в «Структуре» про новый модуль; пометки с файлом (`:530`, `:979`, `:1139`);
6. `python -c "import <модуль>; import dashboard_service"` в чистом процессе — цикл упадёт сразу.

### Что остаётся в `dashboard_service.py` и почему дальше — этап 2

После всех шагов (с 17 и 18): 8 661 строка определений − 4 010 перенесённых ≈ **4 650 строк определений, ≈ 5 000 строк файла** вместе с импортами и пустыми строками (аудит оценивал ≈ 4 500). Остаётся: Обзор (`fetch_summary`, блоки клиентов, средний чек, выручка), сравнение по годам, топ услуг и ряды, `_opz_split_*` и `fetch_opz_year_facts`, раздача администраторам (`_admin_event_*`, `_administrator_service_scope`, покрытие графиков, факты администратора), компоненты факта/плана, контекст сотрудников и сегменты ОПЗ, `_staff_plan_groups_for_branch`, списки и уровни сотрудников, `fetch_plan_fact`, блок «Обзор + разбивка по записям» с патчами `yclients_analytics`.

Дальше резать нельзя без **объекта области запроса** (S2-06): оставшиеся слои — взаимно зависимые (обзор ↔ ОПЗ ↔ администратор ↔ план/факт через `_resolve_plan_period`, `_staff_opz_window_facts`, `_administrator_service_scope`), и разнести их «переносом» нельзя — придётся менять сигнатуры пяти аргументов, протянутых через ≈ 40 функций.

Патчи `dashboard_service.yclients_analytics.fetch_record_stats` (13 мест в 6 тестовых файлах) остаются валидными, пока `_local_appointments_breakdown` и `_fetch_appointments_breakdown` (кластер «разбивка записей», `:340–:531`) лежат в `dashboard_service`; переедут они — патчить надо `yclients_analytics.fetch_record_stats` прямо.

## Тесты (сначала)

Новая страховка (коммиты помечены):

- **(a) `test_saving_a_plan_refreshes_the_roles_the_same_session_already_read`** — в одной сессии: прочитать `fetch_plan_fact`/роль администратора, сохранить план, сменив категорию сотрудника (`save_plan_settings`), прочитать снова; результат отражает новую категорию. Ловит порчу связи `_drop_role_period_caches` ↔ строковые ключи чужих кэшей (`staff_opz_segments`, `current_month_administrator_keys`) при разносе по модулям. Проверка на уровне поведения, не ключей `db.info`.
- **(b)** существующие `test_opz_events_prefilter.py` (сужение префильтра, кэш `_DayShift`, лимит id) + `test_opz_split.py`; после переноса патч идёт на `opz_events.OPZ_SURVIVOR_ID_LIMIT` — тест обязан **по-прежнему упасть**, если убрать сужение (проверить мутацией: временно поднять `OPZ_SURVIVOR_ID_LIMIT` в `opz_events` и убедиться, что тест реагирует).
- **(c2)** `test_manual_fact_save_racing_a_concurrent_write_is_a_conflict` (`:9621`) и `test_manual_fact_conflict_on_insert_undoes_the_delete_of_the_same_batch` (`:9684`) — после смены цели патча должны вернуть **409**, а не 200 (убедиться на мутации: патч на `dashboard_service` даёт 200 — то есть тест не «вхолостую»).
- **(d)** `test_branch_order.py`, `test_dashboard_branches_respects_portal_allowlist` (`:7102`), `test_dashboard_branch_scope_applies_to_plan_settings_write` (`:7126`) и четыре теста прослойки `branch_company_ids` (`:7203, :7241, :7277, :7301`). Последние **не патчат имена модулей**: одни роняют таблицу `portal_branches` (`DROP TABLE`), другие подменяют `async_session.execute`, а вызывают `dashboard_service.branch_company_ids(...)` — после переноса это обращение идёт через реэкспорт или `branches.branch_company_ids`, поведение то же. Если задача 08 уже удалила прослойку, этих четырёх тестов нет.
- **(rename)** ruff и `pytest` — достаточно (позиционные вызовы переименование не замечают, ключевые — три места).
- **Золотой прогон** после каждого шага — основной рубеж для Обзора, План/факта и отчётов. Слепые зоны: роли и скрытие денег, POST (запись плана и ручных фактов), блоки сравнения; их держат эндпоинт-тесты (`test_dashboard_api.py`, `test_manual_daily_editor.py`, `test_yandex_pay_daily.py`, `test_payment_methods.py`, `test_administrator_*`, `test_fired_staff_history.py`).
- `pytest --collect-only -q | tail -1`: число тестов растёт только на новые.

## Подводные камни

- **Реэкспорт не доставляет патчи.** Любой `monkeypatch.setattr(dashboard_service, '<перенесённое имя>', …)` после переноса молча меняет только ссылку-реэкспорт. Сегодня их четыре семейства: `factual_now` (решено задачей 16), `OPZ_SURVIVOR_ID_LIMIT` (шаг b), `_stored_manual_facts` (шаг c2), `_extra_service_revenue_by_staff` (остаётся: `fetch_plan_fact` и функция остаются вместе) — плюс `yclients_analytics` (остаётся). Прежде чем переносить имя, `grep -rn "setattr(.*<имя>" tests`.
- **Циклы.** Нижние модули (`dashboard_filters`, `plan_fact_payload`, `staff_roles`, `opz_events`, `branches`, `manual_fact_values`, `plan_values`) не импортируют `dashboard_service`. Верхние (`manual_fact_editor`, `plan_settings`) импортируют его и потому **не реэкспортируются из него**. Нарушил — `ImportError: cannot import name … (most likely due to a circular import)` при первом импорте.
- **Порядок строго такой.** d до c и e (граф: прямые ссылки вперёд на `branches`); pre до a (`_month_window`); b до c1 (`_manual_opz_by_month` и соседи читают `OpzEvent`/`_opz_events`-кэш); e1 после 18 (`plan_fact_payload`).
- **Кэши `db.info` (AGENTS.md «Кэши запроса»)**: переезжают вместе с владельцем (`opz_events`, `administrator_role_periods`, `staff_role_periods`, `company_timezone_names`, `current_month_administrator_keys`); ключи — строки, не менять. Тесты, пишущие факты и затем читающие витрину в той же сессии, обязаны вызвать `db.info.clear()` (как `test_kpi_group_facts.py:47`) — перенос этого не меняет.
- **AGENTS.md.** Упоминаний `dashboard_service.py` с файлом три плюс два из задачи 17: `:530` (`MAX_INPUT_VALUE` → `plan_values.py`), `:979` (`_period_relevant_staff_clause` → `staff_roles.py`), `:1139` (`branch_order_by()` → `branches.py`). Упоминаний функций **без** файла ≈ 50 (`_opz_events`, `_first_visit_join`, `_manual_row_counts_clause`, `_admin_staff_ids_by_company`, `_write_manual_facts`…): остаются верными, пока имя то же — поэтому **публикуя имя без `_`, поправить и его в AGENTS.md** (`grep -nE '_admin_staff_ids_by_company|_administrator_role_periods_by_company|_period_relevant_staff_clause|_first_visit_join|_first_visit_count|_countable_manual_months|_manual_row_counts|_parse_manual_day|_attach_manual_fact_authors|_resolve_allowed_company_ids' AGENTS.md`).
- **Не публиковать лишнее.** Имя теряет `_` только если его импортирует другой модуль (RP-7). Остальное остаётся приватным.
- **`from __future__ import annotations`** в каждом новом модуле (аннотации ссылаются на классы ниже по тексту: `OpzEvent`, `RolePeriods`, `AdministratorServiceScope`).
- **SQLite vs PostgreSQL.** Ничего не меняется в SQL; но `_postgres_administrator_schedule_condition` и ветка PG в `_administrator_service_scope` остаются в `dashboard_service` (кластер N) — не трогать; их покрывает задача 06.
- **Правило «одна раздача»** (AGENTS.md «Доп. услуги администратора», «ОПЗ»): `_admin_event_assignments` и всё, что от него зависит (записи, ОПЗ, допы администратора), **не выносится** в этих шагах — вторая реализация раздачи запрещена, а вынос без `Scope` потребует переписать сигнатуры.
- **Не смешивать с задачами 21–25.** Они меняют тела функций; этот PR — только места. Если в процессе хочется «заодно» поправить, это отдельный коммит.

## Готово, когда

- [ ] Все семь модулей существуют; `python -c "import dashboard_service, staff_roles, opz_events, branches, manual_fact_values, manual_fact_editor, plan_values, plan_settings"` проходит в чистом процессе; нижние модули не импортируют `dashboard_service`.
- [ ] `wc -l dashboard_service.py` ≈ 5 000 (≤ 5 200).
- [ ] `grep -rn "setattr(dashboard_service, 'OPZ_SURVIVOR_ID_LIMIT'\|setattr(dashboard_service, '_stored_manual_facts'" tests` — пусто.
- [ ] `ruff check .`, `pytest` (и `test_postgres_integration.py` на `yclients_pg_test`) зелёные после каждого шага; золотой прогон — без расхождений (или классифицированные «движение по времени»).
- [ ] `grep -n "company_ids" ` в сигнатурах восьми функций шага rename — отсутствует; keyword-вызовы `company_ids=` для `_average_check_block` исчезли (3 места).
- [ ] AGENTS.md: 7 строк в «Структуре» (по модулю), три правки с файлом, переименованные публичные имена; строка про `allowed_company_ids` vs `company_ids`.

## Не делать

- Не выносить **верхние слои** (Обзор, `fetch_plan_fact`, ОПЗ-сплит, раздачу администраторам, контекст сотрудников) — это этап 2 после `Scope` (S2-06). Любой «лёгкий» вынос одного из них порождает обратные ссылки (см. граф) и пересылку по пять аргументов.
- Не вводить объект `Scope`, DI-контейнер, базовый класс «репозиторий» или фабрику сессий.
- Не оставлять реэкспорты «на всякий случай»: после репойнта они — мёртвый код, прячущий неверные патчи тестов.
- Не склеивать `manual_fact_values` и `manual_fact_editor` в один модуль: чтение лежит **под** `fetch_plan_fact`, запись — **над** ним; один файл создал бы цикл.
- Не переименовывать `company_ids` в функциях с неопциональным списком (`_opz_split_metrics`, `_scope_opz_events`, `fetch_reporting_windows`…): теряется различие «область» / «разрешённый список».
- Не удалять `branch_company_ids`-прослойку и `_service_display_category` в этом PR (задача 08) и не оптимизировать `save_plan_settings` (задача 22).
- Не переносить `_coerce_time` и часовые помощники в модуль ОПЗ: их используют `yandex_pay_daily` и `reports_operations`.
