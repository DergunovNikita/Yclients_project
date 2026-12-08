# 21. `fetch_plan_fact` и `fetch_summary` без копий

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | M | средний | 18 | DS-6, DS-8 |

## Проблема

`fetch_plan_fact` (`dashboard_service.py:8815`, 346 строк) — это два независимых тела в одной функции, выбранных по `if company_id is not None:`: вид одного филиала (≈100 строк) и сетевой/«штатный» вид (≈170 строк). Следствия:

- шапка ответа (`period`, `plan_period`, `metrics`, `metric_sets`) собирается **три раза**: в «пустом» ответе (филиал не найден), в ответе одного филиала и в сетевом;
- конвейер ручных фактов филиала — `_fact_metric_components` → `_administrator_role_periods_by_company` → `_countable_manual_months` → `_manual_fact_values_for_role_periods` (отзывы) → то же для ОПЗ → `_apply_manual_opz` — написан дважды: в `_branch_row_and_diagnostics` (`:8701`, один филиал) и в сетевом теле (на всех филиалах);
- блок «слить периоды администраторов → `_staff_schedule_coverage_diagnostic` → добавить в `diagnostics`» тоже написан дважды (там же).

Цена: каждое правило владельца (вид по роли, группа сотрудников, `staff_without_rows`, `include_branch_row`) правится в двух телах, и правка в одном легко оставит второе расходиться с первым — тогда строка филиала в виде одного филиала и строка того же филиала в сетевом виде покажут разные факты (AGENTS: «сетевая строка — сумма строк филиалов»).

`fetch_summary` (`:2223`, 290 строк): строки до `return` только собирают данные (все `await`, по два окна) и считают скаляры, а `return` — словарь-литерал на ≈105 строк из ≈25 локальных. Его не прочесть и не проверить по частям; чистую часть (форму ответа) можно вынести без единого запроса.

## Где

- `fetch_plan_fact` (`dashboard_service.py:8815`) — тело «один филиал» (`if company_id is not None:`, с `empty = {...}` внутри), тело «сеть/штат» ниже по тексту.
- `_branch_row_and_diagnostics` (`dashboard_service.py:8701`) — копия конвейера ручных фактов и диагностик расписания для одного филиала. Единственный вызов — из `fetch_plan_fact`.
- `_filter_groups_by_level`, `_staff_without_rows`, `staff_filter_echo` (`:8758`–`:8812`) — уже вынесены, не трогать.
- `fetch_summary` (`dashboard_service.py:2223`) — фаза сбора до `cur_opz_pct`, затем литерал ответа; комментарий-хроника про `create_task` (`:2338`–`:2349`, 12 строк).
- Вызывающие `fetch_plan_fact`: `dashboard_routes.py:1088` (`include_branch_row=ctx.full_access or ctx.role in STAFF_VIEW_ROLES`), `reports_team.py:53` (`for_ratings=True`, `include_branch_row=staff_id is None`), 11 тестовых файлов (≈90 вызовов; прямые, без HTTP). Вызывающие `fetch_summary`: `dashboard_routes.py` (1), `dashboard_service.py` (2), 14 тестовых файлов.

## Что сделать

Порядок коммитов: (1) характеризационные тесты (зелёные на старом коде); (2) `fetch_summary`; (3) общие куски `fetch_plan_fact`; (4) разрез на два тела. После каждого — весь `tests/test_dashboard_api.py` и золотой прогон.

**A. `fetch_plan_fact`.**

