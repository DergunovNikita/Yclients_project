# 15. Пробелы покрытия в правилах владельца

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P2 | M | низкий | 01 (часть) | DS-19, RP-4, RP-11, AU-9, SY-7 |

## Проблема

Покрытие по строкам (`pycov.json`, собранное на коммите `44b924a`) показывает функции, на которых держатся правила владельца из
AGENTS.md, но которые тесты не исполняют: смена роли администратора внутри окна, гонки дневного редактора Яндекс Пэй,
удаление учётных данных YClients, ограничения выбора филиалов по роли, разбор вводимых чисел. Такие места ломаются тихо:
цифры Обзора расходятся со строкой План/факта или 500 вместо 4xx. Все задачи ниже — **добавление тестов**, код
приложения не меняется (кроме отмеченного).

Тесты следуют политике владельца: эндпоинтные или сервисные на SQLite in-memory; никаких проверок текста UI и «магических
чисел»; в тестах называем, какую поломку каждый ловит.

## Что уже покрыто (аудит ошибался — не писать заново)

- Потерянное обновление и гонки ручных фактов: `tests/test_dashboard_api.py` (~9571 устаревшая правка → 409 с
  `MANUAL_FACT_CONFLICT_DETAIL`; ~9630-9707 подмена `_stored_manual_facts` на конкурирующую запись/вставку; ~9740-9762).
- Месячный Яндекс Пэй: `tests/test_payment_methods.py` (~685-697, ~768, ~846-890 — гонки через патч `payment_methods._stored_amounts`;
  ~1269-1296).
- Сброс отложенной записи использования отчётов на `MAX_PENDING_WRITES`: `tests/test_report_usage.py:~304`.
- Группа KPI чужого тенанта → 404: `tests/test_kpi_group_api.py:~435`; `PATCH /dashboard/services` 409 — покрыт.
- В реестре отчётов проверена только ветка «билдер не `async def`» (`tests/test_dashboard_routes_refactor.py:~80`).

## Часть A. Правила владельца в сервисе дашборда (DS-19)

Файл: `tests/test_administrator_overview.py` (стиль: сервисные вызовы `fetch_summary(..., staff_id=ADMIN_ID, period_preset='month')`,
`fetch_plan_fact`).

1. **`test_role_change_inside_the_window_keeps_overview_and_plan_fact_in_agreement`** — сотрудник с `PlanStaffInput.staff_category`
   «барбер» в месяце 1 и «администратор» в месяце 2, окно на оба месяца. Утверждения: значения
   `summary['administrator_personal']['metrics']` равны ячейкам его строки План/факта за то же окно; первые + повторные + ручная
   добавка = `opz_qty` (инвариант AGENTS.md, как `test_an_administrators_overview_opz_is_what_plan_fact_credits_to_them`); сумма
   дневного ряда ОПЗ равна расчётной части. Ловит поломку ветки `segment.records is None` (барберский месяц) в
   `_compute_staff_opz_segments` (7 из 41 строк не исполняются), `_staff_opz_window_facts` и `fetch_administrator_opz_daily`.
2. **`test_negative_manual_top_up_is_clamped_and_logged`** — вызвать `_administrator_personal_block` напрямую, подменив
   `_staff_plan_groups_for_branch` так, чтобы факт `opz_qty` строки был **меньше** расчётных событий. Проверить: добавка
   обрезана до 0.0, `block['opz_manual_qty'] == 0.0`, в логгере `yclients.dashboard` есть запись уровня WARNING (`caplog`:
   проверять логгер и уровень, **не текст**). Ловит потерю клампа (отрицательная добавка на экране) и тихое расхождение атрибуций.
3. **Табличные тесты разбора чисел** (`MAX_INPUT_VALUE = 1e9`, `dashboard_service.py:~116`):
   - `_parse_setting_number` (~7076): `None`, `''`, пробелы → `None`; `'12,5'` → 12.5; `'1 000'` → 1000.0; `'12%'` срезает знак;
     `'nan'`, `'inf'`, `'abc'` → `ValueError`; `-1` → `ValueError` (не процент); `1e9` проходит, `1e9 + 1` → `ValueError`; с `percent=True`:
     <1 или >100 → `ValueError`, иначе значение делится на 100.
   - `_parse_manual_value` (~8439): `None` и `''` → `None`; nan/inf/не число → `ValueError`; отрицательное → `ValueError`;
     > 1e9 → `ValueError`; иначе `_round_half_up_int`.
   - **Находка:** `True` проходит `_parse_setting_number` как `1.0` (`float(True)`), потому что поля тела плана — `Any`
     (`PlanSettingsBranchPayload` / `PlanSettingsStaffPayload` в `dashboard_routes.py`); `bool` отбивается только внутри `group_pcts`
     (~7519). У ручных фактов `bool` отбивает Pydantic (строгий `float`, 422). **Не фиксировать `True` в тесте до решения.**
     **Решение (рекомендуется, отдельный последний коммит задачи):** в `_parse_setting_number` первой строкой после проверки на
     `None`/`''` — `if isinstance(value, bool): raise ValueError(f'{field} must be a number')` (тот же приём, что для `group_pcts`,
     ~7519; `ValueError` сервиса роутер превращает в 400). **Изменение поведения:** тело плана с `true`/`false` в числовом поле
     даст 400 вместо молчаливых `1.0`/`0.0`; легитимный клиент (SPA) шлёт число или строку, поэтому затронуты только ручные вызовы API.
     В AGENTS.md («Потолок набранных чисел») дописать, что числа настроек плана, как и ручные факты, не принимают `bool`. Тест
     `test_plan_setting_number_rejects_bool` (табличный, на `_parse_setting_number`) пишется вместе с коммитом. Не принимать решение
     — оставить без теста на `bool`.
