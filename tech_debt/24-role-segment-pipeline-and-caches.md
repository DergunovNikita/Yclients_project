# 24. Конвейер ролевых сегментов и кэши запроса

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | M | средний | 19 (шаг «роли») | DS-9, DS-16, DS-17c |

Номера строк ниже — до переноса из задачи 19; после неё те же функции лежат в новом модуле ролей, искать по имени.

## Проблема

**Конвейер скопирован трижды.** «Прочитать сотрудников филиала и их роли по месяцам → разбить окно на ролевые сегменты → на каждом сегменте отфильтровать события ОПЗ → разделить сотрудников на администраторов и барберов → позвать расчёт администраторов» написан в трёх функциях:

- `_staff_plan_groups_for_branch` (`dashboard_service.py:6641`) — строки План/факта;
- `_admin_opz_by_staff_for_period` (`:6364`) — столбец «Текущие ОПЗ» дневного редактора;
- `_compute_staff_opz_segments` (`:6457`) — ОПЗ выбранного администратора на Обзоре.

В каждой по одинаковому коду: `staff_ids = [int(row.id) …]`, `user_id_by_staff = {int(s.id): getattr(s, 'user_id', None) …}` (3 копии: `:6385`, `:6473`, `:6664`), `segment_events = [e for e in opz_events if segment_start <= e.event_date <= segment_end]` (3 копии: `:6398`, `:6479`, `:6693`), `_segment_staff_by_category(...)` (3), а в вызовы расчёта администраторов шесть раз вписано `barber_staff_ids or None`. AGENTS требует, чтобы «Текущие ОПЗ» редактора равнялись ячейке `opz_qty` строки План/факта («Отдельно считать нельзя»), и сегодня это держится только дисциплиной копирования: правка сегментов в одной копии без двух других молча разведёт редактор, Обзор администратора и План/факт.

**Кэши запроса.** В `db.info` лежат 12 рукописных кэшей (по строке `setdefault` + проверка попадания на каждый, три разных теста «промах»), и список тех, что сбрасывает запись плана (`_drop_role_period_caches`, `:4226`), — только четыре из них. Остальные производные от ролей остаются в сессии после `save_plan_settings`. Сегодня это безвредно (после сохранения читается только `fetch_plan_settings`, которому они не нужны), но следующий автор, прочитавший роль после записи в той же сессии, получит устаревший ответ — AGENTS уже просит такого автора самому звать `db.info.clear()` (тесты это делают 41 раз).

## Где

Конвейер:
- `_branch_staff_role_context` (`dashboard_service.py:6306`) — возвращает безымянный кортеж из четырёх: `(staff_rows, plans_by_staff, categories_by_staff_id, role_periods_by_staff)`; все три вызова распаковывают его и каждый заново считает `staff_ids` и `user_id_by_staff`.
- `_staff_role_segments` (`:4126`) — чистая функция разбиения окна на сегменты `(start, end, categories)`.
- `_segment_staff_by_category` (`:6354`) — `(admin_ids, barber_ids)`.
- Потребители `barber_staff_ids`: `_admin_clients_by_finished_appointments` (`:5016`), `_admin_extra_services_by_staff` (`:4830`), `_admin_opz_by_created_appointments` (`:4919`), `_admin_opz_events_by_created_appointments` (`:4878`), `_admin_assigned_records` (`:4930`).
- `_admin_opz_current_values` (`:8308`) → `_admin_opz_by_staff_for_period` — единственный вызов (из редактора ОПЗ, `fetch_manual_opz_facts` `:8355`).
- Лишние `getattr`: `_fetch_company_staff` (`:6283`) всегда выбирает `Staff.user_id` и `Staff.position`, поэтому `getattr(staff, 'user_id', None)` и `getattr(staff, 'position', None)` (`:6347`, `:6386`, `:6474`, `:6665`) — шум.

Кэши (`db.info`, ключ — строка → место):
`reporting_windows` (`:921`), `opz_events` (`:3460`), `company_timezone_names` (`:3658`), `admin_event_context` (`:3923`), `administrator_role_periods` (`:4175`), `staff_role_periods` (`:4247`), `administrator_service_scopes` (`:4497`), `staff_schedule_coverage` (`:4689`), `admin_assigned_records` (`:4951`), `staff_opz_segments` (`:6445`), `staff_positions` (`:6819`), `current_month_administrator_keys` (`:8083`); плюс отдельный `kpi_groups.CATALOG_CACHE_KEY` (`kpi_groups.py:61`, сброс `clear_group_cache`, `:126`).
`_drop_role_period_caches` (`:4226`) сбрасывает `administrator_role_periods`, `staff_role_periods`, `staff_opz_segments`, `current_month_administrator_keys`; его зовёт `save_plan_settings` дважды (`:7580`, `:7961`).

