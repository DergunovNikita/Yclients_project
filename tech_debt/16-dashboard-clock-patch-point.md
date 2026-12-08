# 16. Одна точка заморозки часов дашборда

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | S | низкий | — | DS-3 |

## Проблема

«Сейчас» дашборда — `factual_now()` (`dashboard_service.py:948`, три строки: `return utcnow()`, где `utcnow` импортирован **по имени** из `clock`). Тесты замораживают время так: `monkeypatch.setattr(dashboard_service, 'factual_now', …)` — **10 мест в 5 файлах** (список ниже) плюс 49 мест, патчащих соседний шов `dashboard_reports._report_now`. Патч подменяет атрибут *модуля `dashboard_service`*, и работает он только для кода, который находит имя `factual_now` в этом модуле при вызове. Отсюда две беды:

1. **Уже сегодня**: `kpi_group_admin.py:24` делает `from dashboard_service import factual_now` (привязка по имени при импорте), и `save_service_management` (`kpi_group_admin.py:484`, `now: datetime = factual_now()` — штамп `updated_at` членства и `mutation_updated_at` в ответе) читает часы, которые ни один тест заморозить не может.
2. **После любого раскола модуля** (задачи 17, 19): 17 вызовов внутри `dashboard_service` (14 раз `factual_at = factual_at or factual_now()` и 3 прямых; плюс `factual_branch_date` на `:959`; строки `:2194, :2234, :2835, :2967, :3210, :4496, :4688, :5035, :5075, :6378, :6444, :6531, :6621, :6655, :7776, :8601, :8849`) уедут в новые модули, где имя `factual_now` — уже их собственное, и патч `dashboard_service.factual_now` их **молча не достанет**. Тесты не упадут громко: они начнут зависеть от реальной даты (и «позеленеют» или «покраснеют» в зависимости от того, какой сегодня день месяца — как раз те, что проверяют «месяц-к-дате», границу 00:00–03:00 МСК и 1 января).

Решение: у часов дашборда одна точка подмены, не зависящая от того, в каком модуле лежит вызывающий код, — `clock.utcnow`, читаемая в момент вызова.

## Где

- `factual_now` (`dashboard_service.py:948`) — единственное определение; `from clock import utcnow` (`dashboard_service.py:46`) в этом модуле больше ни для чего не нужен (проверено: других обращений к `utcnow` в файле нет).
- `clock.py` — `utcnow()` (наивный UTC; AGENTS.md, «Структура», строка про `clock.py`).
- Потребители `factual_now` из других модулей: `dashboard_routes.py:1578`, `report_usage.py:149`, `yandex_pay_daily.py:301, :452`, `payment_methods.py:205, :333` — все через атрибут `dashboard_service.factual_now()` (после правки продолжают работать как есть); `dashboard_reports.py:33` (`_report_now`, см. «Не делать»); `kpi_group_admin.py:24, :484` — по имени (чиним).
- Патчи `factual_now` в тестах (все `monkeypatch.setattr(dashboard_service, 'factual_now', …)`):
  - `tests/test_dashboard_api.py:5040` (`ticking_clock` — тикающие часы, считает вызовы), `:9047`, `:9053`, `:10306`, `:10311`;
  - `tests/test_payment_methods.py:47` (autouse-фикстура `frozen_login`), `:1142` (хелпер `_at`);
  - `tests/test_yandex_pay_daily.py:49` (autouse-фикстура `frozen_login`);
  - `tests/test_reports_services.py:23` (autouse-фикстура `frozen_now`, рядом патч `_report_now`);
  - `tests/test_set_reporting_window.py:97`.
- Остальные `monkeypatch.setattr(dashboard_service, …)` в тестах — не про часы: `yclients_analytics.fetch_record_stats` (13 мест), `OPZ_SURVIVOR_ID_LIMIT`, `_stored_manual_facts` (2), `_extra_service_revenue_by_staff` — они разбираются в задаче 19.

## Что сделать

Порядок: один PR, два коммита.

**Коммит 1 — фикстура и характеризационные тесты (код продукта не трогаем).**

