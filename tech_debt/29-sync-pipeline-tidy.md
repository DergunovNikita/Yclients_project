# 29. Синк: скелеты шагов и `execute_sync`

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | M | средний | 07 | SY-2, SY-3, SY-7 (не тесты), SY-11, SY-13 |

## Проблема

1. **SY-2.** `execute_sync` (`sync_pipeline.py` ~`:1901-2290`) — ~390 строк: настройка, замыкание `emit_progress` (`:1954`), загрузка кредов,
   цикл по тенантам и компаниям, список из 12 шагов, чекпоинт, итог. Контекст прогресса собирается трижды, словарь упавшего шага — дважды.
2. **SY-3.** Четыре каталожных шага — копии одного скелета; четыре копии блока «чистка окна или дроп исчезнувших».
3. **SY-7.** Мёртвые параметры и дубли в очереди и состоянии.
4. **SY-11.** Дубль заголовков и разбора авторизации YClients.
5. **SY-13.** `'job' in locals()`, `**kwargs` у `run_sync_step`.

## Где

- `execute_sync`: подготовка (`empty_result`, `checkpoint_step_names`, `requested_company_ids`); `emit_progress` (`:1954`); `credentials_decrypt`
  как словарь упавшего шага; на тенанта — словарь `credentials_auth`, `run_sync_step` «Сети и компании» с `progress_context`, выбор филиалов
  (`:2078-2085`, чистый if/else); на компанию — печать окна, `purge_full_refresh_window` (при сбое `continue`), список `company_steps`
  (12 шагов, собирается **внутри цикла** — функции берутся из глобалов модуля в момент вызова, тесты их monkeypatch'ат), маркер покрытия,
  контрольная точка; итог: `crashed`, `overall_success`, словарь результата.
- Каталожные шаги: `sync_service_categories` (`:849`), `sync_accounts` (`:1159`), `sync_good_categories` (`:1195`), `sync_goods` (`:1231`).
  Общая оболочка (fetch **вне** try): заголовок `── X ──`; пусто → `  Нет данных`, `return False`; `  Найдено: N`; `_upsert_catalog(...)`; commit;
  `  ✓ X сохранены (N шт.)`; `except Exception: db.rollback(); "  ✗ Ошибка: e"; return False`. `sync_services` отдельный.
- Блок «чистка или дроп»: записи (`:1323`, `purge_appointment_window`, другая печать с двумя числами), оплаты (`:1501`), товарные операции
  (`:1610`), комментарии (`:1720`). `_window_safe_to_purge` остаётся.
- `client_map`/`staff_map`: идентичны в оплатах и товарных операциях (клиент из `txn['client']`, сотрудник из `txn['master']`); записи — `record['client']`
  и `record['staff_id']`; комментарии — `master_id` без клиента.
- `_prepare_client_map` (`:662`) против `sync_clients` (`:1101`).
- Тесты: `patch_execute_sync_dependencies`, `patch_execute_sync_credentials`; `test_execute_sync_*` (551, 691, 711, 747, 777, 798, 839, 870,
  935, 991, 2479, 2715, 2744, 2789); кортеж `SYNC_STEP_FUNCTIONS` (`tests/test_sync_pipeline.py:~141`).
- `scripts/sync-log-summary.py` разбирает: `STEP_RE` (`[OK|WARN|ERR|ERROR|FAIL] имя  длительность`), `Филиал: …`, маркеры `✗`, `Ошибк`,
  `Traceback`, `ERROR`, `ERR `, `[ERR]`, `[FAIL]`, `Шаг прерван`, `Синхронизация завершена`.
- SY-7: `sync_jobs.record_event(commit=True)` — единственный вызов `sync_orchestrator:134` без `commit=False` (фейк `test_sync_control.py:1186`
  берёт `**kwargs`); `SyncControlService.__init__(lock_id)` — не передаётся (`SYNC_LOCK_ID` в config); `get_sync_state_value`
  (`sync_pipeline:293`, зовут `:374`, `:411`, тестов нет) дублирует статический `SyncControlService.get_state_values(db, keys)`;
  `_RETENTION_STATE_KEY` определён и в `sync_jobs.py:18` (`last_job_retention_at`), и в `sync_control.py:19` (`last_run_retention_at`).
- SY-11: `yclients_api.py` — `_UA` (`:70`, Chrome UA), заголовки `authenticate` (`:78-83`: Bearer partner token, Accept
  `application/vnd.yclients.v2+json`, Content-Type, UA), `_get_headers` (`:120-128`); `yclients_analytics.py` — `_authenticate` (`:103-124`,
  те же заголовки без UA), заголовки в `:205-209` (`Bearer {partner}, User {token}`).
- SY-13: `sync_worker.py:~160` `'job' in locals()`; `run_sync_step` достаёт `step_key`, `progress_callback`, `progress_context`,
  `progress_pct` из `**kwargs` (`:220-224`); `_step_api` — утиная типизация.

## Что сделать

Всё остаётся в `sync_pipeline.py`, без классов. Не менять порядок и тексты `print` (их читает `sync-log-summary.py`).

1. **SY-2.** Сначала тест характеризации (ниже). Затем по одному извлечь: `_failed_step`, `_progress_context`, `_scoped_company_ids`,
   `_run_outcome`, `_company_steps`, `_record_company_checkpoint`. `continue` после сбоя чистки окна по-прежнему пропускает чекпоинт.
   Список шагов продолжает строиться при вызове и брать функции из глобалов модуля.
2. **SY-13 (тот же PR, что SY-2).** `run_sync_step`: `step_key`, `progress_callback`, `progress_context`, `progress_pct` — явные
   keyword-only параметры. `sync_worker`: `job = None` перед `try`, вместо `'job' in locals()`.
3. **SY-3.** Общий помощник для каталожных шагов; обёртки сохраняют имена и сигнатуры (`sync_service_categories`, `sync_accounts`,
   `sync_good_categories`, `sync_goods`). Для оплат, товарных операций и комментариев — простой помощник «чистка или дроп» (модель,
   существительное для печати, ids); записи оставить отдельно. `_payload_maps` — для оплат и товарных операций.
4. **`_prepare_client_map` / `sync_clients`:** не объединять. Разница в 7 и 3 полях, вероятно, намеренная: `_prepare_client_map`
   получает частичные карточки клиентов из транзакций и записей и обновляет у существующих строк только имя/телефон/email, когда они не
   `None`; `sync_clients` обновляет все 7 полей безусловно. Добавить тест на поведение; максимум — общая сборка полей для создания.
5. **SY-7 (не тесты).** Удалить `record_event(commit=...)`, `SyncControlService.__init__(lock_id)`, `get_sync_state_value`
   (заменить `get_state_values`); переименовать один из `_RETENTION_STATE_KEY`. `enqueue_job` не расширять — сужен намеренно. Sync и
   async очереди не объединять.
6. **SY-11.** Модульные помощники в `yclients_api.py` (партнёрские заголовки, пользовательские заголовки, разбор ответа авторизации).
   ETL добавляет UA; аналитика — **нет** (httpx шлёт свой UA, менять отправляемое в прод без теста нельзя). HTTP-слои не объединять:
   различие повторов задокументировано как намеренное.

**Порядок, если времени мало (задача объединяет шесть почти независимых правок).** Ядро — шаги 1–2 (характеризация + извлечения из `execute_sync` + `run_sync_step`/`sync_worker`); шаги 3, 5 и 6 — отдельные коммиты/PR в любом порядке, каждый со своим тестом из списка ниже; шаг 4 — только тест, без кода. Объём «M» относится к ядру, всё вместе — M–L.

## Тесты (сначала)

1. **Характеризация `execute_sync`** по каждому режиму (incremental / refresh / full) на хелперах `patch_execute_sync_dependencies`/`…credentials`:
   упорядоченный список `(ключ шага, kwargs)`, ключи `step_results`, события прогресса (`stage_key`, `status`, `progress_pct`).
2. Параметризованный тест каталожных шагов: при ошибке `db.commit` шаг возвращает `False` и делает `rollback` (SY-14); при пустом ответе —
   `False` и «Нет данных».
3. Тест чистки: оплаты/товары/комментарии — окно, прочитанное постранично, не чистится; пустой ответ не удаляет (`_window_safe_to_purge`,
   `_settle_empty_source_window`).
4. Тест на `_prepare_client_map`: частичный payload не обнуляет `visits_count`/`last_visit_date` существующего клиента.
5. Тест, что sync `get_active_job` и асинхронный `current_job` статуса выбирают одну строку.
6. Заголовки: тест на равенство заголовков до/после для ETL (с UA) и аналитики (без UA).
7. `tests/test_sync_upsert_equivalence.py`, `test_sync_load_equivalence.py` остаются зелёными.

## Подводные камни

- Список шагов, вынесенный на уровень модуля, перестанет подхватывать monkeypatch тестов — собирать в момент вызова.
- Перестановка/перефразирование `print` ломает `sync-log-summary.py` молча.
- `purge_full_refresh_window` с `continue`: вынос не должен потерять «не продвигать чекпоинт».
- Нумерованные баннеры `# 1.`…`# 20.` в файле — задача 37.

## Готово, когда

- [ ] `execute_sync` заметно короче; характеризационный тест зелёный до и после.
- [ ] `.venv/bin/python -m pytest tests/ -q`, `.venv/bin/ruff check .` чисты.
- [ ] `scripts/sync-log-summary.py` на логе тестового прогона разбирает шаги так же.
- [ ] AGENTS.md («Добавление нового шага синхронизации») соответствует коду.

## Не делать

- SY-4 (контекстный менеджер лока) и SY-6 (раскол) — этап 2.
- Не возвращать параметры в `enqueue_job`; не объединять sync/async API очереди.
- `get_clients`/`get_goods` `[]` против `None` (`yclients_api.py:410,440`): шаги проверяют только `if not x` — путь тот же «Нет данных»,
  разницы в исходе нет; пропустить.
- Чтение ключа шифрования дважды (`yclients_credentials.py:93,98`): тесты патчат и `setenv`, и атрибут — не трогать.
- `config._get_int/_get_float` со строгим разбором — API, worker и migrate перестанут стартовать на кривом `.env`; решение владельца после
  read-only проверки значений в проде.
- `SYNC_DAYS` — задача 08.
