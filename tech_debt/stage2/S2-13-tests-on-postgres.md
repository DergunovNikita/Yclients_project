# S2-13. Тесты на PostgreSQL вместо SQLite

| Объём | Риск | Источник аудита |
|---|---|---|
| S (opt-in режим + ночной прогон) / L (перевод всего набора) | низкий (opt-in) / средний (перевод) | TS (challenged), TS-8, TS-10 |

## Что предлагается
Основной движок тестов — SQLite in-memory (`tests/conftest.py`, фикстура `async_session`: `sqlite+aiosqlite:///:memory:`, схема `system` через `ATTACH`, ~35 таблиц
`create_all` на каждый тест; `PRAGMA foreign_keys` нигде не включён, то есть **внешние ключи не проверяются**). В проде — PostgreSQL 16. Предложение в три слоя, каждый можно взять отдельно:
1. **opt-in режим**: переменная окружения (например, `TEST_ASYNC_DATABASE_URL` на базу с именем на `_test`, правило защиты — задача 01), при которой `async_session` строится на PG. Около 25 строк в `conftest.py`.
2. **ночной/ручной прогон** всего набора на PG (отдельное задание CI или `scripts/check.sh --pg`), не блокирующее PR.
3. **чинить мир тестов**: хелперы заведения данных (TS-8: `add_branch`, `add_user`), чтобы строки были FK-согласованными, и убрать тесты, которые подделывают отсутствие таблицы через `DROP TABLE`.

## Зачем (что это даст)
Это не гипотеза: я прогнал спайк на копии набора (в scratchpad, репозиторий не менялся; PG — локальная `yclients_pg_test`, схемы `public`/`system` пересоздавались на каждый тест).
- **FK включены (как в проде)**: 5 файлов тестов отчётов (`test_reports_operations/clients/services/finance_goods_feedback`, `test_staff_levels`) — 106 тестов, **86 падают** одним и тем же
  местом: `INSERT INTO companies … group_id=1` нарушает `companies_group_id_fkey` — тесты заводят `Company(group_id=1)` без `Group`. В наборе 408 `Company(` в 42 файлах, 373 с `group_id`.
  Продакшен такую строку никогда бы не принял; SQLite принимает молча. Это класс ошибок, который набор не может поймать в принципе.
- **FK выключены (`session_replication_role=replica`, чтобы увидеть остальное)**: весь набор (1522 теста без `test_postgres_integration.py`): **25 упали, 1497 прошли**. Причины:
  дубль ключей — тесты кладут строки с явными `id` (`groups_pkey`, `portal_accounts_pkey`, 409 «Email already registered»), а PG-последовательность не знает про них (в SQLite автоинкремент
  считает `max+1`), — 15 в `test_auth.py`, 6 в `test_kpi_group_api.py`, 2 в `test_portal_admin.py`; и 2 теста, подделывающих отсутствие таблицы `DROP TABLE portal_branches`.
  То есть доля расхождений с реальной БД ≈ 1,6 % при выключенных ключах и подавляющее большинство тестов — при включённых.
- **Время**: те же 1522 теста — 325 с против 144 с на SQLite (в спайке схема пересоздавалась на каждый тест; `TRUNCATE` вместо пересоздания даст заметно меньше, но не 144).

## Почему может быть не нужно
- Набор зелёный и быстрый; 13 тестов `test_postgres_integration.py` уже ловят PG-специфику (блокировки, `SKIP LOCKED`, типы). Бизнес-логика проверена на SQLite достаточно — продовых ошибок «из-за SQLite»,
  пойманных на проде, в аудите не нашлось (но и обратного доказательства нет).
- Перевод на PG удвоит время и сделает локальный запуск зависимым от установленной базы; политика владельца — «тесты на тестовой БД SQLite in-memory, PG только через `TEST_DATABASE_URL`».
- Включение FK потребует переписать сотни заведений данных (`Group(id=1…` — 306 раз, `Company(id=1…` — ~300, `PortalUser(` — 69); это самый дорогой кусок, а выигрыш — «тесты ближе к проду», не новая функциональность.
- Диалектные различия идут в обе стороны: часть кода (`_postgres_administrator_schedule_condition`, `peak_load` PG-ветка, advisory locks) на SQLite не работает вообще и уже покрывается отдельно (задача 06).