1. `_plan_fact_header(start, end, plan_start, plan_end, catalog) -> dict` — четыре общих ключа. **Порядок ключей в ответе нельзя менять** (FastAPI отдаёт JSON в порядке вставки; фронт и снимок-прогон читают словарь, но порядок виден в сыром ответе). Сегодня `period`/`plan_period` стоят первыми, а `metrics`/`metric_sets` — после `selected_staff_plan`/`parent_group` (в виде одного филиала) или сразу после `view_scope` (в сетевом). Поэтому хелпер возвращает **два** маленьких словаря-половины, либо вызывающий собирает ключи в прежнем порядке: `{**_period_keys(...), 'view_scope': ..., ..., **_metric_keys(catalog), ...}`. Не пытайтесь «заодно выровнять» порядок — это изменение поведения.
2. `_branch_manual_facts(db, start, end, branch_ids, factual_at) -> tuple[role_periods_by_company, reviews_by_company, manual_opz_by_company]` — роли администраторов по месяцам, `legacy_manual_months = _countable_manual_months(...)` и два вызова `_manual_fact_values_for_role_periods` (`REVIEWS_QTY_CODE`, `OPZ_QTY_CODE`). Использовать и в `_branch_row_and_diagnostics` (`[branch_id]`), и в сетевом теле (`company_ids`). Две строки применения (`fact[REVIEWS_QTY_CODE] = reviews.get(id, 0.0)` и `_apply_manual_opz(fact, manual_opz.get(id, 0.0))`) — отдельная `_apply_branch_manual_facts(fact, reviews, manual_opz, branch_id)`: порядок «сначала отзывы, потом `_apply_manual_opz`» обязателен (`_apply_manual_opz` пересчитывает `opz_pct`).
3. `_schedule_diagnostics(db, start, end, branch_ids, titles_by_id, role_periods_by_company, factual_at) -> list[dict]` — для каждого филиала: `_merge_date_periods(...)` по периодам всех ролей администратора, пусто → пропуск, иначе `_staff_schedule_coverage_diagnostic`, не-`None` → в список. В виде одного филиала к результату **предварительно** дописаны `_client_fact_diagnostics(branch_id, groups)` — оставить это в `_branch_row_and_diagnostics`: `diagnostics = _client_fact_diagnostics(...) + await _schedule_diagnostics(...)` (клиентские — первыми; в сети их нет вовсе).
4. Разрез: `_plan_fact_single_branch(...)` (в т. ч. «пустой» ответ — филиал не найден/ушёл) и `_plan_fact_network(...)`. В `fetch_plan_fact` остаётся преамбула (нормализация `staff_group`/`staff_id`/`staff_position_ids`, `fetch_branches` + `branches_not_yet_left`, выбор `selected_staff`, `company_id = -1`, `_resolve_plan_period`, `metric_catalog`, `_plan_metric_components_by_company`) и диспетчер. Параметры тел — именованные, без `**kwargs`. Хелпер «хвост» (`level_filter`, `staff_filter`, `staff_without_rows`, `staff_leaderboards`) у двух тел **не одинаков** (в одном филиале `branch_groups=[parent_group] if … and staff_id is None`, `chosen_ids` из `selected_staff`) — не сливать, пока тест не зафиксирует обе формы.
5. `_branch_row_and_diagnostics` после п. 2–3 уменьшится вдвое; оставить как есть по имени (его могут искать по истории).

**B. `fetch_summary`.**

6. `_summary_payload(*, start, end, prev_dr, current_service_scope, cur, prev, cur_average_check, prev_average_check, cur_extra, prev_extra, opz_numbers…, opz_split, client_frequency, client_recency_metrics, administrator_personal, appointments_breakdown) -> dict` — чистая синхронная функция без `db`. Скаляры вида `cur_avg_total`, `cur_avg_services`, `cur_opz_pct` считаются внутри неё из блоков (они чистые), `await`-фаза остаётся в `fetch_summary` целиком (пары `cur`/`prev` не прятать в `_both(...)` — аудит сознательно против: скрывает код).
7. Денежные ключи остаются **явными списками**: `**{key: cur_average_check[key] for key in AVERAGE_CHECK_SUMMARY_KEYS}` и перечисленные поля `revenue` — AGENTS («Недоступный блок убирается…»: новое денежное поле блока скрыто по умолчанию, потому что `_hide_summary_financials` работает по явному списку `REVENUE_BLOCK_COUNT_FIELDS`). Не заменять литерал циклом по ключам.
8. Комментарий `:2338`–`:2349` сократить до трёх строк с причиной («почему»): «Awaited inline: one AsyncSession is one connection, a concurrent `create_task` on it raises `InvalidRequestError` (reproduced on a copy of prod); aiosqlite tests cannot catch a regression.» Вес хроники («657 мс против 31 мс») убрать, она ничего не защищает.

## Тесты (сначала)

Характеризационный тест `tests/test_plan_fact_characterization.py` — **до** любого переноса, зелёный на коде `44b924a`.

*Как хранить эталон.* Две честные дешёвые схемы:
- (а) сравнивать «старую» и «новую» реализацию в одном прогоне — требует оставить копию старого `fetch_plan_fact` в тестах (≈350 строк мёртвого кода), хрупко и дорого;
- (б) **JSON-снимок, снятый старым кодом и закоммиченный в том же PR** (`tests/data/plan_fact_<сценарий>.json`) — выбираем его: дешёвый, не требует копии кода, и тест остаётся валидным после рефакторинга.

Снимок временный: он фиксирует форму «как сегодня» и сломается при любом законном изменении вывода. Поэтому — переменная окружения `PLAN_FACT_SNAPSHOT_UPDATE=1` перезаписывает файлы (при обычном запуске тест только читает), а в PR-описании фиксируется: «файлы `tests/data/plan_fact_*.json` не менялись в коммитах 2–4». После слияния снимок можно оставить (тест дешёвый) или удалить вместе с задачей 37; решение за владельцем, по умолчанию оставляем.

