# 22. `save_plan_settings` по частям

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | M | средний | — | DS-7 |

## Проблема

`save_plan_settings` (`dashboard_service.py:7564`, 404 строки) — единственное место, где живут правила сохранения плана месяца: «побеждает последний», перенос чужих (старых) строк `PlanMetric`, проценты архивных групп, перенос строк уволенных. Это одна линейная функция с девятью фазами; чистая часть (что считать правкой) переплетена с запросами и вставками, а `PlanMetric(...)` строится в трёх местах с мелкими различиями. Правила проверяются только сохранением «целиком» через БД. Правка любого правила требует держать в голове все фазы, а ошибка здесь не падает: она молча теряет или удваивает плановую строку месяца, который владелец уже сдал.

Фазы (по порядку выполнения):

1. разбор и проверка тела (`_normalize_plan_settings_payload`, уже вынесен), `_drop_role_period_caches` №1;
2. проверка филиалов: скоуп, существование, активность и тенант групп KPI, окно отчётности (филиал ушёл до месяца → `ValueError`);
3. advisory-lock `7301` (PostgreSQL) и чтение снимка `_plan_settings_snapshot`;
4. **чистая** часть: `fired_by_staff`, `edited_staff_keys`, `edited_branch_ids` (два вложенных замыкания `submitted_group_pcts`, `saved_active_group_pcts` и `branch_row_has_values`), перенос строк уволенных в `normalized_staff`;
5. проверка сотрудников периода (`_period_relevant_staff_clause`, категория);
6. чтение `PlanMetric` чужих источников в список словарей **до** удаления;
7. `now = factual_now()` и четыре `DELETE`;
8. вставки: настройки филиала и групп, `PlanStaffInput`, затем `PlanMetric` — ветвь филиала, ветвь сотрудников, перенос чужих строк;
9. `flush` (`IntegrityError` → `PlanSettingsConflict`), аудит, `commit`, `_drop_role_period_caches` №2, `fetch_plan_settings`.

## Контекст

Перенос чужих строк `PlanMetric` — **живой**, не мёртвый код. Локальная копия прода (`select source, staff_id is null, count(*) from plan_metrics group by 1,2`): `dashboard_plan_settings` — 2862 строки сотрудников и 442 строки филиалов; `google_sheet` — 721 строка сотрудников и `google_sheet:staff_sum` — 128 строк филиалов (всего 849 чужих). Не «исправлять» условие `source != PLAN_SETTINGS_SOURCE`. Ложное срабатывание аудита «google_sheet-планы мёртвые» уже зафиксировано в README, раздел «Что сознательно НЕ долг».

`RETIRED_GROUP_PCT_FIELDS` живёт в `dashboard_payloads.py` (до задачи 28 — `dashboard_routes.py`) (422 на старые поля `wax_pct` и др.), а не в `dashboard_service.py`; удаляется по сроку (S2-16, после 2027-03-06) — к этой задаче отношения не имеет.

## Где

- `save_plan_settings` (`dashboard_service.py:7564`–`:7968`).
- `_plan_settings_snapshot` (`:7172`) — чтение снимка, не менять.
- `_calculate_plan_settings_metrics` (`:7351`), `_setting_has_values` (`:7111`), `_plan_staff_category` (`:7106`) — уже отдельные, не трогать.
- Вызывающие: `dashboard_routes.py` (`/dashboard/plan/settings`), тесты `tests/test_dashboard_api.py` (11743, 11891, 11956, 15552, 15608 — прямые вызовы), `tests/test_kpi_group_plan.py` (`_save`), `tests/test_dashboard_service_w1.py:184`, `tests/test_dashboard_service_audit.py:118,138,154` (последний патчит `dashboard_routes.save_plan_settings`), `tests/test_portal_mirror_staff.py:188`.

## Что сделать

Порядок коммитов: (1) тест-матрица, зелёная на `44b924a`; (2) `_detect_plan_edits` + `_fired_staff_carry_over`; (3) `_generated_plan_rows` и единый цикл вставки. После каждого — тест-матрица, `tests/test_dashboard_api.py`, `tests/test_kpi_group_plan.py`.

