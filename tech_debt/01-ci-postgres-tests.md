# 01. PostgreSQL-тесты в CI и защита тестовой базы

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P1 | S | низкий | — | OP-2, SY-1, TS-1, DS-1 |

## Проблема

1. **13 PG-тестов никогда не идут в CI.** Джоб `test` в `.github/workflows/deploy-vm.yml` ставит `requirements-dev.txt` и
   гоняет `python -m pytest -q` без сервиса PostgreSQL и без `TEST_DATABASE_URL`. Весь `tests/test_postgres_integration.py`
   помечен `pytestmark = skipif(not TEST_DATABASE_URL)` и тихо пропускается. Второй workflow (`security.yml`) pytest не запускает
   (проверено grep по `pytest|postgres`). Что остаётся без CI: advisory lock синка, бутстрап схемы и `stamp head`, уникальные
   индексы планов, поведение `run_sync_job` на настоящем PostgreSQL, сценарии ролей/сессий на asyncpg. Строка в
   `tests/test_sync_control.py` прямо признаёт это: «never runs in CI».
2. **Фикстура опасна.** `pg_session_factory` (`tests/test_postgres_integration.py:50-58`) и `_create_full_schema` (`:150-167`)
   делают `DROP SCHEMA IF EXISTS public CASCADE` и `DROP SCHEMA IF EXISTS system CASCADE` в той базе, на которую указывает
   `TEST_DATABASE_URL`, без единой проверки. Локально прод-копия живёт на том же `127.0.0.1:5433` (`yclients_db`, ~420 МБ,
   заливается за минуту, но это единственный полный стенд владельца). Одна опечатка в имени базы в переменной окружения (или
   скопированный из AGENTS.md пример) — и копия стёрта вместе с `system.*` (аккаунты, сессии, креды).
3. **Примеры URL расходятся в трёх местах:** `README.md:248` (`:5432/yclients_test`, пользователь `postgres`),
   `AGENTS.md:1716` (`localhost/test_db`), реальный стенд — порт 5433 и база `yclients_pg_test`.

## Где

- `pg_session_factory` (`tests/test_postgres_integration.py:50`) — DROP/CREATE схем + `bootstrap_database`.
- `_create_full_schema` (`tests/test_postgres_integration.py:150`) — второй DROP.
- `_bind_database_to_test_url` (`tests/test_postgres_integration.py:145`) — строит `Database` из URL; зовётся на `:52, :186, :217,
  :238, :250, :282, :299`. Ещё четыре места строят async-движок прямо из `make_url(TEST_DATABASE_URL)` (`:353, :618, :674, :731`).
- `TEST_DATABASE_URL` читают **только** `tests/test_postgres_integration.py` (`:45`) — других читателей в репозитории нет
  (grep по всему дереву; в `tests/test_sync_control.py:436` — только упоминание в докстринге).
- Джоб `test` (`.github/workflows/deploy-vm.yml`, `jobs.test`) — единственный запуск pytest в CI.
- `tests/conftest.py` — общий модуль; `from conftest import …` уже используется во многих тестах (`issue_access_token`), так что
  импорт хелпера оттуда — существующая практика.
- `scripts/bootstrap_db.py:bootstrap_database` — схема из метаданных + `stamp head`.

## Что сделать

Один PR, коммиты по порядку (1 → 2 → 3 безопасно мерджить по отдельности; сервис в CI без защиты ставить нельзя).

**Коммит 1 — защита (до всего остального).**
1. В `tests/conftest.py` добавить `assert_safe_test_database(url)` и функцию-обёртку, возвращающую проверенный URL:
   ```python
   _LOCAL_HOSTS = {'127.0.0.1', 'localhost', '::1'}

   def assert_safe_test_database(url) -> None:
       parsed = make_url(url) if isinstance(url, str) else url
       if parsed.host not in _LOCAL_HOSTS:
           raise RuntimeError(f'TEST_DATABASE_URL host {parsed.host!r} is not local; refusing to drop schemas')
       if not (parsed.database or '').endswith('_test'):
           raise RuntimeError(f'TEST_DATABASE_URL database {parsed.database!r} must end with "_test"')
   ```
   Дополнительно (одна строка, дёшево): отказывать, если имя базы совпадает с `config.DB_NAME` из `.env` — это ловит случай,
   когда `.env` указывает на `yclients_db_test`, а кто-то переименовал.