*Что сравнивает.* Полный словарь ответа (`json.dumps(..., sort_keys=False, ensure_ascii=False, default=str)` → список ключей верхнего уровня **и** содержимое — порядок ключей проверяем отдельным `assert list(payload) == snapshot_keys`). Параметризация {один филиал, сеть} × {обычный; `for_ratings=True`; `staff_position_ids`; группа сотрудников (`staff_id=frozenset({a, b})`); `include_branch_row=False`}, плюс «пустые» случаи: неизвестный `company_id` (`company_id=999`, как `tests/test_dashboard_api.py:15479`) и `staff_id`, которого нет в скоупе (`company_id = -1` внутри). Итого 12 сценариев.

*Мир.* Один засев (две точки, у первой — барбер уровня A, барбер уровня B, два администратора со сменой роли внутри месяца, ручные отзывы/доп. ОПЗ в дневных строках и в legacy-месяце, график смен, план и правила филиала; у второй — один барбер). Собрать из уже существующих помощников: `tests/test_staff_levels.py` (`_seed_branches`, `_march_plan_role`), `tests/test_administrator_overview.py`, `tests/test_manual_daily_rows.py`, `tests/kpi_helpers.py`. Фиксированные `factual_at` и месяц целиком в прошлом (`factual_at` — это `now()`, окно с сегодняшним днём само растёт между прогонами; см. AGENTS «Сопоставление визита со сменой»). Тест вызывает `fetch_plan_fact` напрямую, а не через HTTP: так он видит все ключи (роутер потом редактирует деньги).

*Что он ловит:* порядок и состав ключей трёх шапок, строку «Сеть» = сумма строк филиалов, расхождение строки филиала между видом одного филиала и сетевым, `staff_without_rows`, `level_filter`/`staff_filter`, пропавшие диагностики расписания.

Дополнительно (дёшево, без снимка): инвариант «строка филиала в виде одного филиала = строка того же филиала в сетевом виде» (по `metrics[*].fact`) — этот тест остаётся навсегда и защищает от возврата копий.

Уже существующие, которые обязаны остаться зелёными без правок: весь `tests/test_dashboard_api.py`, `tests/test_staff_levels.py`, `tests/test_administrator_overview.py`, `tests/test_manual_daily_rows.py`, `tests/test_portal_mirror_staff.py`, `tests/test_opz_split.py`; относительная защита по запросам `test_plan_fact_staff_query_count_does_not_grow_with_staff_count` (`tests/test_dashboard_api.py:4950`) и `test_administrator_role_periods_cost_the_same_queries_for_one_branch_or_many` (`tests/test_dashboard_service_w3.py:184`).

Для `fetch_summary` отдельный снимок не нужен: ответ уже закреплён сотнями прямых вызовов и золотым прогоном (`/bundle`); в коммит 2 добавить только один тест «`list(summary)` — ключи верхнего уровня и порядок ключей `revenue`/`visit_metrics`/`average_check` равны снятым со старого кода» (структурная проверка, без значений), чтобы порядок вложенных словарей не уехал.

Золотой прогон (`scripts/report_payload_snapshot.py`, `:8020` старый код → `:8021` worktree) после каждого коммита; помнить о слепых зонах (роли, деньги, POST, блоки сравнения; `--compare` показывает только 20 расхождений — сохранить `--out` и разобрать).

## Подводные камни