1. `_detect_plan_edits(normalized_branches, normalized_staff, *, saved_branch_settings, saved_staff_inputs, saved_group_settings, replace_existing_plan, branch_ids) -> tuple[set[int], set[tuple[int, int]]]` — **чистая синхронная** функция: три вложенные функции (`submitted_group_pcts`, `saved_active_group_pcts`, `branch_row_has_values`) становятся модульными приватными, `edited_staff_keys`/`edited_branch_ids` считаются в прежнем порядке (сначала сотрудники; затем `edited_branch_ids.update(company for company, _ in edited_staff_keys)`; затем `replace_existing_plan` расширяет оба набора). `branch_row_has_values` и `submitted_group_pcts` нужны ещё циклу вставки — поэтому модульные.
2. `_fired_staff_carry_over(saved_staff_inputs, fired_by_staff, submitted_keys) -> list[dict]` — строки уволенных сотрудников, которых нет в теле запроса, в форме `normalized_staff` (company_id, staff_id, staff_category + `STAFF_INPUT_FIELDS`). Вызывается **только** когда не `replace_existing_plan`: `normalized_staff.extend(_fired_staff_carry_over(...))`. `submitted_keys` считается до расширения, и расширение происходит **после** `_detect_plan_edits` (перенесённые строки правками не считаются).
3. `_generated_plan_rows(*, normalized_branches, normalized_staff, all_groups, group_by_id, saved_group_settings, legacy_plan_values, edited_branch_ids, edited_staff_keys, replace_existing_plan, now) -> list[dict]` — возвращает словари полей `PlanMetric` (без `period_start`/`period_end`): сначала ветвь филиала, затем ветвь сотрудников, затем перенос чужих; внутри хранит `generated_metric_keys`. Это чистая функция над результатом `_calculate_plan_settings_metrics`; вызывается после вставок настроек (как сейчас).
4. Один цикл в конце: `for row in rows: db.add(PlanMetric(period_start=period_start, period_end=period_end, **row))`. Для сгенерированных строк `source=PLAN_SETTINGS_SOURCE`, `updated_at=now`; для перенесённых — их собственные `source` и `updated_at` (как сейчас).
5. В `save_plan_settings` остаются: разбор, проверки, блокировка, чтение, `_detect_plan_edits`, проверка сотрудников, чтение чужих строк, удаления, вставки настроек/`PlanStaffInput`, `db.add` строк `PlanMetric`, `flush`/аудит/`commit`. Цель — ≈200 строк вместо 404 и ни одного замыкания.

**Что обязано остаться на месте (порядок и значения):**

- `_drop_role_period_caches(db)` — **оба** вызова (до проверок: категории сотрудников берутся из плана, прежний кэш устарел; после `commit`: то, что сама запись разрешила между вызовами, тоже устарело).
- `pg_advisory_xact_lock(7301, год*12+месяц)` — только на PostgreSQL, **до** чтения снимка (`_plan_settings_snapshot`): второй сохраняющий должен планировать по тому, что записал первый.
- Чтение чужих `PlanMetric` в список словарей — **до** `DELETE` (после удаления ORM-объекты истекли бы).
- Порядок «удалить, затем вставить»; удаление `PlanBranchGroupSetting` — только для активных групп, перечисленных в `group_pcts` строки (`active_group_ids & set(row['group_pcts'])`): проценты архивных групп и групп, которых редактор не показывал, остаются. Ключ отсутствует = «не трогать», явный `null` = очистка.
- Единственный `now = factual_now()` до удалений и **одно и то же** значение во всех `updated_at` (оно участвует в «побеждает новейший» для категории администратор/барбер).
- `generation_catalog` строится по **всем** группам тенанта, архивным тоже: так возврат группы из архива находит план филиала; чтения показывают только активные.
- Добавление `PlanMetric` в порядке «филиал → сотрудники → чужие»: от этого зависят автоинкрементные `id` (тесты сравнивают наборы, но дамп с `id` сравнивать нельзя — см. Тесты).

