# 08. Мёртвый код и устаревшие прослойки

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P2 | S–M | низкий | — | SY-5, SY-7, SY-9, DS-17, AU-8, WB-11 |

## Проблема

В репозитории накопились вещи, которые ничего не делают или делают видимость: переменная окружения, которую читает только
отчётная строка лога; прослойка под схему до миграции `0004`; угадывание категории услуги по словам, когда настоящая
категория уже лежит в каталоге; колонка, которую пишут и никто не читают; скрипт, обходящий проверку доставки почты. Каждая
такая вещь стоит читателю времени («а это важно?») и иногда вводит в заблуждение (`SYNC_DAYS` выглядит рубильником окна, но
окна филиалов его не читают). Задача — удалить, а не переписать. Поведение не меняется, кроме одного угла в п. 2: на БД без `system.portal_branches` вместо «все филиалы» будет 500 (БД такого вида в проде и локально нет).

Каждый пункт — **отдельный коммит** (их можно принимать и откатывать независимо). Порядок ниже — от безопаснее к тому, что
трогает схему.

## Где и что сделать

### 1. `SYNC_DAYS` (SY-5)

- `config.py:149` — `SYNC_DAYS = _get_int('SYNC_DAYS', 0)`; `.env.example:22` — `SYNC_DAYS=0`.
- `sync_pipeline.py`: импорт (строка 12); `full_sync_start_date` (~298-300) — `if SYNC_DAYS and SYNC_DAYS > 0: return end_date - timedelta(days=SYNC_DAYS)`,
  иначе `min(SYNC_HISTORY_START_DATE, end_date)`; строка «Параметры:» в логе (~2012).
- `full_sync_start_date` вызывает только `resolve_sync_window` (~388-397) — окно для прогона, в котором не нашлось ни одного
  филиала. Настоящие окна филиалов идут через `resolve_company_sync_window` → `historical_sync_start_date`, который `SYNC_DAYS`
  не читает. То есть на проде значение 0 и «лимит истории» не действует нигде, кроме пустого прогона.
- Читатели `SYNC_DAYS` в тестах: ровно 13 строк `monkeypatch.setattr(sync_pipeline, 'SYNC_DAYS', …)` в
  `tests/test_sync_pipeline.py` (~187, 222, 256, 283, 301, 468, 485, 499, 509, 749, 780, 800, 872).
- Упоминаний в AGENTS.md, README, `scripts/`, `deploy/`, `docker*` нет.

Шаги: убрать ветку `SYNC_DAYS` из `full_sync_start_date` (остаётся `min(SYNC_HISTORY_START_DATE, end_date)`), убрать вывод в
строке «Параметры:» (`sync-log-summary` эту строку не разбирает — проверено), удалить константу и строку `.env.example`,
удалить 13 monkeypatch-строк. Тест около строки 186
`test_full_sync_start_date_uses_history_start_when_sync_days_is_unlimited` переименовать (слова про `sync_days` в имени
теперь лгут). В тесте ~301 (`test_limited_window_marker_cannot_certify_complete_history`) значение 30 путь теста не читает —
просто убрать строку.

Прод: если в боевом `.env` значение осталось, оно становится неизвестной переменной и игнорируется. Ничего делать не надо.

### 2. `branch_company_ids` — прослойка до миграции `0004` (DS-17a)

- `branch_company_ids` (`dashboard_service.py:~9183`) ловит `ProgrammingError` с SQLSTATE `42P01` (`UNDEFINED_TABLE_SQLSTATE`,
  ~9163) и отвечает `None` («все филиалы») для БД, где нет `system.portal_branches`, то есть проштампованной до `0004_portal_branches`.
  Сегодня таблица есть везде (на локальной копии прода — 9 строк), а при отсутствии таблицы молчаливое «все филиалы» —
  худший исход (утечка скоупа), а не защита.
- Импорт `ProgrammingError` (~38) нужен только там. Вызывающие: `dashboard_service.py:~452` и `_resolve_allowed_company_ids` (~9220).
- Шаги: убрать `try/except`, оставить сам запрос; убрать константу и импорт, если ruff скажет `F401`/неиспользуемое.
  Семантику «таблица пуста → `None` (все филиалы)» **не трогать** — это отдельный вопрос (см. S2-12 в stage2).

Тесты (`tests/test_dashboard_api.py`, ~7203-7313):
- удалить два теста, которые проверяют сам «глоток»: `test_branch_company_ids_reraises_programming_error_other_than_undefined_table`
  и `test_branch_company_ids_swallows_undefined_table_only`;
- два других остаются в силе (они дропают таблицу и ждут 500 и «ничего не записано»):
  `test_plan_settings_save_rejects_foreign_company_when_branch_company_ids_raises` и
  `test_manual_facts_save_rejects_foreign_company_when_branch_company_ids_raises` — поправить только докстринги, где говорится
  про «swallowing».

### 3. `_service_display_category` и `_iso_datetime` (DS-17b, DS-17d)

