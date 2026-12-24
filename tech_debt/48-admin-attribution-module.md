# 48. Атрибуция администраторов — из `dashboard_service.py` в свой модуль

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | M | низкий (чистый перенос) | — ; делать **до** 49 и до новых правок в этом файле | ядро-1, ядро-2 |

## Проблема

`dashboard_service.py` — 4679 строк, 100+ функций, самый большой файл проекта: Обзор, План/факт, рейтинги, фильтр сотрудников и правила «чьё это — администратора или барбера» лежат вперемешку. Прошлый аудит (задача 19) остановил
распил с выводом «дальше — только вместе с объектом скоупа» (S2-06, отклонён). Проверка графа ссылок по AST показывает, что это не так: есть кусок в **755 строк**, который **ни на что в остальном файле не ссылается**. Его можно
вынести дословно, без объекта скоупа и без циклов.

## Что переезжает

В новый `admin_attribution.py` (нижний слой, `dashboard_service` не импортирует):

`AdminAssignmentEvent`, `AdministratorServiceScope`, `_admin_event_context`, `_admin_event_assignments`, `_scheduled_staff_ids_by_appointment`, `_date_period_condition`, `_merge_date_periods`,
`_postgres_administrator_schedule_condition`, `_administrator_service_scope`, `_staff_schedule_coverage_info`, `_load_staff_schedule_coverage`, `_staff_schedule_coverage_diagnostic`, `_admin_extra_services_by_staff`,
`_admin_opz_events_by_created_appointments`, `_admin_opz_by_created_appointments`, `_admin_assigned_records`, `_admin_clients_by_finished_appointments` (строки `:174-190` и `:2162-2930`).

Наружу нужны девять имён (их зовёт оставшаяся часть): `AdministratorServiceScope`, `_admin_assigned_records`, `_admin_clients_by_finished_appointments`, `_admin_extra_services_by_staff`, `_admin_opz_by_created_appointments`,
`_admin_opz_events_by_created_appointments`, `_administrator_service_scope`, `_merge_date_periods`, `_staff_schedule_coverage_diagnostic`.

## Что сделать

1. **Перенос** — один коммит, тела функций побайтно те же. У девяти внешних имён убрать ведущее `_` (они становятся публичными у модуля); остальные — без изменений. Реэкспорта из `dashboard_service` **не оставлять**.
2. **`_appointment_company_ids`** (`:342`, 42 строки, тоже без исходящих ссылок) → `branches.py` под именем `appointment_company_ids`. Её сегодня импортируют через приватное имя `dashboard_reports.py:37` и `reports_year_over_year.py:38`.
3. **Проверить, что стало лучше**, и остановиться: `dashboard_service.py` ≈ 3880 строк. Следующий кандидат (каталог сотрудников, ~250 строк) — только если файл правят по делу, см. таблицу «при случае» в README.
4. Документация: строка «Слои дашборда» в AGENTS.md (новый модуль — в нижнем слое), таблица «правишь X — читай Y» (`admin_attribution.py` → `opz-and-staff-attribution`), упоминания в `docs/opz-and-staff-attribution.md`; комментарии `yandex_pay_daily.py:6`, `dashboard_filters.py:~144`.

## Как проверить (сначала!)

- **До переноса** снять золотой прогон: `scripts/report_payload_snapshot.py --out before.json` на `:8020` (старый код), после — `--compare` на новом. Оба прогона — в один день (часть отчётов считает от «сегодня»).
- **Слепая зона прогона — роли.** Личный Обзор администратора и План/факт администратора закрывают `tests/test_dashboard_admin_attribution.py`, `test_role_derived_caches.py`, `test_plan_fact_characterization.py`, `test_summary_characterization.py`: они должны пройти без правок ожиданий.
- **PostgreSQL**: `_postgres_administrator_schedule_condition` на SQLite не исполняется вообще. Обязателен прогон `tests/test_postgres_integration.py` на `yclients_pg_test` и `test_postgres_sql_compilation.py`.
- Тела: `ast.dump` каждой перенесённой функции до и после (с поправкой на переименование) совпадает.

## Подводные камни

- **Ключи `db.info` — побайтно прежние**: `administrator_service_scopes`, `admin_event_context`, `admin_assigned_records`, `staff_schedule_coverage`. `staff_roles.ROLE_DERIVED_CACHES` сбрасывает кэш **по имени строки**; переименованный ключ даст протухшую роль после сохранения плана, и ни один
  расчётный тест этого не увидит (увидит `test_role_derived_caches.py`).
- **Тесты, подменяющие имя в модуле**: `monkeypatch.setattr(dashboard_service, '_…')` после переноса подменит пустоту и пройдёт вхолостую либо упадёт. `grep -rn "dashboard_service, '_admin\|dashboard_service\._admin\|dashboard_service, '_staff_schedule" tests` — перевести на новый модуль.
- Импортируют имена: `tests/test_role_derived_caches.py`, `tests/test_postgres_integration.py`, `tests/test_postgres_sql_compilation.py`; в `manual_fact_editor.py` есть похожая по имени, но своя `_admin_opz_current_values` — её не трогать; упоминания в миграциях 0059/0060 **не править**.
- **Цикл импорта**: новый модуль берёт `dashboard_filters`, `staff_roles`, `opz_events`, `branches`, `sync_control`. Проверить, что ни один из них не тянет `dashboard_service`; запуск `python -c "import admin_attribution"` отдельным процессом — самый быстрый тест.
- `branches.py`: в `appointment_company_ids` различаются `None` («все филиалы») и `[]` («ни одного»). Перепутать — значит открыть чужие филиалы; `test_force_allowed_contract.py` смотрит на вызовы с `force_allowed`, эту функцию он не видит.
- Вызовы в `EXPLAIN`-скриптах и докстрингах искать по имени без `_`.
- Никаких «улучшений» по дороге: перенос и правка в одном коммите лишают смысла сравнение.
- Конфликты: файл большой и живой. Делать в день, когда других веток по дашборду нет.

## Готово, когда

- `grep -n "_admin_\|_administrator_service_scope" dashboard_service.py` находит только вызовы импортированных имён.
- Золотой прогон — 0 расхождений; `pytest tests/` и PG-тесты зелёные; `ruff check .` чистый.
- Ни одно ожидание в тестах не изменено, только импорты.