## Тесты (сначала)

`tests/test_plan_settings_matrix.py` — **до** правок, зелёный на `44b924a`. Один параметризованный тест-таблица, вызывающий `save_plan_settings` напрямую (как `tests/test_kpi_group_plan.py:_save`) на SQLite и сравнивающий дамп **всех строк** четырёх таблиц: `PlanMetric`, `PlanStaffInput`, `PlanBranchSetting`, `PlanBranchGroupSetting`. Дамп — список кортежей по всем колонкам **кроме `id`**, отсортированный; `updated_at` проверять только равенством `now` внутри одного сохранения (заморозить часы: сегодня `monkeypatch.setattr(dashboard_service, 'factual_now', …)`, после задачи 16 — единая точка патча; не вписывать литералы дат в ожидания, брать из той же константы). Эталон — таблицы строк в самом тесте (ручные, а не снимок: набор небольшой и читаемый), причём каждое число выводится из входа (проценты × клиенты), а не «магическое».

Сценарии (мир: две точки, барбер, администратор, уволенный барбер с планом, две KPI-группы одна из которых архивная; помощники — `tests/test_kpi_group_plan.py` `_seed`, `_branch`, `_staff_row`, `tests/kpi_helpers.py`):

1. новый месяц: всё записано, чужих строк нет;
2. повторное сохранение того же без изменений — дамп **идентичен** прежнему (включая то, что сгенерированные строки не переписаны с другим `source`);
3. правка одного сотрудника: правки считаются только у него и его филиала; чужие строки других сотрудников сохранены;
4. `replace_existing_plan=True`: чужие строки (`source` не `PLAN_SETTINGS_SOURCE`) не переносятся, перенос уволенных не делается;
5. чужие строки (источники `google_sheet` и `google_sheet:staff_sum`, один из ключей на сотрудника, один на филиал): отредактированный сотрудник/филиал — их строки заменены сгенерированными (`tests/test_dashboard_api.py:11920` `test_plan_settings_edit_replaces_derived_legacy_metrics` уже это держит одной веткой); нетронутые — сохранены дословно, с их `updated_at`;
6. процент архивной группы сохранён; процент группы, ключа которой не было в `group_pcts` («устаревшая вкладка»), сохранён; явный `null` очищает; план архивной группы генерируется;
7. уволенный сотрудник с планом: строка `PlanStaffInput` и его `PlanMetric` перенесены в новый снимок без правок; при `replace_existing_plan` — нет; зеркальная строка портала (`PORTAL_MIRROR_POSITIONS`) считается «не уволенной» и не переносится.

Что ловит: потерю или удвоение строк `PlanMetric`, смену `source`/`updated_at`, неверное определение «правка», утерю процентов архивных групп. Существующие тесты (`test_dashboard_api.py` 11576–11990 и 15599, `test_kpi_group_plan.py` целиком, `test_portal_mirror_staff.py:188`, `test_fired_staff_history.py`) остаются зелёными без правок.

Дополнительно **юнит-тесты на чистые функции** (без БД, на словарях): `_detect_plan_edits` — таблица «сохранённое × присланное → правка?» (пустая новая строка — не правка; изменилась категория — правка; изменилось значение — правка; `replace_existing_plan` — все правки; группа, которой не было в `group_pcts`, — не правка); `_fired_staff_carry_over` — уволенный без строки в теле переносится, присланный — нет, зеркальный — нет.

## Подводные камни

