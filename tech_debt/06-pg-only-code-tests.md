# 06. Тесты кода, который работает только на PostgreSQL

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P1 | M | низкий | 01 | TS-2, DS-12, RP-11 (PG-части), DS-19 (PG-пункты) |

## Проблема

Тесты проекта идут на SQLite in-memory, а прод — PostgreSQL. В коде несколько мест исполняется **только** на PG и поэтому не
покрыто нигде (проверено по `pycov.json` и grep по `tests/`): правило Обзора выбранного администратора по сменам
(`_postgres_administrator_schedule_condition`, 0 из 25 строк), PG-ветка компиляции маркеров товаров (`_compile_title_contains`, 0 из 7),
PG-ветка `peak_load` (SQL-перевод времени и `GROUP BY`), два advisory-lock'а записи (`7301` — план, `7302` — KPI-группы),
`FOR UPDATE SKIP LOCKED` в очереди задач, `setval` последовательности `portal_users`, SQL-близнец правила служебных сотрудников.
Ошибка в любом из них проявится только в проде: неверный час в «Пиковой нагрузке», задвоенные KPI-группы, два воркера, берущие
одну задачу, учётка с занятым id.

Часть (a–b) — компиляционные тесты без БД, идут в обычном наборе. Часть (c) — PG-тесты; они работают только с задачей 01
(сервис Postgres в CI и защита базы), после неё идут и в CI (сервис `postgres:16`), локально — на `yclients_pg_test`.

## Где

- `_TitleContains` и `_compile_title_contains` (`dashboard_service.py:1043-1076`; SQLite-вариант `:1079`) — `ILIKE` + два `LIKE` на PG.
  Образец компиляционного теста: `test_day_shift_renders_postgres_date_arithmetic` (`tests/test_opz_events_prefilter.py:137`,
  `.compile(dialect=postgresql.dialect())`).
- `_postgres_administrator_schedule_condition` (`dashboard_service.py:4441`) — SQL-близнец питоновского
  `_schedule_slot_covers_local_moment` / `_scheduled_staff_ids_by_appointment`; вызывается из `_administrator_service_scope` (`:4585`)
  только при `dialect.name == 'postgresql'`; питоновская ветка — `:4613-4673`.
- `_local_visit_cells` (`reports_operations.py:246`) — ветка `postgres` (SQL `extract('isodow')`/`extract('hour')` по `_local_moment`) и питоновский
  фолбэк для SQLite. Единственный PG-тест рядом — `test_postgres_administrator_attribution_uses_local_shifts_and_role_periods`
  (`tests/test_postgres_integration.py:350`), он про администраторов, не про `peak_load`.
- Блокировка плана: `PLAN_SETTINGS_LOCK_NAMESPACE = 7301`, `pg_advisory_xact_lock(7301, год*12 + месяц)` в `save_plan_settings`
  (`dashboard_service.py:7557, 7625`; берётся до чтения снимка).
- Блокировка KPI-групп: `KPI_GROUPS_LOCK_NAMESPACE = 7302`, `_lock_tenants` (`kpi_group_admin.py:34, 79-88`), зовут `create_group`/`update_groups`/`save_service_management`.
- Очередь: `SyncJobService.claim_next_job` (`sync_jobs.py:62`, сырой `SELECT … FOR UPDATE SKIP LOCKED`, затем `commit`).
- Служебные сотрудники: Python — `models.is_service_staff_name` (`models.py:701`: `strip().casefold()`, равенство «лист ожидания» и префикс «администратор»),
  SQL — `_business_staff_id_condition` (`dashboard_service.py:546`: `trim`+`lower`, плюс явные `== 'Лист ожидания'` и `LIKE 'Администратор%'`,
  потому что SQLite `lower()` не сворачивает кириллицу). AGENTS.md: «SQL `trim` срезает только пробелы, Python `strip()` — любые пробельные».
- `_ensure_portal_user_id_sequence` (`portal_account_provision.py:82`) — `setval(pg_get_serial_sequence('system.portal_users','id'), MAX(id))`.
- PG-фикстуры: `pg_session_factory` (`tests/test_postgres_integration.py:50`, sync `Session`), async-движок `create_async_engine(_test_database_url().set(drivername='postgresql+asyncpg'))`
  (`:353`, `:618`, `:674`, `:731`), сидинг «одна вставка — один `flush`» (без `relationship()` порядок вставок по FK не гарантирован).