## Цена и риски
- Слой 1: S. Требует задачу 14 (общая фикстура клиента: 244 копии `override_db`) — иначе «ключ» режима придётся ставить в нескольких местах; и 01 (защита от дропа чужой базы: фикстура **дропает схемы** — только для базы `*_test`).
- Слой 2: настроить сервис PG в CI (задача 01 это уже делает для 13 тестов) и принять, что красный ночной прогон не блокирует. Первые прогоны будут красными на ~25 тестах — их надо привести в порядок (id из последовательности, а не руками).
- Слой 3: L, если делать сразу. Правильно — постепенно: новые тесты и затрагиваемые файлы идут через `add_branch`/`add_user` (`tests/kpi_helpers.py` и `report_helpers.py` — образец).
- Исправлять тесты, а не код: для всех 25 проверенных падений причина в мире теста (явные id, `DROP TABLE`), не в коде приложения.

## Что нужно решить владельцу
1. Нужна ли ему уверенность «тесты не врут про FK»? Если да — слои 1–2 дёшевы и ничего не ломают.
2. Согласен ли он с ночным прогоном на PG, не блокирующим PR, и сроком 2–3 недели на выравнивание первых 25 падений?
3. Откладывать ли слой 3 (FK-согласованные хелперы) до работ в конкретных файлах тестов?
4. Воспроизвести спайк локально может любой: в копии репозитория заменить `create_async_engine('sqlite+aiosqlite:///:memory:')` в `async_session` на
   `postgresql+asyncpg://<user>@127.0.0.1:5433/yclients_pg_test` (+ `DROP/CREATE SCHEMA public, system` перед `create_all`) и запустить `.venv/bin/python -m pytest tests/test_reports_operations.py -q`.

## Рекомендация
**Делать слои 1–2 после задач 01 и 14; слой 3 — по мере касания, без сплошной переделки.** Не переводить набор на PG целиком и не менять политику «основной движок — SQLite»: она даёт быстрые тесты, а
класс «FK/последовательности» закрывается ночным прогоном. Минимальный план: (1) opt-in переменная в `async_session`; (2) ночной job с `TEST_ASYNC_DATABASE_URL`, не блокирующий; (3) привести 25 падений к
зелёному (явные id → последовательность, `DROP TABLE` → monkeypatch функции); (4) заводить новые тесты через `add_branch`/`add_user` и со строкой `Group` (FK-согласованно).

## Решение владельца (2026-12-09)
Слои 1–2 — да. Условие «после первого прогона CI» выполнено (2026-12-10). Слой 3 — по мере касания; политика «основной движок тестов — SQLite in-memory» не меняется.

## Сделано (2026-12-10): слои 1–2, ветка `claude/s2-13-tests-on-pg-d66667`, в `main` с 14.12.2026 (шаг 1 по D1)
- **Режим.** `TEST_ASYNC_DATABASE_URL=postgresql+asyncpg://…/<база>_test` — `async_session` строится на PostgreSQL, схемы `public` и `system`
  пересоздаются перед каждым тестом; защита базы — та же `assert_safe_test_database`, что у `TEST_DATABASE_URL` (локальный хост, без параметров
  в URL, имя на `_test`, не боевая база), стоит в `postgres_engine` перед дропом; тесты защиты не доходят до соединения, даже если проверка сломана.
  Без переменной фикстура строит прежний SQLite in-memory. FK по умолчанию выключены (`session_replication_role=replica` на соединениях),
  `TEST_ASYNC_PG_FK=1` включает их. Явные `id`, которые кладут тесты, догоняет `realign_sequences` (после каждого flush сеанса `async_session`).
- **Ночной и ручной прогон.** `.github/workflows/tests-postgres.yml`: `schedule` 01:23 UTC (сработает, когда файл окажется в `main`) и
  `workflow_dispatch` (без входных параметров: Checkov, CKV_GHA_7, краснит `workflow_dispatch` с `inputs`; прогон с FK — только локально); весь набор, включая 13 интеграционных, на `postgres:16`; PR и деплой не трогает.
  Локально — строка в «Testing» AGENTS.md. **Реальный запуск на GitHub не проверялся** (`actionlint` не установлен; файл сверен с PG-джобом
  `deploy-vm.yml` построчно, YAML разобран).