2. В `tests/test_postgres_integration.py` заменить `TEST_DATABASE_URL = os.getenv(...)` на получение через обёртку, и вызывать
   проверку **до** любого DROP: проще всего в начале `_bind_database_to_test_url()` (его зовут все пути, и фикстура, и
   `_create_full_schema`) и в трёх местах, где async-движок строится из `make_url(TEST_DATABASE_URL)` — либо заменить их общим
   `_async_test_url()`. Цель: нет ни одного пути к DROP/движку мимо проверки. `skipif(not TEST_DATABASE_URL)` оставить:
   без переменной тесты по-прежнему скипаются.
3. Хелпер положить в conftest (не в новый модуль): «один хелпер на все тесты, читающие `TEST_DATABASE_URL`». Сейчас читатель один,
   но любой будущий PG-тест (задача 06) обязан идти через него — это написать в докстринге хелпера одной строкой.

**Коммит 2 — сервис PostgreSQL в CI.**
4. В `jobs.test` добавить:
   ```yaml
   services:
     postgres:
       image: postgres:16
       env:
         POSTGRES_PASSWORD: postgres
         POSTGRES_DB: yclients_ci_test
       ports: ['5432:5432']
       options: >-
         --health-cmd "pg_isready -U postgres" --health-interval 5s --health-timeout 5s --health-retries 10
   ```
   и в `env` джоба `TEST_DATABASE_URL: postgresql+psycopg2://postgres:postgres@127.0.0.1:5432/yclients_ci_test`
   (имя оканчивается на `_test` — проходит защиту; хост 127.0.0.1 — джоб идёт на раннере, не в контейнере). Пароль `postgres`
   — тестовая заглушка одноразового контейнера, не секрет; секретов в workflow не добавлять (gitleaks).
5. Версия образа — та же, что в проде и в AGENTS.md (PostgreSQL 16), не `latest`.
6. Шаг «Run tests» остаётся `python -m pytest -q` — те же тесты, просто без skip. Отдельный шаг для PG-файла не нужен.

**Коммит 3 — документация.**
7. Единый пример (локально: порт 5433, база `yclients_pg_test`) в `README.md:248` и `AGENTS.md:1716`:
   `TEST_DATABASE_URL=postgresql+psycopg2://<user>@127.0.0.1:5433/yclients_pg_test`. В AGENTS.md пометить: база обязана
   оканчиваться на `_test`, иначе тесты откажутся запускаться; в CI переменная задана сервисом. Убрать из README строку про
   порт 5432 (на 5432 у владельца чужой `postgresql@14`, см. AGENTS.md «Running»).
8. В докстринге `tests/test_sync_control.py` (около `:436`) убрать «never runs in CI» — после коммита 2 это неправда.

**Необязательный шаг — круг миграции в CI.** `alembic downgrade -1 && alembic upgrade head` после `scripts/bootstrap_db.py`.
Проверено локально на пустой базе: бутстрап + `downgrade -1` (0064 → 0063) + `upgrade head` проходят. Ограничения, из-за
которых шаг необязательный: (а) AGENTS.md «migrate.py»: голый `alembic upgrade head` с нуля не работает, поэтому круг возможен
только поверх `bootstrap_db`; (б) он проверяет лишь **последнюю** миграцию и на пустых таблицах — потерю данных, как у `0064`,
не поймает; (в) `alembic.ini` держит `sqlalchemy.url = driver://set-by-database.py/`, то есть CLI без кода не работает —
нужен маленький питоновский вызов `command.downgrade/upgrade` с `Config`, как в `database.run_migrations`, либо тест-функция,
а не шаг в YAML. Делать как один PG-тест `test_last_migration_round_trips` в том же файле, если захочется; иначе пропустить.