4. **`_coerce_time`** (`dashboard_service.py:~977`; исполняется 4 из 12 строк): `None`, `datetime`, `time`, `'HH:MM:SS'`,
   `'YYYY-MM-DDTHH:MM:SS'`, `'YYYY-MM-DD HH:MM:SS'`, суффикс микросекунд обрезается срезом `[:8]`.
5. **`_branch_timezone`** (~4032): `None` / `''` → `DEFAULT_BRANCH_TIMEZONE`; корректная зона; неизвестная (`'Not/AZone'`) →
   значение по умолчанию (сравнить с `_branch_timezone(None)`). Заметка: **некорректный** ключ (с недопустимыми символами)
   бросает `ValueError`, который не ловится — только упомянуть, не пинить.
6. **Ранний возврат `_compute_staff_opz_segments`** (`staff_id not in staff_ids` → `()`): заложить сотрудника другого филиала
   или зеркальную строку и вызвать для чужого филиала; `_staff_opz_window_facts` вернёт нули.

## Часть B. Редакторы (RP-4, часть этапа 1; RP-11 без PostgreSQL)

Измерение недостающих строк (самодельный плагин `sys.monitoring`, `/private/tmp/claude-501/s/708351201001/scratchpad/w/misscov.py`,
шесть тестовых файлов, 492 прошли) показало, что реальный пробел — **дневной** Яндекс Пэй:
- `yandex_pay_daily.py`: 470-472 (`IntegrityError` при вставке → откат + `ManualPaymentConflict`), 485-486 (`rowcount != 1` → откат +
  конфликт), 439 (непроверяемое `value == current` → `continue`), 450 (филиал ушёл от тенанта → `PaymentRowNotOpen`), валидация
  387/388/390/403/410/425. Существуют только тесты на устаревшее значение (`tests/test_yandex_pay_daily.py:~387-393`, ~423).
- `payment_methods.save_yandex_pay`: не исполняются 278, 279, 294, 300, 328; `dashboard_service._write_manual_facts`: 8493, 8494,
  8496, 8500, 8509, 8516 (мелкие ветки валидации — добавить по одному табличному тесту, если стоят дёшево).

Тесты (по образцу `tests/test_payment_methods.py:~841-890`): подменить `yandex_pay_daily._stored_for_day` (определена ~195,
вызывается ~412) так, чтобы между чтением и защищённой записью **коммитилась конкурирующая правка**:
1. **`test_daily_yandex_pay_update_race_is_409_and_writes_nothing`** — конкурент меняет сумму (UPDATE) между чтением и записью:
   ответ 409, ничего больше не записано, аудит `manual_payment.updated` не создан.
2. **`test_daily_yandex_pay_first_entry_race_is_409`** — конкурент вставляет ту же уникальную пару `(day, company, staff, method)`:
   `IntegrityError` → откат → 409, ни одна строка пакета не записана.
Ловят поломку оптимистичной блокировки (AGENTS.md, «Яндекс Пэй по сменам»: «ничего не остаётся в базе при 409»).

**Реестр отчётов (RP-11).** `_build_registry` (`dashboard_reports.py`) падает на старте при дубле id (~364), неизвестной группе
(~368) и конфликте алиасов (~370, ~373) — не покрыто. Три дешёвых теста через `dataclasses.replace` над
`REPORT_DEFINITIONS[0]`: `test_registry_rejects_duplicate_id`, `…_unknown_group`, `…_alias_clash`. Ловят опечатку, которая
иначе доехала бы до прода «пустым отчётом».

**`PATCH /dashboard/kpi-groups` → 409** (`dashboard_routes.py:~858-859`, `KpiGroupsConflict` из `IntegrityError` при `commit` в
`update_groups`, `kpi_group_admin.py:~243`): достижимо только гонкой; нужен искусственный тест — подмена
`kpi_group_admin.log_portal_audit` на бросающую `IntegrityError`; ожидаем 409 с `KPI_GROUPS_CONFLICT_DETAIL` и «ничего не
изменилось». **Ценность низкая — делать последним, можно пропустить.**