1. В `tests/conftest.py` добавить фикстуру (рядом с `isolate_api_auth`; **не autouse**):

   ```python
   @pytest.fixture
   def freeze_now(monkeypatch):
       """Freeze the dashboard clock: `freeze(datetime)` or `freeze(callable)` for a ticking clock."""
       def freeze(moment):
           monkeypatch.setattr(clock, 'utcnow', moment if callable(moment) else (lambda: moment))
       return freeze
   ```
   (`import clock` в conftest; в conftest уже есть `from clock import utcnow` — это имя фикстура не трогает.)
2. Написать тесты «сначала красные» (см. «Тесты») — они падают на старом коде.

**Коммит 2 — правка и перевод патчей.**

1. `factual_now()` читает часы в момент вызова:

   ```python
   import clock
   ...
   def factual_now() -> datetime:
       """Wall clock every dashboard surface treats as 'now'."""
       return clock.utcnow()
   ```
   Строку `from clock import utcnow` из `dashboard_service.py` убрать (иначе ruff `F401`).
2. `kpi_group_admin.py`: заменить `factual_now,` в блоке импорта из `dashboard_service` — оставить, но теперь это не ловушка: имя привязано к функции, а функция читает `clock.utcnow` в момент вызова, поэтому заморозка `clock.utcnow` достаёт и сюда. Дополнительно (решение «в том же файле одни часы»): строки `now = utcnow()` в `create_group` (`:138`) и `update_groups` (`:222`) заменить на `factual_now()` и убрать `from clock import utcnow` из файла. Это не меняет поведение в проде (`factual_now()` = `utcnow()`), но убирает вторые часы в одном модуле.
3. Перевести 10 мест патча на `freeze_now`:
   - файлы с autouse-фикстурой (`test_payment_methods`, `test_yandex_pay_daily`, `test_reports_services`): `def frozen_login(monkeypatch, freeze_now): freeze_now(FROZEN_NOW); monkeypatch.setattr(auth_deps, …)`;
   - `test_payment_methods._at(monkeypatch, moment)` → `_at(freeze_now, moment)` и поправить вызовы (параметр теста `monkeypatch` в этих тестах, возможно, нужен и для другого — проверять по месту);
   - `test_dashboard_api.py:5040` — `freeze_now(ticking_clock)` (вызываемый объект поддержан фикстурой);
   - `test_set_reporting_window.py:97` — тест синхронный, фикстура подходит.
4. В AGENTS.md («Структура», строка про `clock.py`, ~`:40`) дописать: дашборд берёт «сейчас» из `factual_now()` → `clock.utcnow` в момент вызова; тесты замораживают `clock.utcnow` фикстурой `freeze_now`; модули, которые импортируют `utcnow` по имени (`from clock import utcnow` — синк, auth, `portal_audit`, `dashboard_routes`), **не заморожены намеренно**.

## Тесты (сначала)

Новые (красные на старом коде, зелёные после правки), класть в `tests/test_kpi_group_api.py` и рядом с тестами `factual_branch_date`:

- `test_factual_now_follows_the_clock_it_is_called_with` — `freeze_now(datetime(2026, 3, 1, 9, 0))`; `assert dashboard_service.factual_now() == datetime(2026, 3, 1, 9, 0)`; затем `freeze_now(lambda: …другой момент…)` — ответ меняется (ловит возврат к привязке по имени).
- `test_service_membership_stamp_uses_the_dashboard_clock` — `PATCH`/`save_service_management` одной услуги при замороженном `clock.utcnow`; `mutation_updated_at` ответа и `KpiGroupService.updated_at` равны замороженному моменту (ловит именно баг `kpi_group_admin`; сценарий сида — по образцу существующих тестов этого файла и `tests/kpi_helpers.py`).
- Существующие, которые обязаны остаться зелёными без изменения смысла: `test_dashboard_bundle_cuts_every_metric_block_at_one_moment` (`:5031`; считает число обращений к часам — он остаётся валидным, потому что обращения идут только через `factual_now`), `test_manual_fact_entry_keys_follow_the_branch_month` (`:10283`), `test_manual_opz_counts_only_whole_or_running_months` (`:8978`), весь `test_payment_methods.py`, `test_yandex_pay_daily.py`, `test_reports_services.py`, `test_set_reporting_window.py`.
- Проверка «ничего не потеряли»: перед правкой `grep -rn "'factual_now'" tests | wc -l` = 10, после = 0.