## Тесты (сначала)

Это задача про сами тесты, поэтому «тест до правки» здесь — тест защиты:

- `test_assert_safe_test_database_*` (без БД, обычный набор): отказ для базы `yclients_db`, для базы без суффикса `_test`, для
  удалённого хоста (`db.example`) и для пустого имени; пропуск для `127.0.0.1:5433/yclients_pg_test` и `localhost/x_test`.
  Ловит: ослабление проверки. Значения в тесте — литералы-примеры входа, это нормально: проверяется правило, не текст.
- Существующие 13 PG-тестов остаются зелёными локально и в CI. Локально: ~3 с на `yclients_pg_test`
  (`TEST_DATABASE_URL=postgresql+psycopg2://<user>@127.0.0.1:5433/yclients_pg_test .venv/bin/python -m pytest tests/test_postgres_integration.py`).
- Негативная проверка руками (не в наборе): запустить с URL на `yclients_db` и убедиться, что падает до первого DROP, а база цела.

## Подводные камни

- **Цена в CI.** Полный pytest ~144 с локально, PG-часть — 3 с; прибавка джоба — запуск контейнера и ожидание health-check
  (десятки секунд) + эти 3 с. Остальное незаметно.
- **Тест мутирует базу целиком** (дропает `public` и `system`) — сервис должен быть одноразовым; нельзя указывать на
  общий Postgres.
- `TEST_DATABASE_URL` в `env` джоба применяется ко всему pytest, но читает его один файл; остальные тесты на SQLite не
  меняются. Следить, что `APP_ENV: test` остаётся (иначе `config` падает как «production»).
- Первый прогон в CI может вскрыть расхождения PG-тестов с окружением раннера (локаль/ctype базы для кириллицы — в AGENTS.md
  есть замечание про `ILIKE` и ctype). Если тест красный только в CI — чинить тест, а не скипать.
- Сервис `ports: 5432:5432` занимает порт раннера; если в будущий джоб добавится ещё один Postgres — менять порт.
- `concurrency` workflow с `cancel-in-progress: false` — сервис поднимается на каждый push/PR; лимитов это не меняет.
- Защита сравнивает имя базы, а не «безопасность» пароля: она не заменяет здравый смысл, но закрывает опечатку.
- `_create_full_schema` создаёт схему из `Base.metadata`, а бутстрап — тоже; обе — не «миграции с нуля». PG-база тестов ≠
  мигрированная прод-схема (70 расхождений, см. задачу 12) — это не цель данной задачи.

## Готово, когда

- [ ] `.venv/bin/python -m pytest tests/test_postgres_integration.py -q` без переменной — 13 skipped; с переменной на
  `yclients_pg_test` — 13 passed.
- [ ] С `TEST_DATABASE_URL` на `yclients_db` тесты падают с понятной ошибкой до DROP (проверено руками, база цела).
- [ ] В логе CI-джоба `Test` нет `skipped` у `test_postgres_integration.py` (pytest `-rs` или счётчик).
- [ ] `grep -rn "TEST_DATABASE_URL" README.md AGENTS.md` показывает одинаковый пример с `5433/yclients_pg_test`.
- [ ] `.venv/bin/ruff check .` чист.

## Не делать

- Не переносить все тесты на PostgreSQL (это вопрос S2-13) — только включить уже написанные.
- Не добавлять матрицу версий Postgres, testcontainers, docker-compose для тестов, pytest-плагины.
- Не пытаться «починить» `alembic upgrade head` с нуля ради кругового теста — AGENTS.md описывает это как известное ограничение.
- Не ослаблять защиту «для удобства» (разрешать удалённый хост флагом): тесты, дропающие схемы, должны ходить только на localhost.
- Не трогать прод-базу и `.env`; проверку защиты делать на локальной копии только чтением/отказом.
