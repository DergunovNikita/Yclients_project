# 25. Сравнение по годам, топ услуг, параллельные запросы

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | M | средний | 17, 28 (шаг 9; шаги 1–8 — только после 17 или без неё) | DS-13, DS-15 |

## Проблема

Три связанных узла в `dashboard_service.py`:

1. **Читатели «Сравнения по годам» и товарных отчётов лежат не там, где используются.** `fetch_year_over_year_facts` (300 строк), `fetch_opz_year_facts` и `fetch_paid_goods_rows` вызываются только из `reports_finance.py` (`:317`, `:723`) и `reports_goods.py` (`:273`); внутри `dashboard_service.py` их никто не зовёт. Они раздувают модуль-бога и тянут за собой его приватные помощники.
2. **`fetch_top_services` (255 строк) — два запроса, слияние и 28-строчный комментарий, который наполовину журнал изменений.** Слияние строк в Python (чистое) не проверить без БД.
3. **Запросы «филиал» и «сотрудник» — параллельные копии.** Сумма строк сотрудников обязана равняться итогу филиала, а сумма филиалов — строке «Сеть» (AGENTS), но это держится на том, что два набора запросов случайно совпали по условиям:
   - `_goods_sales_metrics` (`:3359`, итог по филиалу) и запрос `goods_rows` внутри `_staff_fact_components_by_branch` (`:5140`–`:5165`) — **один и тот же** `select` (`-coalesce(amount)`, `coalesce(cost)`, `_goods_revenue_filters`, `cosmetics_goods_clause()`) с разницей только в `GROUP BY GoodTransaction.master_id`;
   - `_service_group_counts` (`:3266`) и `service_group_rows` (`:5168`–`:5189`) — **один и тот же** `select` (количество по активным KPI-группам) с разницей только в `GROUP BY Appointment.staff_id`.
   Добавленный в одну копию фильтр (новый маркер косметики, новое условие группы) не доедет до другой, и «KPI товаров» разойдётся со строкой филиала.
   Отдельно: чтение `PlanBranchSetting` одной строки филиала на период написано дважды — в `_plan_rules_for_branch` (`:5322`) и `_plan_metric_components_by_staff` (`:5378`). Третий `select(PlanBranchSetting)` в `_plan_settings_snapshot` (`:7197`) — **не копия**: он читает сразу несколько филиалов (`in_`), возвращает все строки; его не трогать.

## Где