- **Числа (локально, 2026-12-10).** SQLite, без переменных: 2255 прошло, 30 пропущено, ~3 мин (база ветки: 2246 и 28; добавлено 9 тестов защиты и 2 PG-only
  пропуска). PostgreSQL без FK, весь набор: 2283 прошло, 1 пропущен, 1 xfail, ~7 мин. PostgreSQL с `TEST_ASYNC_PG_FK=1`: 1051 прошёл, **650 упало
  и 582 ошибки фикстур** (1232 из 2285 тестов, 73 файла), ~9 мин.
- **Падения без FK (спайк: 25).** 23 — явные `id` и последовательность (15 в `test_auth.py`, 6 в `test_kpi_group_api.py`, 2 в `test_portal_admin.py`): закрыты
  одной `realign_sequences` (без неё в этих файлах, которые теперь разбиты на `test_auth_*`, падает 26 тестов); 2 — `DROP TABLE portal_branches` (таблица в схеме `system`, `search_path` её не видит): в `test_dashboard_branch_scope.py` теперь
  `DROP TABLE system.portal_branches` (работает и на SQLite, где `system` присоединена). Подмена `branches.branch_company_ids` вместо дропа была сделана
  первой и отвергнута ревью: она не ловит проглатывание ошибки внутри самой `branch_company_ids` (мутант выживал), дроп таблицы — ловит. Новых два: счётчик SQL в `test_portal_admin.py` считал запросы самой фикстуры (она помечает
  их `REALIGN_SEQUENCES_MARKER`, счётчик их пропускает) и один настоящий дефект приложения ниже.
- **Дефект приложения (не правился, ждёт решения владельца).** `staff_roles.admin_staff_ids_by_company` собирает категорию сотрудника в `dict.update` из
  строк `SELECT … DISTINCT` **без `ORDER BY`**. Если у сотрудника за месяц есть строка плана из таблицы (`google_sheet`, `barber`) и сохранённая из дашборда
  (`administrator`), побеждает та, что пришла последней: SQLite отдаёт сохранённую последней, PostgreSQL — по порядку хеша/сортировки, то есть строку таблицы.
  Тогда редакторы ручных фактов и `/auth/me` не считают его администратором, хотя `administrator_role_periods_by_company` (там порядок явный) считает.
  Тест `test_saving_a_plan_refreshes_the_roles_the_same_session_already_read` в режиме PostgreSQL помечен `xfail(strict=True)`: когда порядок
  зафиксируют, тест сам потребует снять метку. **Исправлено (A1, 2026-12-12, ветка `claude/debt-a1-roles-order-837ada`):** порядок чтения общий
  (`plan_row_recency`), сохранение не оставляет у человека две категории; метка снята, тест проходит и на PostgreSQL.
- **Очередь слоя 3 («по мере касания»; число упавших и ошибок фикстур при `TEST_ASYNC_PG_FK=1` из числа тестов файла).** Причины: `Company(group_id=1)` без
  `Group` (`companies_group_id_fkey`, 839 из 1231 трейсбека), `Company(portal_account_id=1)` без `PortalAccount` (217), затем `clients`/`appointments`/`account_catalog`
  без филиала (74/50/19), `sync_jobs`, `plan_metrics`, `groups`, `yclients_credentials` без владельца или сотрудника (11/8/5/4). Правка — в хелперах
  заведения данных (образцы `tests/kpi_helpers.py`, `tests/report_helpers.py`), файл за файлом, когда его всё равно трогают:
```
 88 из 90  test_payment_methods.py
 83 из 85  test_yandex_pay_daily.py
 71 из 71  test_kpi_group_api.py
 58 из 58  test_multiselect_filters.py
 46 из 46  test_plan_fact_characterization.py
 40 из 40  test_onboarding_access.py
 40 из 40  test_dashboard_manual_fact_editor.py
 38 из 58  test_dashboard_overview.py
 36 из 38  test_auth_admin_users.py
 26 из 29  test_portal_admin.py
 25 из 25  test_branch_order.py
 24 из 43  test_staff_levels.py
 24 из 25  test_auth_staff_accounts.py
 23 из 23  test_report_access_contract.py
 22 из 24  test_dashboard_year_over_year.py
 22 из 22  test_dashboard_admin_attribution.py
 22 из 25  test_auth_sessions.py
 21 из 21  test_reports_finance_goods_feedback.py
 21 из 21  test_auth_tenants_credentials.py
 20 из 21  test_plan_settings_matrix.py
 20 из 20  test_dashboard_reporting_window.py
 19 из 32  test_report_usage.py
 19 из 19  test_manual_daily_editor.py
 19 из 19  test_fired_staff_history.py
 18 из 22  test_dashboard_plan_fact.py
 18 из 18  test_dashboard_manual_fact_values.py
 17 из 19  test_auth_passwords.py
 16 из 16  test_yoy_dependencies.py
 16 из 17  test_reports_operations.py
 16 из 16  test_reports_clients.py
 16 из 17  test_merge_mirror_manual_facts.py
 15 из 17  test_yclients_analytics.py
 15 из 15  test_summary_characterization.py
 14 из 18  test_opz_events_prefilter.py
 14 из 14  test_dashboard_plan_settings.py
 13 из 13  test_reports_services.py
 13 из 13  test_kpi_group_plan.py
 12 из 13  test_tenant_selection_contract.py
 12 из 12  test_dashboard_service_w1.py
 12 из 14  test_administrator_overview.py
 11 из 11  test_yclients_credential_delete.py
 10 из 10  test_sync_job_status_selection.py
 10 из 14  test_auth_rate_limit.py
  9 из  9  test_dashboard_plan_rules.py
  8 из  8  test_manual_daily_rows.py
  8 из 10  test_dashboard_branch_scope.py
  7 из  9  test_dashboard_service_w3.py
  7 из  9  test_dashboard_service_audit.py
  7 из  7  test_auth_demo.py
  7 из 10  test_appointments_breakdown.py
  7 из  8  test_administrator_staff_view.py
  6 из  7  test_yoy_facts.py
  6 из  6  test_kpi_group_facts.py
  5 из  7  test_report_money_guard.py
  5 из 13  test_portal_mirror_staff.py
  5 из  5  test_plan_branch_setting.py
  5 из 13  test_dashboard_reports_registry.py
  5 из  6  test_dashboard_factual_cutoff.py
  5 из  5  test_branch_staff_fact_invariants.py
  5 из  6  test_branch_reassignment.py
  4 из 14  test_sync_misc.py
  4 из  4  test_dashboard_input_ceiling.py
  3 из  4  test_role_segment_pipeline.py
  3 из 17  test_report_comparison.py
  3 из  3  test_paid_goods_rows.py
  3 из  3  test_financial_join_equivalence.py
  2 из 15  test_top_services_merge.py
  2 из  2  test_top_services_administrator.py
  2 из  2  test_credential_offload.py
  1 из  8  test_yclients_credentials.py
  1 из 59  test_sync_control.py
  1 из  1  test_role_derived_caches.py
  1 из 24  test_api.py
```

## Ревью (2026-12-10)
Независимое ревью свежим контекстом: **8/10**. Защита от дропа чужой базы: мутанты «нет проверки `_test`», «нет проверки параметров URL», «нет проверки
хоста», «нет проверки боевой базы», «нет вызова защиты в `postgres_engine`» убиты тестами защиты, 20 обходов через URL отвергнуты. Без переменных
фикстура строит тот же SQLite (2255 прошло, 30 пропущено). Полный прогон на PG без FK ревьюер повторил: 2283 / 1 / 1 xfail. Нашло:
- **Средне, исправлено:** подмена `branch_company_ids` в двух тестах `test_dashboard_branch_scope.py` теряла покрытие проглатывания ошибки внутри этой функции
  (её docstring называет именно эту поломку) — тесты вернулись к дропу таблицы, теперь с `system.`; мутант «`try/except` внутри функции» убит.
- **Низко:** `realign_sequences` не покрывает явные `id` через Core/bulk/upsert и сессии, созданные на `async_session.bind` без слушателя (`auth_db`,
  `test_report_usage.py`, `test_portal_admin.py`); такой случай виден красным тестом, а не ложной зелёностью. Строгий xfail верен, но зависит от плана PG
  (неупорядоченный `DISTINCT`): порядок `.order_by(...)` в запросе приложения снимает падение.
- **Инфо:** защита не фиксирует порт (так же, как у `TEST_DATABASE_URL`); имя `_test` и локальный хост остаются единственными условиями.
Повторный проход ревью не делался: исправление одного замечания проверено мутантом.
