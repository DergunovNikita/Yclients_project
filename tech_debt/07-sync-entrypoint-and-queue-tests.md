# 07. Тесты точки входа синка и очереди задач

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P1 | S | низкий | — | TS-4, SY-1 (SQLite-части), SY-14 |

## Проблема

Точка входа синка и очередь задач — самые операционно опасные места, и они почти не покрыты (замер `pycov.json`, прогон на SQLite):

- `main.main` (`main.py:31`) — 13 исполняемых строк, **0** выполнено. Код выхода `75` (`ALREADY_RUNNING_EXIT_CODE`) — контракт
  с systemd: все три юнита (`deploy/systemd/yclients-sync-{full,refresh,incremental}@.service`) объявляют `SuccessExitStatus=75`, иначе
  «синк уже идёт» (второй запуск по таймеру) считался бы сбоем юнита, слал алерты и красил статус. Сегодня связь «константа ↔ юнит»
  держится только на комментарии в `main.py` и на `tests/test_api.py:171` (`test_cli_accepts_every_sync_mode`: проверяет лишь то, что 75 ≠ 2).
  Поменяют константу — юниты молча перестанут совпадать, и ни один тест не покраснеет.
- `SyncJobService`: `release_job_to_queue` (0/10), `finish_job` (0/13), `serialize_event` (0/12), `record_event` (2/17),
  `update_progress` (2/12). Это запись состояния задач, которую читает виджет статуса и API `/sync/status`; ошибка здесь
  портит видимое состояние (задача «висит running», проценты, итоговый статус). `claim_next_job` (0/14) — сырой PG-запрос
  `FOR UPDATE SKIP LOCKED`, SQLite его не выполнит, это **задача 06** (c5).
- `_settle_empty_source_window` (`sync_pipeline.py:1275`) — 6 из 12 строк не выполняются: ветки «нет дат» и «упал коммит → rollback и `False`». Эта
  функция решает, пометить ли пустое окно прочитанным; AGENTS.md («Пагинация YClients теряет строки») объясняет, почему она сознательно **не удаляет**.
- Шаг каталога, у которого падает `commit` (`sync_accounts`, `sync_good_categories`, …, SY-14): ветка `except → rollback → return False`
  не проверена — а именно она не должна оставлять половину справочника.

**Поправка к аудиту.** `SyncControlService.acquire_lock/release_lock` показаны «0 %» только потому, что замер шёл на SQLite: это `pg_try_advisory_lock`
и `pg_advisory_unlock`, SQLite их выполнить не может. На PostgreSQL их покрывает `test_advisory_lock_prevents_parallel_runs` и
`test_advisory_lock_survives_commit_churn_on_a_shared_pool` (`tests/test_postgres_integration.py:131, 171`), которые начнут идти в CI после задачи 01.
SQLite-тест для них писать не нужно (он проверял бы подделку); единственное, что дёшево и осмысленно здесь, — ветка «`pg_advisory_unlock` вернул
false» в `release_lock` (громкое сообщение, `sync_control.py:~56`), её можно проверить фейковой сессией.

## Где

- `main.main`, `main.parse_args`, `ALREADY_RUNNING_EXIT_CODE = 75` (`main.py:6, 31`); `main.py` вызывает `sync_orchestrator.run_sync_job`, возвращает
  `75` при `result['status'] == 'already_running'`, `1` при любом статусе кроме `'success'`, иначе `0`.
- `deploy/systemd/*.service` — три юнита; строка `SuccessExitStatus=75` в каждом; `ExecStart=… sync.sh <mode> scheduled systemd` (`sync.sh` делает
  `exec docker compose run --rm sync …`, entrypoint `docker/entrypoint.sh` → `exec python main.py "$@"`, код выхода проходит насквозь).
  `deploy/systemd/README.md:13` — описание контракта.
- `SyncJobService` (`sync_jobs.py`): `release_job_to_queue :84`, `finish_job :96`, `serialize_event :271`, `record_event :287`, `update_progress :321`.
  Вызывающие: `sync_orchestrator.py:134, 146` (прогресс), `sync_worker`.