- `fetch_year_over_year_facts` (`dashboard_service.py:2515`–`:2814`): 6 последовательных блоков запросов (визиты за год, визиты за месяц, первые визиты, услуги, прямые платежи, зависимости) заполняют два `defaultdict` (`annual`, `monthly`) и два словаря зависимостей. Блок зависимостей (`:2690`–`:2763`) строит фильтры вручную.
- `fetch_opz_year_facts` (`:3839`) — ОПЗ по годам и месяцам одним вызовом `_opz_events` на филиал; `fetch_paid_goods_rows` (`:3200`).
- `fetch_top_services` (`:2943`–`:3197`): `count_stmt` (штуки по строкам визитов), `paid_stmt` (оплаты по UNION ALL двух веток join'а), слияние ≈25 строк, сортировка с комментарием `:3169`–`:3196`.
- Вызывающие читатели: `reports_year_over_year.py` (два вызова `fetch_opz_year_facts` / `fetch_year_over_year_facts`, после задачи 28); `reports_goods.py:273`; тесты: `tests/test_postgres_integration.py:653`, `tests/test_manual_daily_rows.py:138`, `tests/test_opz_split.py:202,211`, `tests/test_dashboard_api.py:8734, 8967, 10664, 10667, 12859` (ОПЗ по годам) и `:13286, 13293` (платные товары).
- `fetch_top_services` зовут: `dashboard_routes.py` (3), `reports_services.py` (4), `dashboard_service.py` (2), тесты (≈15).
- Родственные охранные тесты: `test_year_over_year_query_count_does_not_grow_with_history_years` (`tests/test_dashboard_api.py:3278`), `tests/test_financial_join_equivalence.py` (UNION ALL эквивалентен OR-join), `tests/test_kpi_group_facts.py`, `tests/test_fired_staff_history.py:126` (`test_goods_kpi_tile_equals_the_branch_total_with_a_fired_barber`), `tests/test_dashboard_api.py:11157` (`test_manual_review_facts_keep_branch_total_equal_to_staff_rows`).

## Что сделать

Порядок коммитов: (1) тесты (см. ниже); (2) `_merge_top_services` и комментарий; (3) единые построители запросов (DS-15); (4) разбиение YoY на три читателя; (5) перенос трёх читателей к потребителям (**после** задачи 17 и, если она уже влита, задачи 28; шаг 5 — отдельный PR, чтобы откатываться независимо).

**A. `fetch_top_services`.**

1. `_merge_top_services(count_rows, paid_rows, *, group_by_staff, only_extra, limit) -> list[dict]` — вынести слияние (`row_key` → `counts_by_key`/`paid_by_key` → список словарей → сортировка → `[:limit]`) в чистую синхронную функцию над строками с атрибутами (`group_key, service_id, service_title, sold|revenue, service_count, branch_count` и при `group_by_staff` — `staff_id, staff_name, company_title`). `fetch_top_services` выполняет оба запроса и передаёт строки. Два построителя запросов — `_top_services_counted_stmt(...)` и `_top_services_paid_stmt(...)` — вынести, если после слияния функция всё ещё длиннее 120 строк; иначе оставить как есть (достаточно минимума).
2. Комментарий `:3169`–`:3196` свести к итоговому правилу (≤ 4 строк): «Порядок: по убыванию первичной метрики (`revenue`, затем `sold`; у `only_extra` наоборот), затем название по возрастанию, затем `service_id`; числа отрицаются, а не `reverse=True`, чтобы название шло по возрастанию (`А` перед `Я`). Конец списка `out[:limit]` зависит от тай-брейка; историю смены порядка искать в `git log -S`.» Хронику («measured across the payload matrix…») убрать.

**B. Единые построители запросов (DS-15).**

3. `_goods_sales_stmt(start, end, company_id, factual_at, *, by_master: bool)` — один `select`: столбцы `qty`/`revenue` как сегодня, при `by_master` — первым столбцом `GoodTransaction.master_id` и `group_by(GoodTransaction.master_id)`. `_goods_sales_metrics` берёт без группировки (`.one()`: агрегат без `GROUP BY` всегда возвращает одну строку, даже без данных), `_staff_fact_components_by_branch` — с группировкой и по-прежнему отбрасывает в Python строки с `master_id is None`.
4. `_service_group_stmt(start, end, company_id, factual_at, *, by_staff: bool)` — то же для `_service_group_counts` и `service_group_rows`: при `by_staff` добавляется `Appointment.staff_id` в столбцы и в `GROUP BY`; строки с `staff_id is None` отбрасываются там же, где сегодня (в Python).
5. `_plan_branch_setting(db, start, end, company_id) -> PlanBranchSetting | None` — две одинаковые `db.scalar(select(PlanBranchSetting).where(...))`. Кэшировать не нужно.
6. Тонкие читатели (`_goods_sales_metrics`, `_service_group_counts`, блоки в `_staff_fact_components_by_branch`) остаются: их результаты и имена снаружи не меняются.

**C. YoY.**

7. Разбить `fetch_year_over_year_facts` на три приватные корутины, каждая возвращает **обычные словари** (без `defaultdict` наружу): `_yoy_appointment_facts` (визиты за год и месяц, первые визиты; три первых блока), `_yoy_revenue_facts` (услуги и прямые платежи), `_yoy_dependencies` (диапазоны визитов, на которых держатся платежи). Сборка и итоговая сумма `revenue = service + goods + topup` — в тонкой `fetch_year_over_year_facts`, ключи и форма ответа прежние (`annual`, `monthly`, `appointment_dependencies: {annual, monthly}`).
8. **Фильтр зависимостей `dependency_filters` не заменять на `_service_paid_filters`.** Проверено: они **не идентичны** (в отличие от гипотезы аудита DS-13). Различия намеренные: зависимость охватывает и услуги, и прямые платежи без мастера (`or_` по двум компонентам `dependency_component`), компания ограничивается по `FinancialTransaction.company_id` (прямой платёж не имеет визита), а фильтр по сотруднику — составной (`or_` услуга сотрудника / прямой платёж). Общее с `_service_paid_filters` — условия `amount > 0`, окно по дню оплаты, **оба якоря** окна отчётности (платёж и визит) и `factual_at`; это место, где копия может разойтись. Поэтому — **тест, называющий намеренную разницу** (ниже), а не слияние. Опционально и только если выйдет проще, чем тест: вынести общий хвост (`amount > 0` + окно + два якоря + `factual_at`) в `_paid_window_filters(...)`, но не обязательно.

**D. Перенос (отдельный PR).**

9. После задачи 17 (фильтры и окна в `dashboard_filters.py`; приватные имена там становятся публичными) — перенести `fetch_year_over_year_facts` (+ три читателя из п. 7) и `fetch_opz_year_facts` в `reports_year_over_year.py` (его создаёт задача 28, шаг 1; **шаг 9 делается только после 28** — иначе переносить некуда), `fetch_paid_goods_rows` — в `reports_goods.py`. Эти функции внутри `dashboard_service.py` никто не зовёт (проверено `grep`), поэтому циклического импорта нет (`dashboard_service` не импортирует отчёты). На переходе — явные реэкспорты в `dashboard_service` (`from reports_finance import …` **нельзя**: получится цикл; поэтому реэкспорт не нужен — тесты в том же PR переключаются на новый модуль, список вызовов выше).
    Вместе с `fetch_opz_year_facts` переезжает `_widen_dependency` (`dashboard_service.py:3824`; AST: единственный пользователь — `fetch_opz_year_facts`). Задача 19 оставляет `fetch_opz_year_facts` в `dashboard_service` лишь потому, что в `opz_events` ему не место; тут он уходит к потребителю (`reports_finance`/`reports_year_over_year`) — противоречия нет, внутри `dashboard_service` его никто не зовёт (AST: `used by []`). Если 19 уже влита, читатели импортируют `_opz_events`/`_scope_opz_events`/`_first_visit_join` из `opz_events`, `_manual_opz_by_month` — из `manual_fact_values` (их публичные имена), `_appointment_company_ids` — по-прежнему из `dashboard_service`.
10. Обновить тесты (11 вызовов) на новый модуль; никакие `monkeypatch.setattr(dashboard_service, 'fetch_…')` на эти имена не стоят (проверено `grep`).

## Тесты (сначала)

1. **`tests/test_top_services_merge.py`** (юнит, без БД, строки `SimpleNamespace`) — до шага A1 вынос делается без смены тела, тест пишется против вынесенной функции:
   - строка есть только в `counts` / только в `paid` / в обоих (`sold`, `revenue`, `service_count = max`, `branch_count = max`, название берётся из `counts`, иначе из `paid`);
   - `only_extra=True`: ключи только из `counts`, счётчики `paid` не подмешиваются;
   - **ничья по выручке и по штукам**: две услуги с одинаковыми `revenue` и `sold` — порядок по названию по возрастанию, затем по `service_id` (пустое название — оба `service_id` разные; `service_id=None` читается как `-1`); тот же сценарий для `only_extra` (первичная метрика — штуки);
   - `limit` режет **после** сортировки; `limit=None` отдаёт всё;
   - `group_by_staff=True`: ключ `(staff_id, group_key)`, поля `staff_id`/`staff_name`/`company_title` в выдаче; одна услуга у двух сотрудников — две строки.
   Оговорка: при `group_by_staff` две строки с **полностью** одинаковыми `(primary, secondary, title, service_id)` (одна услуга у двух сотрудников с одинаковыми числами) идут в порядке итерации множества `counts_by_key.keys() | paid_by_key.keys()` — он зависит от хэша строки и меняется между запусками Python. Это **существующая** недетерминированность; тест не должен утверждать порядок таких полных ничьих (сравнивать как множество или добавить различие в числах). Не «чинить» добавлением `staff_id` в ключ сортировки в этой задаче (это меняет вывод); зафиксировать в PR и предложить владельцу.
2. **Инвариант «итог филиала = сумма строк сотрудников; сеть = сумма филиалов»** (`tests/test_branch_staff_fact_invariants.py`, эндпоинт `/dashboard/widget/plan_fact` или прямой `fetch_plan_fact` на SQLite): мир из двух филиалов, барберов с косметическими товарами (`cosmetics_goods_clause()` пропускает) и не косметическими (маркеры из `NON_COSMETICS_GOODS_MARKERS`), услуг в двух KPI-группах (одна с флагом допа), одной товарной операцией **без мастера** и одним визитом **без мастера**. Проверки: для каждой метрики `cosmo_qty`, `cosmo_sum`, коды групп и `extra_services_qty` — «итог филиала = сумма строк барберов + доля безмастерных строк», причём доля безмастерных равна заранее известной величине из засева (а не «сколько получилось»); итог «Сеть» = сумма строк филиалов. Тест остаётся навсегда: он защищает два запроса от расхождения. Эти проверки уже частично есть (`tests/test_fired_staff_history.py:126`, `tests/test_dashboard_api.py:11157`): новый тест добавляет косметику, группы и безмастерные строки.
3. **Намеренная разница фильтра зависимостей** (`tests/test_yoy_dependencies.py`, поверх `fetch_year_over_year_facts(...)['appointment_dependencies']`): (а) платёж за услугу, визит которого раньше начала окна отчётности филиала, **не** расширяет диапазон зависимости (комментарий в коде: иначе «пустел бы» год открытия); (б) прямой платёж без мастера, привязанный к визиту, **расширяет** диапазон (это отличие от `_service_paid_filters`); (в) платёж за услугу несостоявшегося визита (`attendance != COMPLETED`) не расширяет; (г) при фильтре по сотруднику диапазон строится по его услугам и по платежам без мастера. Сегодня `appointment_dependencies` в тестах не упоминается вовсе (`grep` пуст) — это дыра в маскировании покрытия «Сравнения по годам» (AGENTS «ОПЗ в сравнении по годам»).
4. Остаются зелёными без правок: `test_year_over_year_query_count_does_not_grow_with_history_years` (`tests/test_dashboard_api.py:3278`), `tests/test_financial_join_equivalence.py`, `tests/test_kpi_group_facts.py`, `tests/test_opz_split.py`, `tests/test_reports_services.py`, `tests/test_reports_finance_goods_feedback.py`, `tests/test_postgres_integration.py::…year_over_year` (на PG, `TEST_DATABASE_URL`).
5. **Золотой прогон** (`scripts/report_payload_snapshot.py`, `:8020` → `:8021`) после каждого коммита: отчёты `year_over_year`, услуги (`top_services` и производные), товары (`goods_dynamics`), Обзор (топ услуг, допуслуги), План/факт («KPI товаров», колонки групп). Слепые зоны прогона: роли, деньги, POST; `--compare` показывает 20 расхождений — сохранить `--out` и разобрать.

## Подводные камни

- **AGENTS «ОПЗ в сравнении по годам»:** покрытие года и месяца сертифицируют только `appointments_detail` и `financial_transactions_detail` (`YOY_SOURCES` в `reports_finance.py`); `goods_transactions_detail` YoY не читает; проверка зависимостей прячет только ОПЗ (не выручку и визиты), дописывает пробел в `missing_components` и переводит месяц в `partial`; зависимость может уходить в соседний месяц и в прошлый год (визит 31 декабря). Форма `appointment_dependencies` — `{'annual': {год: {company_id: (с, по)}}, 'monthly': {год: {месяц: {company_id: (с, по)}}}}` — не менять.
- **Окно отчётности — два якоря** (AGENTS «Окно отчётности филиала»): выручка по услугам режется и по визиту, и по оплате, чтобы числитель и знаменатель среднего чека остались по одну сторону отсечки. Любой путь, суммирующий выручку услуг, обязан применять оба; `_service_paid_filters` — источник правды. Не терять якорь визита в фильтре зависимостей (п. 8).
- **UNION ALL двух веток join'а** (`_financial_appointment_branches_union`) требует **несгруппированного** `select`: `service_count`/`branch_count` в `paid_stmt` — `COUNT(DISTINCT …)` над столбцами, которые не принадлежат одному филиалу, поэтому предварительная агрегация по веткам задвоит счёт. Не оптимизировать «заодно».
- **Тай-брейк сортировки топа услуг** — отрицание чисел вместо `reverse=True` намеренно меняло порядок ничьих (название по возрастанию). Сохранить дословно: на границе `out[:limit]` может поменяться услуга последнего места.
- **Режимы `only_extra`:** список ключуется только строками подсчёта (оплата без счёта не показывается) и упорядочен «сначала штуки, потом выручка» — обратно простому списку; `paid_counts = None` для `only_extra` (счётчики из оплаты не подмешиваются).
- **`group_by_staff` и атрибуция:** сотрудник — `Appointment.staff_id` (так считает `_staff_rows`); выручка «сотрудник × услуга» только из `fetch_top_services(group_by_staff=True)`, сумма обязана равняться выручке услуг Обзора (AGENTS, «Название услуги по платежу идёт через `Appointment.id`»).
- **Кэш компиляции SQLAlchemy.** `by_master`/`by_staff` — Python-флаги, меняющие структуру `select`; разные структуры — разные кэш-ключи, это нормально. Но флаг не должен попасть внутрь выражения так, чтобы два разных запроса поделили один скомпилированный текст (не использовать `literal`-условие вместо ветвления).
- **Агрегат без `GROUP BY`:** `.one()` в `_goods_sales_metrics` опирается на то, что такой `select` всегда возвращает одну строку; при `by_master=True` строк может не быть вовсе.
- **Планировщик PostgreSQL.** Десятки `LIKE` под `OR` на базе со статистикой дают катастрофические планы (AGENTS, «Маркеры счетов…»): `cosmetics_goods_clause()` и `_TitleContains` не трогать; при переносе проверить время запросов на локальной копии **после `ANALYZE`** (`./scripts/local-db-refresh.sh` делает его сам) и сравнить несколько прогонов подряд (авто-вакуум может переключить план).
- Круговые импорты: читатели переезжают в модули отчётов, которые уже импортируют `dashboard_service`; обратного импорта быть не должно. Они зовут приватные помощники (`_appointment_company_ids`, `_opz_events`, `_first_visit_join`, `_service_paid_filters`, `_direct_*`, `_financial_appointment_branches_union`) — после задачи 17 это публичные имена `dashboard_filters`/`dashboard_service`; до неё перенос шага 9 не начинать.
- Монки-патчи: цель патча — модуль, который читает имя; перенос читателей не должен оставить тест, патчащий старое место (`grep` по `monkeypatch.setattr(dashboard_service,` перед шагом 9).
- Задача 28 (`reports_finance` на три модуля) трогает те же файлы: порядок решён: **сначала 28, затем п. 9 в `reports_year_over_year.py`** (имя модуля — как в задаче 28; `reports_yoy.py` не заводить). Шаги 1–8 (тесты, слияние топа услуг, построители, разбиение YoY на три корутины) от 28 не зависят и могут идти раньше.

## Готово, когда

- [ ] Новые тесты (`test_top_services_merge`, инвариант филиала/сотрудников, зависимости YoY) зелёные на `44b924a` и после каждого коммита.
- [ ] `.venv/bin/python -m pytest tests/ -q` зелёный; `.venv/bin/ruff check .` чист; PG-прогон `tests/test_postgres_integration.py` зелёный.
- [ ] `grep -n "def _goods_sales_stmt\|def _service_group_stmt\|def _plan_branch_setting" dashboard_service.py` — по одному определению; `grep -c "cosmetics_goods_clause()" dashboard_service.py` не больше прежнего (одно использование в построителе).
- [ ] `fetch_top_services` ≤ 150 строк; комментарий про тай-брейк ≤ 4 строк.
- [ ] После шага 9: `grep -n "def fetch_year_over_year_facts\|def fetch_opz_year_facts\|def fetch_paid_goods_rows" dashboard_service.py` — пусто; `dashboard_service.py` заметно короче (YoY ≈300 строк, читатель ОПЗ, платные товары); золотой прогон — без расхождений.
- [ ] Если в AGENTS.md упомянуты пути этих функций — обновить (`grep -n "fetch_year_over_year_facts\|fetch_paid_goods_rows\|fetch_opz_year_facts" AGENTS.md`).

## Не делать

- Не заменять `dependency_filters` на `_service_paid_filters` — условия разные (см. п. 8); без теста зависимостей любая «унификация» молча ломает маскирование покрытия.
- Не добавлять кэш или «общий движок фактов» поверх запросов филиала и сотрудника: нужен один построитель `select`, не слой.
- Не объединять `_goods_sales_metrics` и `_staff_fact_components_by_branch` в один запрос: филиальный итог считает и безмастерные строки, сотрудники — нет (так задумано, разница объясняет «кроме услуг без мастера» в AGENTS).
- Не менять сортировку топа услуг и не добавлять `staff_id` в ключ «заодно».
- Не трогать `_plan_settings_snapshot` (`select(PlanBranchSetting)` по нескольким филиалам) — это не копия.
- Не переносить функции раньше задачи 17 и не оставлять реэкспорты (цикл импортов): тесты переключаются в том же PR.