Тесты, закрепляющие конвейер: `tests/test_opz_split.py:334` `test_an_administrators_overview_opz_is_what_plan_fact_credits_to_them`, `tests/test_dashboard_api.py:8744` `test_manual_opz_editor_column_matches_plan_fact_admin_row` (один администратор, уволенный барбер, два дня одного месяца), `tests/test_manual_daily_editor.py`, `tests/test_administrator_overview.py`, `tests/test_administrator_staff_view.py`, `tests/test_fired_staff_history.py`.

## Что сделать

Два независимых коммита; сначала конвейер (A), затем кэши (B).

**A. Конвейер.**

1. `@dataclass(frozen=True) class BranchStaffContext` с полями `staff_rows`, `staff_ids`, `plans_by_staff`, `categories_by_staff_id`, `role_periods_by_staff`, `user_id_by_staff`. `_branch_staff_role_context` возвращает его (одно место, где считаются `staff_ids` и `user_id_by_staff`); три вызывающих читают поля. Объект не кэшируется и живёт на время одного вызова — никаких новых общих состояний.
2. Генератор `_role_segments_with_events(ctx, start, end, opz_events)` — **синхронный** (внутри нет `await`): для каждого `(segment_start, segment_end, categories)` из `_staff_role_segments(start, end, ctx.role_periods_by_staff)` отдаёт небольшой `NamedTuple RoleSegment(start, end, categories, admin_ids, barber_ids, events)`, где `barber_ids` — это уже `barber_staff_ids or None`, а `events` — события окна сегмента (список, тот же отбор `segment_start <= event.event_date <= segment_end`). Порядок сегментов прежний (по месяцам, как отдаёт `_staff_role_segments`).
3. Три вызывающих переписываются в `for seg in _role_segments_with_events(...)`: `_staff_plan_groups_for_branch` (все пять `await` внутри цикла остаются в том же порядке: клиенты администраторов → ОПЗ администраторов → допуслуги → отзывы → ручной ОПЗ → `_staff_fact_components_by_branch`), `_admin_opz_by_staff_for_period` (`if not seg.admin_ids: continue` остаётся), `_compute_staff_opz_segments` (ветвь «месяц барбером» берёт `tuple(e for e in seg.events if e.barber_staff_id == staff_id)`, ветвь администратора — `_admin_opz_events_by_created_appointments` + `_admin_assigned_records(..., with_first_visits=True)`).
4. `getattr(staff, 'user_id', None)` / `getattr(staff, 'position', None)` → прямые атрибуты (колонки всегда выбираются `_fetch_company_staff`).
5. **Часы.** `_admin_opz_by_staff_for_period` сам вызывает `factual_now()` (`:6378`) и параметра `factual_at` не принимает, тогда как соседи принимают. Это значит, что кэш `opz_events` редактора (`ключ включает factual_at`) не делится с запросом План/факта. **Не менять в этой задаче:** чтобы нитить часы запроса, нужно добавить параметр в `_admin_opz_by_staff_for_period`, `_admin_opz_current_values`, `fetch_manual_opz_facts` и в роуты редактора — четыре сигнатуры ради кэш-попадания, которого редактор (один день, один филиал) почти не получит; тесты замораживают часы одной точкой (патч `factual_now`, после задачи 16 — фикстура `freeze_now` на `clock.utcnow`; `factual_now` читает часы в момент вызова, поэтому `_admin_opz_by_staff_for_period` с внутренним `factual_now()` заморозке подчиняется). Записать в PR одним предложением «часы редактора не нитятся осознанно»; если задача 16 к тому времени введёт одну точку заморозки часов, дополнительных действий не требуется.

**B. Кэши.**

6. Помощник `request_cache(db, name) -> dict` (`return db.info.setdefault(name, {})`) — в модуле фильтров (задача 17) или рядом с кэшами; 12 строк `db.info.setdefault('имя', {})` заменяются вызовом. Тела «положить/взять» **не** унифицируются и не оборачиваются декоратором: ключи и тесты «промах» разные (`is not None`, `in cache`, `not in cache`, по ключам).
7. Константа `ROLE_DERIVED_CACHES = ('administrator_role_periods', 'staff_role_periods', 'staff_opz_segments', 'current_month_administrator_keys', 'administrator_service_scopes')` рядом с `_drop_role_period_caches`; функция сбрасывает их циклом. Добавляется **один** кэш — `administrator_service_scopes`: его ключ `(start, end, staff_id, allowed, factual_at)` не содержит ролей, а значение выводится из ролей сотрудника внутри (`_staff_role_periods_by_staff`, вызов в `_administrator_service_scope`), значит после записи плана оно устаревает.
8. **Не** добавлять в сброс (ключ уже содержит всё, от чего зависит ответ, либо ответ не зависит от плана): `admin_assigned_records` (ключ несёт списки администраторов и барберов и `user_id` — смена ролей даёт другой ключ), `admin_event_context` (ключ — филиал, состав, период; читает расписание, не план), `staff_schedule_coverage` (период и филиал), `opz_events`, `company_timezone_names`, `reporting_windows`, `staff_positions`. Причины записать одной строкой комментария у константы.