- `_settle_empty_source_window` и `mark_sync_source_coverage` (`sync_pipeline.py:1275, 1427`).
- Шаги каталога: `sync_accounts`, `sync_good_categories`, `sync_goods`, `sync_service_categories` (`sync_pipeline.py:849, 1159, 1195, 1231`) — тело `try: _upsert_catalog…; db.commit()` / `except: db.rollback(); return False`.
- Помощники тестов: `tests/helpers.py` (`sqlite_session_with_system`, `FakeSession`, `FakeConnection`, `FakeDatabase`, `FakeEngine`); образцы —
  `tests/test_sync_control.py` (SQLite-сессии с таблицами очереди), `tests/test_sync_upsert_equivalence.py:307` (фейковый API каталога).

## Что сделать

Один PR; тесты в существующих файлах (`tests/test_api.py`/`tests/test_sync_misc.py` для `main`, `tests/test_sync_control.py` для очереди,
`tests/test_sync_pipeline.py` для шагов). Код не меняется.

1. **`main.main` — три исхода.** `monkeypatch.setattr(main, 'run_sync_job', lambda **kw: {...})` и `sys.argv`:
   - `{'status': 'already_running'}` → `main.main() == main.ALREADY_RUNNING_EXIT_CODE`;
   - `{'status': 'failed'}` (и любой другой, например `'error'`) → `1`;
   - `{'status': 'success', 'log_path': …}` → `0`;
   - аргументы CLI доезжают в `run_sync_job` (`mode`, `trigger_type`, `initiator`) — проверить на перехваченных `kwargs`.
   Не утверждать русские сообщения в stdout (политика тестов).
2. **Контракт «константа ↔ systemd».** Тест читает все `deploy/systemd/*.service` и требует, чтобы значение каждого `SuccessExitStatus=` содержало
   `str(main.ALREADY_RUNNING_EXIT_CODE)` (а не литерал `75` в тесте); и второй контракт: режим из каждого `ExecStart=… sync.sh <mode> …` принадлежит
   `choices` аргумента `--mode` (`main.parse_args`), а набор режимов юнитов равен набору `choices` — добавят режим в CLI без юнита или наоборот — тест скажет.
   Ловит: расхождение конфигурации systemd и кода, которое проявляется только ночью красным статусом юнита.
3. **Очередь на SQLite** (`_sqlite_session([SyncJob.__table__, SyncJobEvent.__table__, SyncRun.__table__, SyncState.__table__])`):
   - `finish_job` со `status: 'success'` → `status='success'`, `progress_pct == 100`, `finished_at` не пуст, `error_message` пуст, `step_results` перенесены из
     `result['sync_result']`; с `status: 'failed'` и `error` → `status='failed'`, `error_message` = текст ошибки, прогресс не поднят до 100; ошибка берётся по цепочке `error → detail → status`;
   - `release_job_to_queue` возвращает запущенную задачу в исходное `queued`: `started_at/finished_at/run_id/error_message` сброшены, `progress_pct == 0`;
   - `record_event`: пишет строку с переданными полями и `payload` по умолчанию `{}`; `job_id=None` → ничего не пишет и возвращает `None`; `commit=False` — строка в
     сессии, но не закоммичена (откат её убирает) — параметр сегодня никто не передаёт `False`, тест фиксирует контракт либо параметр удаляют отдельным решением (SY-7);
   - `serialize_event`: ключи и сериализация времени совпадают с тем, что вернул `record_event` (round trip: записать → `serialize_event` → поля равны), `payload` по умолчанию `{}`;
   - `update_progress`: зажим процентов в `[0, 100]` (переданные 150 и −5 приходят как 100 и 0), `current_stage` и `step_results` пишутся независимо, `job_id=None` и несуществующая задача — тихий выход.
   Читать результат перечитыванием из БД, а не из переданного объекта.
4. **`_settle_empty_source_window`** (SQLite-сессия с `SyncSourceState` и `Company` для FK; `tests/test_sync_pipeline.py`): (i) нормальный случай — возвращает `True`
   и пишет строку покрытия `[start, end]`; (ii) пустые `start_date`/`end_date` — `True`, **ничего не записано**; (iii) сбой коммита (`monkeypatch.setattr(session, 'commit', raises)`) — возвращает `False`,
   вызван `rollback`, строки покрытия в базе нет; (iv) `db is None` — `True` без обращения к БД. Главное для политики: ни в одной ветке функция ничего **не удаляет** (проверить, что
   строки окна, засеянные до вызова, остались).