## Часть C. Авторизация (AU-9)

1. **Удаление учётных данных YClients** — `admin_delete_yclients_credentials` (`yclients_credential_routes.py:~402`, 0 из 13
   строк): `DELETE /admin/yclients-credentials/{credential_id}`, роли `CREDENTIAL_ADMIN_ROLES`, `forbid_demo`, `_load_credential`,
   аудит `yclients_credentials.deleted`, ответ `{'success': True, ...}`. Тесты:
   - `test_delete_credentials_removes_row_and_writes_audit` — запись пропала, строка `portal_audit_events` создана;
   - `test_delete_foreign_tenant_credentials_is_404`;
   - `test_platform_admin_without_tenant_header_is_400`;
   - `test_demo_user_cannot_delete_credentials` (403).
   Поломки: удаление чужого, потеря аудита, обход демо-запрета.
2. **`validate_company_ids_for_role`** (`auth_hierarchy.py:~116-148`; исполняется 10 из 18 строк) — чистая функция,
   табличный тест веток: цель `platform_admin`/`owner` с `company_ids` → 400; актор не `platform_admin` в соответствующей ветке →
   403; роль, ограниченная филиалами, без `company_ids` → 400; актор, не являющийся `platform_admin` или `owner`, выбирает
   филиалы вне своих → 403. Это защитные проверки эскалации привилегий.
3. **Онбординг: `_require_owner`** (`onboarding_routes.py:~56-58`): не-владелец получает 403 на каждом эндпоинте онбординга
   (параметризованный тест по маршрутам) и 409 после завершения (`_require_onboarding_open`).
4. **Перенос филиала при смене тенанта** (`reassign_branch_from_admin_only_tenant` / `materialize_branches`,
   `portal_tenant_ownership.py`, `data_sources.py`): филиал переходит к новому тенанту **с историей**, устаревшие связки кредов
   старого тенанта сняты, `drop_branch_group_rows` вызван (членство KPI и проценты групп филиала удалены). **Перед написанием
   проверить имена и существующие тесты** (`tests/test_auth.py`, `tests/test_portal_admin.py`): частично сценарий может уже быть.

## Часть D. Синк (SY-7)

Запрос «активное/последнее задание» написан **дважды**: синхронный `get_active_job` / `get_latest_job` (`sync_jobs.py:~235-248`,
гейт автоэнкью воркера) и инлайн в `async_get_status_payload` (~367-410, API). `async_get_status_payload`: исполняется 4 из 34 строк.
Тест `test_status_payload_and_worker_gate_pick_the_same_job`: на SQLite засеять `queued`, `running` и более старые
задания двух тенантов; убедиться, что обе реализации выбирают одну и ту же строку (активное — `status.desc(), id.asc()`,
последнее — `id.desc()`). Ловит расхождение двух копий правила выбора. **Копии не склеивать** (sync и async — разные сессии)
и параметры `enqueue_job` не возвращать.

## Подводные камни

- Часть A использует кэши `db.info` (`opz_events`, `staff_opz_segments`, `staff_role_periods`): после посева фактов и перед
  чтением витрины — `db.info.clear()` (AGENTS.md, «Кэши в `db.info`»), иначе тест прочитает прежний ответ.
- «Сегодня» окна, заканчивающегося текущим днём, плывёт (`factual_at` — это `now()`): окна в тестах брать закончившиеся
  раньше сегодня.
- Гонки через патч `_stored_for_day`: конкурирующую запись делать **отдельным коммитом на той же сессии-фабрике**, как в
  месячных тестах, а не в той же транзакции.
- Аудит-проверки сравнивают тип события и `target_id`, не тексты.
- Для PG-специфичного (advisory lock, `SKIP LOCKED`) владелец — задача 06 (PG-тесты на `TEST_DATABASE_URL`); здесь только SQLite-гонки через патч чтения. Один и тот же сценарий в обеих задачах не писать.

## Готово, когда

- [ ] Каждый пункт частей A-D — отдельный тест с именем и сценарием выше; каждый **красный** при ручной порче проверяемой
  ветки (проверить мутацией: закомментировать кламп, `rowcount`-проверку, аудит).
- [ ] `.venv/bin/python -m pytest tests/ -q` зелёный; число тестов выросло, время прогона почти не изменилось.
- [ ] Покрытие `credential delete`, `validate_company_ids_for_role`, веток отката дневного редактора >0 строк (повторить
  измерение `misscov.py`).

## Не делать

- Не фиксировать в тесте, что `True` принимается как число (возможный баг — решение лида/владельца).
- Не менять код приложения ради тестируемости (кроме подмены через `monkeypatch`).
- Не писать тесты на текст `detail`, кроме контрактных констант (см. задачу 09).
- Не склеивать sync- и async-код очереди; не возвращать параметры `enqueue_job`.