- AGENTS.md: «Сопоставление визита со сменой» (день закрепляется `IN (день, день-1)` **до** предиката), «Сохранение плана», «KPI-группы услуг»
  (`pg_advisory_xact_lock(7302, тенант)`), «admin и barber» («Служебные строки staff — не люди»), «Замеры: сначала ANALYZE».

## Что сделать

Один PR; порядок коммитов: (a)+(b) без БД → (c1…c7) PG-тесты. Каждый тест маленький и независимый, имя — `test_postgres_*` для PG-части.

**(a) `_TitleContains` на PostgreSQL** (`tests/test_opz_events_prefilter.py` или `tests/test_dashboard_service_w3.py`, без БД).
`_TitleContains(<текстовая колонка, напр. GoodCatalog.title>, '<маркер>')` компилировать с `postgresql.dialect()` и с `sqlite.dialect()` (`literal_binds` — маркеры рендерятся в SQL):
PG: есть `ILIKE` ровно один раз на маркер и два `LIKE` (маркер и `marker.capitalize()`); SQLite: ни одного `ILIKE`, три `LIKE`
(нижний, Capitalized, UPPER). Ловит: потерю пола `LIKE` на PG (результат стал бы уже прежнего при ctype без кириллицы).

**(b) Компиляционный дым `_postgres_administrator_schedule_condition`** (там же). `select(Appointment.id).where(cond)` с
`postgresql.dialect()` компилируется без ошибок, содержит `EXISTS`, `staff_schedules`, `timezone` (перевод в зону филиала) и
закрепление дня `staff_schedules.date IN` (AGENTS.md: «день — равенством или `IN`, не внутри `OR`»). Это дым; настоящая проверка — (c1).

**(c) PG-тесты** в `tests/test_postgres_integration.py` (рядом с остальными; там уже есть фикстуры и защита из задачи 01):

1. **`test_postgres_schedule_condition_matches_the_python_mirror`** (DS-12; близнец «SQL ↔ Python»). На одних данных получить id визитов
   двумя способами: (1) `select(Appointment.id).where(_postgres_administrator_schedule_condition(staff_id, tz_key))` на PG;
   (2) прочитать визиты и смены этой же PG-базой и пропустить через питоновский `_scheduled_staff_ids_by_appointment(...)` (как это делает
   фолбэк в `_administrator_service_scope`, `:4613-4651`). Множества id равны. Данные: обычная смена, ночная (22:00–02:00 — утро
   следующего дня ловится), граница `slot_from` включительно / `slot_to` исключительно, визит в 21:30 UTC (= 00:30 следующего дня по МСК: день смены
   по локальной дате, не по UTC), филиал не в московской зоне (`Asia/Yekaterinburg`), визит другого филиала/сотрудника. Ловит расхождение любой из двух
   реализаций — единственный pin пары, про которую AGENTS.md говорит «правится в обоих сразу». Существующий
   `test_postgres_administrator_attribution…` оставить как есть (он про роли по месяцам).
2. **`test_postgres_peak_load_buckets_by_the_branch_local_weekday_and_hour`** (RP-11, TS-2). Два филиала (`Europe/Moscow`,
   `Asia/Yekaterinburg`), завершённые визиты (`attendance=1`) на границе локальной полуночи (20:30 и 21:30 UTC) и вокруг конца недели
   (воскресенье → понедельник), один визит с `datetime = NULL`. Вызвать `reports_operations._local_visit_cells(ReportRequest(...))` (конструктор — как `request()` в
   `tests/test_reports_clients.py:57`) и сравнить с **независимым оракулом в тесте**: ожидаемые ячейки `(isoweekday, час) → [визиты, секунды]`, посчитанные
   `zoneinfo` по тем же сидированным UTC-моментам (тот же алгоритм, что питоновский фолбэк, но написанный в тесте). Визит без времени — в `unplaced`.
   Ловит: неверный перевод времени/группировку в SQL (SQLite-тесты их вообще не исполняют).