## Подводные камни

- **`from clock import utcnow` не заморожен — и это нужно.** Заморозка `clock.utcnow` достаёт только тех, кто зовёт `clock.utcnow()` через модуль. Модули с `from clock import utcnow` (`auth_sessions`, `auth_service`, `auth_deps`, `portal_audit`, `dashboard_routes:39` — штампы `updated_at` метрик видимости, `sync_*`, `yclients_credentials`, `onboarding_routes` …) остаются на реальных часах. Для JWT и сессий это спасение: заморозь мы их, access-токены тестов «протухли» бы или не истекали. Проверено: **в пути дашборда по имени привязаны только** `dashboard_routes.py` (две записи `updated_at`) и `kpi_group_admin.py:138/:222` (после п. 2 — тоже на `factual_now`). Тесты, которым нужна заморозка синка (`tests/test_sync_pipeline.py:781`, `test_sync_upsert_equivalence.py:296`), патчат `sync_pipeline.utcnow` — их не трогаем.
- **Не делайте фикстуру autouse в conftest.** `scripts/seed_demo.py:118, :151` зовёт `clock.utcnow()` через модуль (`test_seed_demo.py`): глобальная заморозка сломала бы его случайно. Подключается явно, как сейчас подключены три autouse-фикстуры в файлах.
- **Если кто-то позже напишет `import clock` и `clock.utcnow()` в коде аутентификации**, любой тест с `freeze_now` заморозит и его. Правило в AGENTS.md (п. 4) эту связь фиксирует.
- **Счётчик тиков.** В `ticking_clock` (`:5040`) тест считает обращения: теперь они считаются на `clock.utcnow`, а не на `factual_now`. Число обращений то же, пока в пути `/dashboard/bundle` нет других вызовов `clock.utcnow()` через модуль (их нет: проверено grep-ом по `clock.utcnow` — только `scripts/seed_demo.py`).
- **Порядок в тесте.** `monkeypatch` откатывает `clock.utcnow` в конце теста; тесты, использующие `freeze_now` дважды в одном теле (`:9047`→`:9053`, `:10306`→`:10311`), перезаписывают подмену — это так и задумано.
- Не путать с `factual_branch_date(factual_at=None)` — она зовёт `factual_now()` сама, подмена достаёт и её.
- `dashboard_reports._report_now` — отдельный шов (см. ниже), он остаётся рабочим: внутри вызывает `dashboard_service.factual_now()`, то есть тоже следует `clock.utcnow`, если тест не подменил его самого.

## Готово, когда

- [ ] `grep -rn "'factual_now'" tests` — пусто; `grep -n "from clock import utcnow" dashboard_service.py kpi_group_admin.py` — пусто.
- [ ] `.venv/bin/python -m pytest tests/test_dashboard_api.py tests/test_payment_methods.py tests/test_yandex_pay_daily.py tests/test_reports_services.py tests/test_set_reporting_window.py tests/test_kpi_group_api.py` зелёные; полный `.venv/bin/python -m pytest` и `.venv/bin/ruff check .` зелёные.
- [ ] Два новых теста красные на коммите 1 без правки и зелёные после коммита 2.
- [ ] AGENTS.md: строка про `clock.py` дополнена правилом заморозки.
- [ ] Золотой прогон не нужен (ответы API не меняются).

## Не делать

- **Не убирать шов `_report_now` и не переводить его 49 патчей** (46 в `test_dashboard_api.py`, 2 в `test_reports_finance_goods_feedback.py`, 1 в `test_reports_services.py`) на `freeze_now` в этой задаче. Шов живёт в `dashboard_reports`, который при расколе `dashboard_service` остаётся на месте, поэтому он не мешает; его перевод — отдельная, чисто механическая правка на 49 мест без выигрыша для раскола. Если захочется — потом, одной заменой.
- Не вводить «сервис времени», класс `Clock`, DI и параметр `now` в десятки сигнатур. `factual_at` уже протянут аргументом там, где он нужен.
- Не менять `clock.utcnow` на aware-время и не трогать соглашение «наивный UTC» (AGENTS.md: все `DateTime`-колонки).
- Не заменять `from clock import utcnow` на `import clock` в остальных модулях: заморозка auth и синка тестам не нужна и опасна.