- `_service_display_category` (`dashboard_service.py:~1969`) — таблица подстрок, угадывающая категорию услуги по названию.
  Единственный вызов — `kpi_group_admin.py:~351`. Данные: на локальной копии в `service_catalog` 761 строка и **0** с пустым
  `category_title`; `service_category_catalog` — 92. Синк (`sync_pipeline.py:~938-951`) уже подставляет категорию из
  `service_category_catalog`, когда ответ API её не несёт. То есть угадывание не срабатывает ни на одной строке.
  Тестов на «угаданные» категории нет.
- Шаг: заменить вызов на `str(category_title or '').strip()`, функцию и её таблицу удалить. Проверить, что `normalize_plan_text`
  (импорт ~86) ещё где-то используется, иначе уйдёт и импорт (ruff `F401`). Фильтр по категории идёт в Python после этого
  отображения, поведение для реальных данных то же.
- `_iso_datetime` (`dashboard_service.py:~1965`) используется только `kpi_group_admin.py:~354` и `~538`: перенести в
  `kpi_group_admin.py` приватной функцией.

### 4. `PortalUser.email_verification_sent_at` (AU-8)

- Колонка (`models.py:~746`) пишется в одном месте — `send_verification_email` (`auth_service.py:~306`) — и нигде не читается.
  Кулдауном она не служит: кулдаун писем (`auth_routes.py:~687`) работает только на `password_reset_sent_at`. На локальной копии
  21 пользователь, значение у одного.
- Добавлена миграцией `0024_auth_security_hardening` (защищённое добавление; downgrade удаляет).
- Шаги: убрать запись в `send_verification_email`, колонку в модели, новая миграция `<следующий свободный номер>_drop_email_verification_sent_at`
  (на `44b924a` это `0065`; номер сверить на момент мержа; последняя сегодня — `0064_kpi_groups`). Шаблон — `0061_drop_write_only_catalogs.py`
  (drop + downgrade, возвращающий колонку) и его тест `tests/test_drop_write_only_catalogs_migration.py` (SQLite-движок с
  присоединёнными базами `system`/`public`, `Operations.context(MigrationContext.configure(conn))`, `helpers.load_migration`).
- Применение к проду — только после явной команды владельца (деплой применяет `migrate` сам, откатывать поздно). Локально —
  репетиция: `./scripts/local-db-refresh.sh`, затем `.venv/bin/python migrate.py`, проверить upgrade и downgrade.

### 5. `scripts/provision_staff_accounts.py` (SY-9) — нужно подтверждение владельца

- Скрипт вызывает `provision_all_unlinked_staff(db, allowed_company_ids=None)` напрямую и печатает `email=…`. Он обходит проверку
  `email_is_deliverable()`, которую обязан пройти `POST /auth/admin/provision-accounts` (`auth_routes.py:~1301-1312`): без неё
  приглашения «уходят» в console-режиме, никому не доставляясь. Единственная ссылка на скрипт — `AGENTS.md:54` (список скриптов).
- Предложение: удалить скрипт и строку в AGENTS.md. Это инструмент владельца — **спросить, не пользуются ли им вручную**; если
  да, оставить, но проверить `email_is_deliverable()` внутри (`sys.exit(…)` с понятным текстом) и не печатать адреса.

### 6. `scripts/test_smtp.py` — имя, которое путает pytest

- Файл с префиксом `test_` в `scripts/` — поэтому в AGENTS.md есть оговорка «при сборе не импортируется» (`AGENTS.md:~59` и
  `~1711`), а `pytest.ini` вынужден держать `testpaths = tests`. Переименовать в `scripts/send_test_email.py`, поправить usage
  в докстринге и обе строки AGENTS.md. Файл импортирует приватный `_email_delivery_mode` — публичное имя в `auth_service.py`
  не заводить (скрипт ручной): достаточно оставить импорт как есть.
- Пересечение с задачей 11: в файле `# noqa: E402` в строках ~11-12 (RUF100). Если 11 уже влита — правок в этих строках нет;
  иначе конфликт строки в одном и том же месте. Порядок: **шаг 6 задачи 08 первым** (файл переименовывается), затем задача 11 правит `noqa` уже в `scripts/send_test_email.py`.

### 7. `scripts/backfill_staff_schedules.py` — приватный импорт

- Скрипт импортирует `_build_api_for_credential` из `sync_pipeline` (`sync_pipeline.py:~614`, вызов ~2039; в скрипте ~140).
  Переименовать в `build_api_for_credential`. Места, которые надо поправить: 4 `monkeypatch.setattr` в тестах —
  `tests/test_sync_pipeline.py` (~169, ~1005, ~2065) и `tests/test_backfill_staff_schedules.py:~223`. Цель патча остаётся
  `sync_pipeline.<имя>`: `execute_sync` ищет функцию в пространстве имён модуля в момент вызова.
- `factual_branch_date` (`dashboard_service.py:~953`) скрипт тоже импортирует — это уже публичное имя, пусть и тяжёлая
  зависимость слоя. **Оставить как есть**: замена (`clock.utcnow().date()` или приватный `_branch_today(db, company_id)`) меняет
  поведение или добавляет связность; перемещение `factual_branch_date` пересекается с задачей 16.