## Тесты (сначала)

**До A.** В `tests/test_manual_daily_editor.py` или `tests/test_opz_split.py` добавить `test_editor_current_opz_equals_plan_fact_cell_across_a_role_change` — **если такого ещё нет**: поиск (`grep -n "current_value" tests/*.py`) показывает единственный родственный тест `test_manual_opz_editor_column_matches_plan_fact_admin_row` (`tests/test_dashboard_api.py:8744`): он покрывает одного администратора и два дня одного месяца, **без** второго администратора и без смены роли. Новый: две администратора (A, B) и барбер; в январе A — администратор, B — барбер, в феврале наоборот (роли месячные — AGENTS «Администратор читает весь филиал» и «Уволенные сотрудники остаются в месяцах, где работали»: смена роли «внутри месяца» не бывает, сегмент — месяц; смену задают `PlanStaffInput`/`PlanMetric` со `staff_category` по месяцу, пример — `_march_plan_role` в `tests/test_staff_levels.py:199`). События ОПЗ создаются разными администраторами на их сменах. Проверки: для каждого дня и каждого администратора `GET /dashboard/plan/opz_fact?day=…` → `rows[*].current_value` равно `opz_qty` ячейки строки того же администратора в `/dashboard/widget/plan_fact` за окно «день–день»; и сумма `current_value` по администраторам = факт события по барберам за этот день (инвариант «каждое событие — ровно одному администратору»). Тест идёт через HTTP (`httpx.AsyncClient` + `ASGITransport`), как соседний.

**Сегменты как таковые** (для генератора, без БД): `_role_segments_with_events` — юнит на трёх месяцах с одной сменой роли: число сегментов, границы, `admin_ids`/`barber_ids` (пустой список барберов отдаётся как `None`), события попадают ровно в свой сегмент и в сумме равны исходному списку.

**Для B.** `test_role_derived_caches_do_not_survive_a_plan_save`: в одной сессии (a) прочитать `_administrator_service_scope` выбранного сотрудника и роли (`_administrator_role_periods_by_company`, `_staff_role_periods_by_company`, `_staff_opz_segments`, `current_month_administrator_keys`) — чтобы кэши заполнились; (b) убедиться, что для каждого имени из `ROLE_DERIVED_CACHES` запись в `db.info` есть; (c) вызвать `save_plan_settings`, меняющий категорию сотрудника с «барбер» на «администратор» на этот месяц; (d) убедиться, что **поведение** изменилось в той же сессии: `_administrator_service_scope(...).is_administrator` стал `True` (до правки — устаревшее `False`), а не только что ключи пропали. Тест проверяет следствие, а не список имён: он падает, если кто-то добавит кэш, зависящий от ролей, и забудет сбросить, пока тест читает его в (a).

Остаются зелёными без правок: `tests/test_opz_split.py`, `tests/test_dashboard_api.py` (в т. ч. `:8744`, сценарии План/факта и «Текущие ОПЗ»), `tests/test_manual_daily_editor.py`, `tests/test_administrator_overview.py`, `tests/test_administrator_staff_view.py`, `tests/test_fired_staff_history.py` (включая `test_fired_staff_months_are_asked_in_batches_over_the_whole_calendar`), относительные охраны по запросам: `test_plan_fact_staff_query_count_does_not_grow_with_staff_count` (`tests/test_dashboard_api.py:4950`), `test_administrator_role_periods_cost_the_same_queries_for_one_branch_or_many` (`tests/test_dashboard_service_w3.py:184`). Золотой прогон (`scripts/report_payload_snapshot.py`, `:8020` → `:8021`) после коммита A: План/факт, Обзор администратора, «Рейтинги» без расхождений (роли и деньги прогон не видит — их закрывают тесты выше).

## Подводные камни

