# 38. Тесты на 40 % быстрее: схема одним скриптом, дешёвый bcrypt

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P1 (первой: ускоряет все остальные) | S | низкий | — | тесты-5, lead (прототип замерен) |

## Проблема

Полный `pytest tests/` — около 4 минут. Правило владельца — одновременно идёт только один прогон, поэтому каждая задача этого списка стоит в этой очереди по несколько раз. Время уходит не на проверки:

- **1589 тестов из 2541** берут `async_session`, и каждый заново вызывает `create_all` (~35 таблиц): SQLAlchemy строит DDL и спрашивает базу о каждой таблице — **32,6 мс** на тест. Тот же готовый DDL одним `executescript` — **3,0 мс**. Итого ~47 с.
- **bcrypt** с боевой стоимостью 12: в двадцати файлах авторизации 173 хэша и 71 проверка — **44 с** чистого CPU. На стойкость пароля в тестах никто не опирается.

**Замер прототипа** (весь набор, машина свободна, прогоны подряд): было **233,9 с**, стало **142,7 с** (−39 %); оба раза 2509 passed, 32 skipped.

## Где

`tests/conftest.py`: начало файла (до импортов приложения) и фикстура `async_session` (`:~230-275`, ветка SQLite). **Код приложения не меняется.**

## Что сделать

1. **Схема скриптом** (коммит 1):
   ```python
   def _sqlite_schema_script() -> str:
       """The DDL of `create_all`, compiled once: per test it costs ten times more than running it."""
       dialect = sqlite.dialect()
       tables = [table for table in Base.metadata.sorted_tables if table in ASYNC_SESSION_TABLES]
       ddl = [element for table in tables for element in (CreateTable(table), *map(CreateIndex, table.indexes))]
       return ''.join(f'{element.compile(dialect=dialect)};\n' for element in ddl)
   ```
   В фикстуре после `ATTACH DATABASE ':memory:' AS system`:
   ```python
   raw = await conn.get_raw_connection()
   await raw.driver_connection.executescript(SQLITE_SCHEMA_SCRIPT)
   ```
2. **Дешёвый bcrypt** (коммит 2) — в самом начале `conftest.py`, сразу после `os.environ.setdefault('APP_ENV', 'test')`:
   ```python
   # Production cost (12 rounds) is ~250 ms a hash and proves nothing in a test; bcrypt's minimum is 4.
   _production_gensalt = bcrypt.gensalt
   bcrypt.gensalt = lambda rounds=4, prefix=b'2b': _production_gensalt(4, prefix)
   ```

## Тесты (сначала)

Новых не нужно: проверка — тот же набор даёт тот же результат. До правки записать `N passed, M skipped`, после — числа обязаны совпасть.

## Подводные камни

- **Порядок для bcrypt**: `auth_service.DUMMY_PASSWORD_HASH` считается **при импорте** модуля. Подмена обязана стоять выше любого импорта, который его тянет, — в `conftest.py` ниже идут `models`, `clock` и т. д. Ruff попросит поднять импорты (E402) — локальный `# noqa: E402` с причиной, как у соседних строк, а не перенос подмены вниз.
- **Подменять в `conftest`, а не в коде**: параметр «стоимость из окружения» в `auth_service` — это способ однажды запустить прод со стоимостью 4.
- **`ATTACH` — до скрипта**: таблицы `system.*` иначе не создадутся. `ATTACH` внутри транзакции запрещён — сейчас работает, потому что драйвер ещё не открыл её; не вставлять до него запросов.
- **`executescript` сам делает `COMMIT`** перед выполнением. Здесь безвредно (в транзакции ничего нет).
- **Не брать DDL из `sqlite_master`**: там у таблиц `system` теряется префикс схемы.
- **Индексы с `sqlite_where`** (частичные уникальные, `models.py:521, 532`) должны попасть в скрипт: сверить число индексов с `create_all` — `SELECT count(*) FROM system.sqlite_master WHERE type='index'` в обоих вариантах, один раз руками.
- **Ветка PostgreSQL** (`TEST_ASYNC_DATABASE_URL`) не меняется.
- Тесты, запускающие **подпроцесс** (`test_security_config.py`), подмены не видят и работают с боевой стоимостью — так и надо.
- Есть ли тест, проверяющий префикс `$2b$12$`? На `b95fdd7` нет; если появится — сломается он, а не прод.
- `sqlite_session_with_system` (синхронный помощник ETL-тестов) — отдельная фикстура со своим списком таблиц на вызов; её не трогать, выигрыш там мал.
- **Ускорять параллельностью нельзя**: `pytest-xdist` локально запрещён правилом «один прогон за раз» (16 ГБ). Для CI — отдельный разговор, [S2-25](stage2/S2-25-ci-xdist.md).

## Готово, когда

- Число passed/skipped то же; время полного прогона записано в описание PR (ожидание ~2 мин 20 с).
- `git diff --stat` — один файл `tests/conftest.py`; ночной прогон на PostgreSQL зелёный.