- **AGENTS «Сохранение плана»**: «удалить всё и вставить» без блокировки по строкам, последнее сохранение побеждает; одновременные сохранения одного месяца — очередь по `pg_advisory_xact_lock(7301, …)`; `IntegrityError` → `PlanSettingsConflict` → 409 с английским `detail`, который SPA не печатает. Тест блокировки живёт только на PostgreSQL (`TEST_DATABASE_URL`, задача 06); SQLite ветку блокировки пропускает — поэтому порядок «блокировка → снимок» можно сломать молча: комментарий оставить, а в ревью смотреть глазами.
- **Аудит `plan_settings.updated`** кладётся **до** `commit` в той же транзакции и несёт `edited_company_ids`, `edited_staff`, `replaced_existing_plan`: значения берутся из результата `_detect_plan_edits` (после `replace_existing_plan`) — не пересчитывать.
- **Перенос уволенных.** Работает только при `not replace_existing_plan`; проверка сотрудников периода (`_period_relevant_staff_clause`) идёт **после** добавления перенесённых строк и **по** ним тоже — это правило «уволенный остаётся в месяцах, где работал». Если поменять порядок, месяц нельзя будет пересохранить (AGENTS «Уволенные сотрудники остаются…»; зеркальный уволенный — исключение, чтобы проверка его не отбила).
- **План ОПЗ администратора** выводится внутри `_calculate_plan_settings_metrics` (клиенты × `opz_pct` филиала) — не менять; чужая строка плана ОПЗ администратора сохраняется при пересохранении (`test_resaving_keeps_a_legacy_administrator_opz_plan_instead_of_adding_a_second_one`).
- **Группы KPI:** «Нет %, нет плана» — группа без процента не получает ключа плана ни у барбера, ни у филиала; план допов выводится при чтении, хранимое `extra_services_qty`/`_pct` не читается. Генерацию не менять.
- **`PlanMetric` из `legacy_plan_values`** уже содержит `source` и `updated_at`; при превращении в строки нельзя перезаписать их значениями `now`/`PLAN_SETTINGS_SOURCE`.
- **Ключ `generated_metric_keys`** подавляет перенос чужой строки, если на тот же ключ сгенерирована своя: порядок «сначала сгенерированные, затем чужие» нельзя менять.
- Монки-патч `dashboard_routes.save_plan_settings` (`tests/test_dashboard_service_audit.py:154`) — цель в модуле роутов, сигнатуру функции не менять.
- Автоинкрементные `id` строк зависят от порядка `db.add` внутри таблицы — поэтому дамп без `id`, но порядок добавления сохранять (на PostgreSQL порядок вставки виден в `id`).
- Если задача 19 успела вынести план в отдельный модуль — все пути выше читать по определению.

## Готово, когда

- [ ] `tests/test_plan_settings_matrix.py` зелёный на `44b924a` и после каждого коммита; ожидания в нём не менялись между коммитами.
- [ ] `.venv/bin/python -m pytest tests/ -q` зелёный; `.venv/bin/ruff check .` чист.
- [ ] В `save_plan_settings` нет вложенных `def`; `PlanMetric(` в функции встречается один раз (`grep -c "PlanMetric(" ` на диапазоне функции); `save_plan_settings` ≤ 220 строк.
- [ ] PG-прогон (`TEST_DATABASE_URL=… yclients_pg_test`): `tests/test_postgres_integration.py` зелёный (в нём `fetch_plan_fact` после сохранения).
- [ ] Золотой прогон не нужен (запись, не отчёт); вместо него — сохранение месяца на локальной копии прода через UI на `:5173` до/после и сравнение выгрузки четырёх таблиц (`select … order by` без `id`) для одного месяца и пересохранения без правок (все 849 чужих строк на месте).

## Не делать

- Не менять правила (что считается правкой, когда переносятся чужие строки), не «улучшать» `replace_existing_plan`.
- Не убирать перенос чужих `PlanMetric` и не удалять `google_sheet`-строки: они живые, и план владельца держится на них.
- Не заводить класс «PlanSaver»/репозиторий/сервис; только функции.
- Не вводить `bulk_insert_mappings`/`db.add_all` ради скорости (меняется порядок и поведение при конфликте).
- Не добавлять оптимистичную блокировку по строкам плана: решение владельца — «последнее сохранение побеждает» (S2-11 про движок ручных фактов, не про план).
- Не трогать `copy_from` и `fetch_plan_settings`.