5. **Шаг каталога при сбое коммита (SY-14).** Для `sync_accounts` (и одного ещё, например `sync_good_categories`) с фейковым API (как `tests/test_sync_upsert_equivalence.py:307`) и сессией,
   у которой `commit` падает: шаг возвращает `False`, вызван `rollback`, в `*_catalog` ничего не осталось от этого прохода (проверить перечитыванием после отката), исключение наружу не вылетает.
   Параметризовать по шагам, если они остаются четырьмя копиями — тест переживёт их объединение (SY-3, задача 29).
6. **Опционально:** `release_lock` с фейковой сессией, чей `execute().scalar()` отдаёт `False` — вызывается `commit`, функция не бросает исключение (проверять факт отсутствия
   исключения и вызов, не текст предупреждения).

## Тесты (сначала)

Это задача про тесты; код не трогаем, поэтому «сначала» = все новые тесты должны проходить на текущем коде и падать при осознанной порче (проверить руками, не коммитить):
- заменить в `main.py` `return ALREADY_RUNNING_EXIT_CODE` на `return 1` — тест 1 красный; поменять константу на 76 — красный тест 2;
- убрать `SuccessExitStatus=75` из одного юнита — красный тест 2;
- убрать `min(100, …)` в `update_progress` — красный тест 3;
- убрать `db.rollback()` в `_settle_empty_source_window` / шаге каталога — красный тест 4 / 5.
Существующие `test_cli_accepts_every_sync_mode`, `test_sync_worker.py`, `test_sync_control.py`, `test_sync_pipeline.py` остаются зелёными.

## Подводные камни

- `main.main` импортирует `run_sync_job` на уровне модуля — патчить `main.run_sync_job`, а не `sync_orchestrator.run_sync_job`. `import main` безопасен (тест `test_api.py:171` уже так делает).
- `parse_args` читает `sys.argv`: в тесте всегда `monkeypatch.setattr(sys, 'argv', ['main.py', …])`.
- Файлы юнитов парсить построчно, игнорируя комментарии (`#`); `SuccessExitStatus` может содержать список значений через пробел — проверять вхождение, а не равенство строки.
  Путь к `deploy/systemd` — от `Path(__file__)`, не от cwd.
- Очередные таблицы лежат в схеме `system` — использовать `sqlite_session_with_system` (аттачит `system`), как соседние тесты, а не голый `create_all`.
- `record_event(commit=True)` по умолчанию коммитит — тесты на SQLite проверяют после `session.expire_all()`/нового чтения.
- `finish_job`/`release_job_to_queue` делают `refresh` — возвращаемый объект уже свежий; не полагаться на него вместо перечитывания.
- Не писать SQLite-тест на `acquire_lock`/`release_lock` с настоящим SQL: `pg_try_advisory_lock` в SQLite не существует (см. поправку выше).
- Шаги каталога вызывают `print` с кириллицей — не утверждать текст; `capsys` не нужен.
- Если параметр `commit` у `record_event` и `lock_id` у `SyncControlService` будут удалены (SY-7) отдельной правкой, соответствующие пункты теста 3 удаляются вместе с ними.
- AGENTS.md: «Прогресс прогона — best-effort» — тесты очереди НЕ должны требовать, чтобы сбой записи прогресса обрывал прогон (это поведение `run_sync_step`, не этих функций).

## Готово, когда

- [ ] `.venv/bin/python -m pytest tests/test_api.py tests/test_sync_control.py tests/test_sync_pipeline.py tests/test_sync_misc.py -q` зелёный; новые тесты падают при порче из списка выше.
- [ ] По `pycov` (повторный прогон покрытия): `main.main` — 13/13; `SyncJobService.finish_job`, `release_job_to_queue`, `serialize_event` — полностью;
  `record_event`, `update_progress` — ≥ 90 %; `_settle_empty_source_window` — 12/12.
- [ ] Контрактный тест юнитов читает константу из `main`, в тесте нет литерала `75`.
- [ ] `.venv/bin/ruff check .` чист.

## Не делать

- Не писать тесты, повторяющие код (проверка, что `finish_job` ставит ровно те же строки, что код) — проверять **исходы**: статус, проценты, что осталось в базе.
- Не мокать `run_sync_job` глубже необходимого и не поднимать `execute_sync`; сам `execute_sync` — задача 29.
- Не менять `main.py`, юниты, `sync.sh`, константу и не «лечить» код выхода 75 — задача только фиксирует контракт.
- Не покрывать `claim_next_job` на SQLite (там нет `SKIP LOCKED`) — это задача 06.
- Не делать тесты, зависящие от текста сообщений на русском и от формата `print`.