### 8. `groupsForRow` во фронте (WB-11) — необязательный

- `groupsForRow` (`web/src/kpiGroups.js:~24-31`) терпимо относится к группе или строке без `portal_account_id`. Сервер всегда
  отдаёт у группы целое (`kpi_group_admin.py:~391`, `int(group.portal_account_id)`), у строки — целое или `None`
  (`~348`; колонка `companies.portal_account_id` nullable, на локальной копии 0 из 9 пустых). Терпимость на стороне группы — мёртвая.
- Правка (если делать): строгий фильтр `group.portal_account_id === row.portal_account_id`. Тест
  `web/tests/kpi-groups.test.mjs` (~47-56 фикстура `GROUPS` без тенанта у строк, строка ~140 «все, если тенанты не пришли»)
  придётся обновить — ценность низкая; **делать только вместе** с чем-то ещё в этом файле либо не делать.

### 9. Мёртвые параметры синка (SY-7)

- `SyncJobService.record_event(..., commit: bool = True)` (`sync_jobs.py:~287`): ни один вызов не передаёт `commit=False`
  (единственный вызывающий — `sync_orchestrator.py:~134`; тестовая подделка `tests/test_sync_control.py:~1186` принимает `**kwargs`).
  Убрать параметр и ветку.
- `SyncControlService.__init__(lock_id=SYNC_LOCK_ID)` (`sync_control.py:~38`): никто не передаёт `lock_id`. Убрать параметр,
  оставив константу.
- Заметки без правки (низкий приоритет, делать не обязательно): `_RETENTION_STATE_KEY` определён и в `sync_jobs.py:~18`, и в
  `sync_control.py:~19`; `get_sync_state_value` (`sync_pipeline.py:~293`) повторяет `SyncControlService.get_state_values`.
  Это относится к задаче 29.

## Проверено и оставлено

- `report_usage.drain` (`report_usage.py:~102`) — тестовый крючок («for tests»), используется в `tests/test_report_usage.py`
  (~88, 258, 279). **Не удалять.**
- Параметры `enqueue_job` — их только что убрали, не возвращать.
- Шум `getattr(staff, 'user_id', None)` относится к DS-9 (другая задача); `'job' in locals()` — задача 29.

## Тесты (сначала)

Все пункты — удаление; нового поведения нет. Характеризация:
1. Перед шагом 1: `.venv/bin/python -m pytest tests/test_sync_pipeline.py -q` зелёный; после — тот же набор без 13 патчей.
2. Перед шагом 2: оба «…when_branch_company_ids_raises» зелёные; после правки — те же, без «shim»-тестов.
3. Перед шагом 3: эндпоинт-тест `GET /dashboard/services` на данных с непустой и (через прямую вставку) пустой
   `category_title`: ответ должен нести строку категории как хранится. Если такого теста нет в `tests/test_kpi_group_api.py` —
   добавить его **до** правки (на пустой категории ответ должен остаться пустой строкой, не «угаданной»; сегодня на реальных
   данных такого нет, поэтому тест фиксирует новую, более простую семантику явно — это единственная поведенческая оговорка задачи).
4. Шаг 4: тест миграции по образцу `0061` (upgrade убирает колонку, downgrade возвращает её nullable).

## Подводные камни

- Миграция (на `44b924a` — `0065_…`) — один из немногих шагов с продом: только после явной команды владельца. Номер **не фиксировать заранее**: он может столкнуться с миграцией другой задачи (например, S2-02 тоже называла `0065`) — взять следующий свободный на момент мержа и подставить в «Готово, когда».
- `.env.example` и `docker`-окружение не должны ссылаться на `SYNC_DAYS` после правки (grep по всему дереву, включая
  `.github/` и `deploy/`).
- Удаляя `_service_display_category`, не забыть, что фильтр категорий в `kpi_group_admin` работает после отображения: сравнение
  идёт по уже усечённой строке.
- Не смешивать коммиты: шаг 4 меняет схему, остальные — нет.

## Готово, когда

- [ ] `.venv/bin/ruff check .` чисто (нет неиспользуемых импортов `ProgrammingError`, `normalize_plan_text`, `SYNC_DAYS`).
- [ ] `.venv/bin/python -m pytest tests/ -q` зелёный, число тестов уменьшилось ровно на два «shim»-теста.
- [ ] `grep -rn "SYNC_DAYS\|_service_display_category\|email_verification_sent_at\|provision_staff_accounts\|test_smtp" .` — только
  историческая миграция `0024` и новая миграция удаления колонки.
- [ ] Новая миграция прошла upgrade и downgrade на локальной копии прода.

## Не делать

- Не «улучшать» `branch_company_ids`, не менять семантику пустой таблицы (S2-12).
- Не заводить публичную обёртку над `_email_delivery_mode` ради ручного скрипта.
- Не переносить `factual_branch_date` и не придумывать для скрипта новый источник «сегодня».
- Не склеивать sync/async-копии запросов очереди (отдельно — задача 15, часть D) и не возвращать параметры `enqueue_job`.