- **Семантика `barber_staff_ids or None`.** Все потребители проверяют истинность (`if barber_staff_ids:` — `_admin_opz_events_by_created_appointments` `:4890`, `_admin_assigned_records` `:4970`; ключ кэша `... if barber_staff_ids else None`, `:4960`), а `_admin_event_assignments` (`:3957`) списка барберов вообще не принимает. Поэтому пустой список и `None` эквивалентны и `or None` сегодня избыточно, но безвредно; **оставить**, переехав в `RoleSegment.barber_ids`, чтобы не менять сигнатуры и ключи кэша `admin_assigned_records`. Сегмент без барберов обязан дать «нет фильтра по барберу» — это именно то, что делает «сегмент без барберов» (визиты служебного сотрудника не уходят администратору).
- **Порядок сегментов и порядок `await`.** `_staff_plan_groups_for_branch` строит `fact_components_by_staff` как список по сегментам, затем `_sum_metric_components`; порядок сегментов влияет на сумму лишь округлением, но менять его нельзя. Внутри сегмента порядок запросов ловит относительные охраны числа запросов.
- **Решение «`legacy_manual_months`» принимается один раз на окно**, до цикла сегментов (`_countable_manual_months(start, end, factual_at)`) — не переносить внутрь генератора (иначе неполный период «заберёт» месяц целиком; AGENTS «Ручные факты»).
- **Весь состав филиала участвует всегда**: не сужать `staff_ids`/барберов до выбранного сотрудника — оставшиеся администраторы получили бы чужие события и факты разошлись (комментарий в `_staff_plan_groups_for_branch`, AGENTS «Администратор читает весь филиал»).
- **«Текущие ОПЗ»** обязаны считаться тем же путём, что строки План/факта (`_branch_staff_role_context` → `_admin_opz_by_created_appointments`): не писать вторую реализацию; события на визит сотрудника без строки в периоде в строки администраторов не попадают, и база под добавку завысилась бы.
- **Часы и кэш.** Ключи кэшей включают `factual_at`; параметр `factual_at` нужен каждому читателю, чтобы попасть в общий кэш (п. 5): не «чинить» `_admin_opz_by_staff_for_period` по ходу.
- **`BranchStaffContext` не должен кэшироваться** и не должен пережить вызов: внутри изменяемые словари.
- **Сброс кэшей.** Первый вызов `_drop_role_period_caches` в `save_plan_settings` стоит **до** валидации (категории берутся из плана), второй — после `commit` (задача 22 их сохраняет). Не переносить вызовы. `kpi_groups.CATALOG_CACHE_KEY` в `ROLE_DERIVED_CACHES` не входит: каталог групп сбрасывается своим `clear_group_cache` при записи групп.
- Покрытие источников (`_personal_account_coverage`, комментарий около `dashboard_service.py:1239`: «Deliberately NOT cached») — сознательное **отсутствие** кэша; не «унифицировать».
- Тесты, патчащие кэши: `async_session.info.clear()` (41 вызов) — ключи читаются по строке; при переименовании ключей (не делать) все пришлось бы править. Имена кэшей не менять.

## Готово, когда

- [ ] Новый тест «Текущие ОПЗ редактора = ячейка `opz_qty` План/факта» зелёный на `44b924a` и после коммита A.
- [ ] `grep -n "user_id_by_staff: dict\|user_id_by_staff = " dashboard_service.py` — один результат; `grep -n "segment_start <= event.event_date" dashboard_service.py` — один (в генераторе); `grep -n "getattr(staff, 'user_id'\|getattr(staff, 'position'" dashboard_service.py` — пусто.
- [ ] `test_role_derived_caches_do_not_survive_a_plan_save` зелёный; до правки B он красный (`administrator_service_scopes` переживает сохранение) — приложить к PR вывод падения на старом коде.
- [ ] `.venv/bin/python -m pytest tests/ -q` зелёный; `.venv/bin/ruff check .` чист; золотой прогон — без расхождений.
- [ ] В AGENTS.md, пункт «Кэши в `db.info`» (раздел «KPI-группы услуг»), добавлена одна фраза: сброс после записи плана — константа `ROLE_DERIVED_CACHES`.

## Не делать

- Не вводить декоратор/класс `RequestCache`, TTL, инвалидацию по подписке — «никакого кэширующего декоратора»: ключи у кэшей разные, а общая обёртка скрыла бы различие тестов «промах».
- Не сливать кэши и не переименовывать ключи `db.info` (тесты и AGENTS их называют).
- Не нитить `factual_at` через редактор «заодно» (см. п. 5) и не менять сигнатуры `_admin_*`.
- Не объединять `_staff_plan_groups_for_branch` с `_compute_staff_opz_segments`: у них разные результаты и разная ветвь «месяц барбером»; общим становится только вход (контекст) и итерация сегментов.
- Не переписывать раздачу записей/ОПЗ/допуслуг между администраторами (`_admin_event_assignments`) — это правило владельца (AGENTS «Доп. услуги администратора: каждая — одному администратору»).
- Не сокращать список сбрасываемых кэшей и не добавлять в него `admin_assigned_records` «на всякий случай»: сброс дорогих кэшей после записи плана превращает дешёвый ответ в пересчёт.