3. **`test_postgres_plan_save_waits_for_the_month_lock`** (`7301`). Сессия A открывает транзакцию и берёт
   `SELECT pg_advisory_xact_lock(PLAN_SETTINGS_LOCK_NAMESPACE, year*12+month)` (импорт константы из `dashboard_service`) и держит её. Сессия B:
   `SET lock_timeout = '300ms'` (отдельным `text()`) и затем `save_plan_settings(...)` того же месяца — падает `DBAPIError`
   (`LockNotAvailable`), не 409 и не успех; тот же вызов за **другой** месяц проходит; после `A.rollback()` сохранение того же месяца проходит.
   Детерминировано, без `sleep`: ожидание ограничено `lock_timeout`. Ловит: удаление блокировки или смену ключа/пространства.
   Минимальный payload сохранения — как `_save` в `tests/test_kpi_group_plan.py:70`.
4. **`test_postgres_kpi_group_writes_of_a_tenant_wait_for_the_tenant_lock`** (`7302`). То же: A держит `pg_advisory_xact_lock(KPI_GROUPS_LOCK_NAMESPACE, tenant_id)`;
   B с `lock_timeout` зовёт `kpi_group_admin.create_group(db, portal_account_id=…, actor_user_id=None, title=…)` → тайм-аут; другой тенант
   проходит. Ловит: потерю `_lock_tenants` в путях записи (гонка двух первых создании с одним названием, см. AGENTS.md «KPI-группы»).
5. **`test_postgres_two_workers_claim_different_jobs`** (`SKIP LOCKED`). Поставить две задачи (`SyncJobService.enqueue_job`). Сессия A сырым запросом берёт
   `SELECT id FROM system.sync_jobs WHERE status='queued' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1` и **не коммитит** (держит строку). Сессия B зовёт
   `claim_next_job` → получает **вторую** задачу (не `None`, не ту же, не зависает). После `A.rollback()` первая задача всё ещё `queued`. Ловит: замену `SKIP LOCKED`
   на обычную блокировку (воркер заснул бы) или потерю фильтра по статусу.
6. **`test_postgres_service_staff_name_sql_matches_the_python_rule`** (DS-19, правило из AGENTS.md). Сидировать сотрудников с именами:
   «Лист ожидания», «  Лист ожидания » (пробелы по краям), «Администратор», «администратор <слово>» (нижний регистр), «Администратор2», «Иван»-подобное обычное имя, пустую
   строку, `NULL`. Для каждого: условие `_business_staff_id_condition` на PG (сотрудник — **не** служебный ⇔ условие истинно для визита этого сотрудника)
   совпадает с `not models.is_service_staff_name(name)`. Пробелы — **только пробелы**: SQL `trim` срезает их, Python `strip()` — любые пробельные;
   различие (табуляция, NBSP, перевод строки) известно и описано в AGENTS.md — **не** утверждать равенство на таких символах, только
   записать в докстринге теста («known difference: …»). Регистр-варианты «ЛИСТ ОЖИДАНИЯ»/«АДМИНИСТРАТОР Х» зависят от ctype базы
   (в `postgres:16` образе и локально `en_US.UTF-8` проходят); если CI-база окажется с `C`-ctype — исключить заглавные варианты и написать об этом в тесте, а не скипать весь тест.
7. **`test_postgres_new_portal_user_id_follows_the_highest_existing_id`** (`_ensure_portal_user_id_sequence`). Вставить `PortalUser` с явным `id=500`
   (так заводятся учётки из CRM: `id = staff.id`), вызвать `_ensure_portal_user_id_sequence(db)`, затем вставить пользователя **без** id → его id > 500
   (последовательность не выдаёт занятое значение). Ловит: учётку с `IntegrityError` на дубликате первичного ключа после заведения из CRM.

## Тесты (сначала)

Это задача про тесты; «сначала» — порядок внутри PR: (a)(b) как документ компиляции → (c1)(c2) как характеризация близнецов → (c3…c7). Для проверки значимости
каждого PG-теста сломать код руками на минуту (не коммитить): сменить ключ блокировки, убрать `SKIP LOCKED`, поменять `isodow` на `dow`, убрать
`day - 1` из `schedule.date.in_`, убрать `setval` — соответствующий тест должен краснеть. Все существующие тесты (SQLite-набор и 13 PG) остаются зелёными.
Запуск локально:
`TEST_DATABASE_URL=postgresql+psycopg2://<user>@127.0.0.1:5433/yclients_pg_test .venv/bin/python -m pytest tests/test_postgres_integration.py -q`;
(a)(b) — обычным `.venv/bin/python -m pytest tests/test_opz_events_prefilter.py -q`.