- **Порядок ключей** — см. п. 1. Dict-сравнение в тестах порядок не видит, JSON и фронт — видят порядок только косвенно, но снимок обязан его проверять.
- **`await _company_timezone_names(db, company_ids)` до цикла по филиалам** (сетевое тело) — прогревает кэш `db.info['company_timezone_names']`; без него `_opz_events` ищет часовой пояс отдельным запросом на каждый филиал. Тест-охрана — `test_plan_fact_staff_query_count_does_not_grow_with_staff_count`: он считает `SELECT` и допускает рост +1 при росте сотрудников с 2 до 22, но **не** ловит рост по числу филиалов; поэтому добавить в характеризационный тест сравнение числа запросов сети на 1 и на 3 филиала (относительно, без констант).
- **Список филиалов для персонала:** сетевое тело считает ОПЗ и факты по `staff_company_ids` (филиалы участников группы), а диагностики расписания — по `company_ids` (все). При `staff_view` роли пусты и диагностик нет, но при вынесении `_schedule_diagnostics` не подменять один список другим.
- **`role_periods_by_company` существует только при `not staff_view`.** Заготовка `{}` в сетевом теле — часть логики (виды «роль» и «группа» не показывают диагностик); вынесенная функция обязана принимать пустой словарь.
- **AGENTS «Личная роль не получает уровня филиала»:** при `include_branch_row=False` в ответе нет `parent_group` и диагностик, запросы под них **не выполняются** (итоги филиала раскрыли бы то, что прячет зажим). Тело «один филиал» вызывает `_branch_row_and_diagnostics` только при `include_branch_row and not staff_view`; сохранить условие и проверить в сценарии `include_branch_row=False`, что в ответе нет `parent_group` и `diagnostics == []` (снимок это уже фиксирует); число запросов сравнить вручную на старом и новом коде.
- **AGENTS «Обзор выбранного администратора»:** `fetch_summary` и `_administrator_personal_block` возвращают `cur_manual_opz`/`prev_manual_opz` обратно в вызывающего (администратор — ручная добавка входит в `opz_qty`/`opz_pct`); `_summary_payload` получает их **после** этой подмены. `administrator_personal` кладётся в ответ только при выбранном администраторе: `**({'administrator_personal': …} if … is not None else {})` — не заменять `None`-значением.
- **`plan_rules`:** `None` при `for_ratings` (запрос не делается) и в сетевом виде штата; в «пустом» ответе тоже `None`. Выражение `await _plan_rules_for_branch(...)` стоит внутри литерала: при выносе литерала в функцию оно должно остаться до неё (после `extra_revenue_result`), иначе поменяется порядок запросов.
- **`staff_leaderboards`**: `branch_groups` в двух телах считаются по-разному (см. п. 4). `extra_revenue_available` = «запрос делался», а не «непустой результат».
- Кэши `db.info` не затрагиваются: задача про форму, а не про запросы. Следить, что число запросов `fetch_plan_fact` не меняется (сравнить `before_cursor_execute` на старом и новом коде на сценариях снимка).
- Монки-патчи: тесты патчат `_extra_service_revenue_by_staff` (`tests/test_dashboard_api.py:4719`) на модуле `dashboard_service`; пока всё лежит в одном модуле, это работает. Если задача 18/19 успела перенести часть — патчить определяющий модуль.
- `fetch_plan_fact` вызывается напрямую и из `reports_team.py` — сигнатура и значения по умолчанию остаются прежними.
- **Задача зависит только от 18, поэтому может идти до или после 19.** Имена в тексте (`_countable_manual_months`, `_manual_fact_values_for_role_periods`, `_apply_manual_opz`, `_administrator_role_periods_by_company`, `_company_timezone_names`) — на `44b924a`; если 19 уже влита, это функции модулей `manual_fact_values` / `staff_roles` / `dashboard_filters` (публичные имена без `_`), а `grep` из «Готово, когда» нужно гонять по ним.

## Готово, когда

- [ ] `tests/test_plan_fact_characterization.py` зелёный на `44b924a` (коммит 1) и после каждого следующего коммита; файлы `tests/data/plan_fact_*.json` в коммитах 2–4 не менялись.
- [ ] `.venv/bin/python -m pytest tests/ -q` зелёный; `.venv/bin/ruff check .` чист.
- [ ] В `fetch_plan_fact` — только преамбула и диспетчер; шапка ответа и конвейер ручных фактов встречаются в коде по одному разу (`grep -c "_countable_manual_months" dashboard_service.py` не вырос, а блок `REVIEWS_QTY_CODE` + `OPZ_QTY_CODE` в `fetch_plan_fact`/`_branch_row_and_diagnostics` — один).
- [ ] Золотой прогон (`--compare`) — ноль расхождений (кроме заведомо плавающих по `factual_at`: проверить, что их нет на окнах, закончившихся раньше сегодня).
- [ ] `fetch_summary` — `_summary_payload` чистая (без `await`/`db`), денежные ключи перечислены явно, комментарий-хроника ≤ 3 строк.
- [ ] Строка AGENTS.md о `_branch_row_and_diagnostics`/структуре не требует правки (проверить `grep -n "_branch_row_and_diagnostics\|fetch_plan_fact" AGENTS.md`); если есть упоминание — обновить.

## Не делать

- Не вводить класс/dataclass «PlanFactRequest» или общий `Scope` (это S2-06).
- Не сливать два «хвоста» (`level_filter`/`staff_filter`/`staff_without_rows`/`staff_leaderboards`) в один: условия различаются, и тест должен сначала зафиксировать обе формы.
- Не оборачивать `await`-пары `fetch_summary` в `_both(...)`/`gather`: одна `AsyncSession` — одно соединение, параллелить нельзя (инцидент в комментарии).
- Не менять порядок ключей «заодно», не переименовывать ключи ответа (читает SPA и `reports_team`).
- Не трогать денежную редакцию (`_hide_summary_financials`, `dashboard_routes`) — это задача 28.
- Не переносить функции в другие модули в этом PR (это 18/19).
