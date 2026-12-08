# 14. Общая фикстура клиента в pytest

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P2 | S–M | низкий | — | TS-6 |

## Проблема

Каждый эндпоинт-тест вручную собирает один и тот же набор: `override_db` (подмена `api.get_async_db`), запись в
`app.dependency_overrides`, `AsyncClient(transport=ASGITransport(app=app), base_url='http://test')` и в конце
`dependency_overrides.clear()`. Измерено:
- `async def override_db` — **245** копий;
- `dependency_overrides[...] =` — 273 строки;
- `dependency_overrides.clear()` — 259 вызовов, из них только **47 внутри `finally`**, 212 — без. По файлам: `test_dashboard_api.py` 118,
  `test_auth.py` 75, `test_api.py` 5, `test_appointments_breakdown.py` 3, `test_report_comparison.py` 3, остальные по 1;
- `ASGITransport(app=app)` — 116 раз в `test_dashboard_api.py`; `raise_app_exceptions` — 9 мест;
- `override_db` по файлам: `test_dashboard_api.py` 238, `test_auth.py` 152, `test_portal_admin.py` 22, `test_api.py` 26.

Если тест упал **до** `clear()`, подмена остаётся в глобальном `app` и ломает следующие тесты (они увидят чужую сессию):
падение одного теста превращается в цепочку красных. Плюс шум: новый тест — снова 15 строк вступления.

Пять файлов уже решили это локальной фикстурой `client` (`tests/test_branch_order.py:~96`,
`test_dashboard_routes_refactor.py:~20` (берёт `async_session`), `test_kpi_group_api.py:~98`, `test_payment_methods.py:~165`,
`test_yandex_pay_daily.py:~229` (эти берут `seeded`)). Общая фикстура — естественное продолжение.

## Где

- `tests/conftest.py` — уже есть autouse `isolate_api_auth` и `never_write_usage_events_to_the_configured_database`;
  `async_session` — `pytest_asyncio.fixture`; `import api` делается лениво (он инициализирует движок из `.env`).
- Пять локальных `client`-фикстур (выше). `TestClient` остаётся только в `test_ops_security.py` и `test_security_config.py` — не трогать.

## Что сделать

1. В `conftest.py` добавить
   ```python
   @pytest_asyncio.fixture
   async def client(async_session):
       import api
       async def override_db(): yield async_session
       api.app.dependency_overrides[api.get_async_db] = override_db
       async with AsyncClient(transport=ASGITransport(app=api.app), base_url='http://test') as c:
           yield c
   ```
   (тело сверить с любой из пяти существующих — оно идентично) и **autouse**-фикстуру, которая после каждого теста
   `api.app.dependency_overrides.clear()` (ленивый импорт; если `api` не импортирован в этом тесте — ничего не делать).
2. Переводить файлы **по одному**, начиная с пяти, где `client` уже есть (удалить локальную фикстуру), затем `test_api.py`,
   `test_portal_admin.py`, `test_auth.py`, `test_dashboard_api.py` (самый большой — партиями, например по 20-30 тестов).
   Тесты, которым нужен `raise_app_exceptions=False`, оставляют инлайновый клиент (9 мест).
3. Тесты, подменяющие другие зависимости (`dashboard_routes.get_dashboard_access` лямбдами и т. п.), продолжают это делать сами;
   autouse-очистка — страховка от утечки, а не замена их `finally`.

## Тесты (сначала)

Характеризация: **число и имена тестов** не должны измениться и ни один не должен стать красным:
- до начала: `.venv/bin/python -m pytest --collect-only -q | tail -1` — записать число (базовая линия: 1522 прошло, 13 пропущено,
  144 с на полном прогоне);
- после каждого файла: тот же `--collect-only` совпадает, файл зелёный.
Новый тест на саму фикстуру: `test_a_failing_test_does_not_leak_dependency_overrides` — два теста подряд (первый заведомо
`pytest.raises`‐безопасный: ставит подмену и завершается исключением, обработанным внутри; второй проверяет
`api.app.dependency_overrides == {}`). Проверяет именно ту поломку, ради которой всё затеяно.

## Подводные камни

- **Главная ловушка — `seeded`.** В четырёх файлах (`kpi_group_api`, `payment_methods`, `yandex_pay_daily`, `branch_order`) локальный
  `client` зависит от `seeded`, и тесты, которые просят только `client`, **неявно получают посев данных**. Пример:
  в `test_kpi_group_api.py` `client` используют 33 теста, `seeded` называют лишь 15. Обычный conftest-`client(async_session)`
  их сломает (пустая БД). Варианты: (а) в этих файлах оставить тонкое переопределение
  `@pytest_asyncio.fixture async def client(seeded, client): return client` (проверить, что override фикстуры одноимённой из
  conftest работает в strict-режиме `asyncio_mode = strict` — для async-фикстур нужен `pytest_asyncio.fixture`), либо
  (б) модульный `pytestmark = pytest.mark.usefixtures('seeded')`. Проверить, что ни один тест этих файлов не использует
  `async_session` без желания иметь `seeded` (в `test_dashboard_routes_refactor.py` 4 теста берут `async_session` без `seeded` —
  там ничего подобного не нужно).
- **Порядок фикстур.** `client` должен зависеть от `async_session` (а не наоборот) и закрываться раньше сессии: проверить на
  тесте, где сессия коммитит перед запросом.
- `import api` инициализирует движок из `.env`; conftest импортирует его лениво — фикстура тоже (иначе тест без `.env` упадёт на
  сборе).
- Autouse-очистка не должна мешать тестам, которые намеренно оставляют подмену на время нескольких запросов в одном тесте:
  очистка идёт **после** теста.
- Не перенести `isolate_api_auth` (уже autouse): порядок autouse-фикстур внутри conftest важен — новая идёт после неё.
- Крупный `test_dashboard_api.py` (238 `override_db`) — в одном PR с задачей 20 (раскол файла) не мешать: сначала 14, потом 20.

## Готово, когда

- [ ] `--collect-only -q | tail -1` даёт то же число тестов, `.venv/bin/python -m pytest tests/ -q` зелёный, время не хуже
  (~144 с).
- [ ] `grep -c "async def override_db" tests/*.py` — только у тестов с нестандартными подменами; `dependency_overrides.clear()`
  вне `finally` не остаётся.
- [ ] Тест утечки подмен зелёный, а при временной порче фикстуры (убрать autouse-очистку) — красный.

## Не делать

- Не писать базовый класс, декоратор или «фабрику клиентов»; не переводить `TestClient` тесты.
- Не менять поведение тестов (данные, порядок) вместе с миграцией на фикстуру.
- Не переписывать за раз все 245 копий одним коммитом — по файлу.