Граница с задачей 15: здесь — только то, что нельзя проверить без PostgreSQL (advisory lock, `SKIP LOCKED`, PG-ветки SQL); гонки проигранной вставки и `rowcount` на SQLite через патч чтения — задача 15.

## Подводные камни

- **Тест не должен спать.** Ожидание блокировок — `SET lock_timeout`, а не `asyncio.sleep`; пока B ждёт, A обязана держать транзакцию (не коммитить).
  `pg_advisory_xact_lock` освобождается при `commit`/`rollback` A — после проверок откатить A, иначе следующий тест споткнётся (фикстура дропает
  схемы, но открытое соединение A держит их — закрывать сессии в `finally`).
- **`SET lock_timeout` действует на соединение:** использовать отдельные сессии/соединения для A и B, B — на отдельном `AsyncSession`/движке (как в `:353`).
  После `LockNotAvailable` транзакция B в аборт-состоянии — откатить.
- asyncpg оборачивает тайм-аут блокировки в `sqlalchemy.exc.DBAPIError` (или `OperationalError`): ловить базовый `DBAPIError`.
- **Сидинг по одному `flush`** (PG принудит FK, `Base.metadata.create_all` не гарантирует порядок без `relationship()`): образец — `:353-470` файла.
- `_administrator_service_scope` кэширует в `db.info` — в (c1) звать SQL и питоновскую функции **напрямую**, а не через кэшируемую обёртку; в тестах, которые
  пишут и затем читают витрины в одной сессии, помнить правило AGENTS.md: `db.info.clear()`.
- `peak_load`: час/день недели SQL считает по `timezone(zone, Appointment.datetime)` из `_local_moment`; `Appointment.datetime` — наивный UTC. Оракул в тесте обязан
  интерпретировать моменты как UTC (`replace(tzinfo=UTC)`), иначе тест повторит собственную ошибку.
- Для `peak_load` фильтр `appointment_conditions` отсекает не бизнес-сотрудников и визиты вне окна отчётности — засеять `Staff` с обычным именем и `Company`
  с `reporting_start_date`/без; `factual_at` — позже всех визитов.
- Дублирование сида между PG и SQLite не нужно: оракул пишется в тесте, второй базы нет. (Не поднимать SQLite-копию «для сравнения».)
- CI: PG-тесты идут только после задачи 01; в `postgres:16` ctype `en_US.utf8` — регистр кириллицы сворачивается (см. п. c6).
- Не менять сам код (`_TitleContains`, `claim_next_job`, `save_plan_settings`): задача только тесты. Если тест вскрыл расхождение (особенно c1, c6) — завести отдельную задачу, не править «по пути».
- DS-12 предлагает ещё разнести `_administrator_service_scope` на две функции — это рефакторинг, не здесь; тест c1 нужен до него и станет его характеризацией.

## Готово, когда

- [ ] Тесты (a), (b) зелёные в обычном `.venv/bin/python -m pytest -q`; PG (c1–c7) — 13 + 7 = 20 passed на `yclients_pg_test`.
- [ ] Каждый PG-тест краснеет при ручной порче соответствующей строки кода (список в «Тестах (сначала)»), порча откачена.
- [ ] Время PG-набора остаётся единицами секунд (на момент замера 13 тестов — ~3 с); lock-тесты не добавляют заметной паузы (`lock_timeout` 300 мс).
- [ ] В CI (после задачи 01) новые PG-тесты исполняются (нет `skipped`); `.venv/bin/ruff check .` чист.

## Не делать

- Не переносить все тесты на PostgreSQL (S2-13) и не добавлять второй движок в `async_session`.
- Не использовать `time.sleep`/`asyncio.sleep` для «ожидания гонки» — только `lock_timeout`, `pg_locks` или явное удержание транзакции.
- Не утверждать равенство SQL и Python на табуляциях/NBSP: известное и задокументированное различие.
- Не раскалывать и не переписывать `_administrator_service_scope` в этой задаче.
- Не добавлять реальные имена сотрудников/филиалов в фикстуры (см. задачу 04): `Barber A`, `Admin A`, `Branch A`.
