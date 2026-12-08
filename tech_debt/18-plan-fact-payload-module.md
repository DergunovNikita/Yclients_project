# 18. Модуль сборки ответа План/факта `plan_fact_payload.py`

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | S–M | низкий | — | DS-4 |

## Проблема

В `dashboard_service.py` лежит слой **чистой сборки ответа** План/факта: функции, которые получают уже посчитанные словари и возвращают словари — без БД, без `async`, без обращений к остальному файлу. Замыкание по именам (AST, `ds_closure.py`) даёт **16 имён и 406 строк** (+ `_round_optional`, ещё 5 строк: его зовут те же функции округления). Он разбросан по двум местам файла (`:1895–:2000` и `:5742–:6103`) и зажат между запросами, поэтому:

- сам по себе читается плохо: `_staff_leaderboards_payload` (`:5824`, 193 строки) — это 10 вложенных функций-замыканий (`share`, `average`, `identity`, `top_rows`, `extra_rows`, `cosmo_rows`, `opz_rows`, `value_rows`, `avg_check_rows`, `avg_check_plan_rows`) и словарь-литерал в конце; в нём живут правила владельца (AGENTS.md: «Доски `extra_services*` и доли от выручки», «Рейтинги: средний чек допуслуг и косметики»), и их неудобно искать и править;
- это самый безопасный перенос всего раскола (нулевой риск цикла и потери кэшей), который убирает ≈ 410 строк из 9295 — и **без него невозможна задача 19(e)**: `plan_values` (чистые правила плана) используют `_derive_metric_values`/`_round_*`, а они сейчас в самой середине `dashboard_service`.

## Где

Что переезжает (`dashboard_service.py`, номера на `44b924a`):

- Округление и производные метрики (`:1895–:1962`, кластер «Обзор»): `_derive_metric_values` (`:1895`), `_sum_metric_components` (`:1933`), `_round_optional` (`:1942`), `_round_half_up_int` (`:1948`), `_round_metric_value` (`:1955`).
- `_completion_status` (`:1991`).
- Сборка ответа (`:5742–:6103`): `_metric_cells`, `_has_fact_values`, `_is_visible_staff_row`, `_metric_fact_value`, `_metric_fact_optional`, `_metric_plan_value`, `STAFF_LEADERBOARD_LIMIT` (`:5819`), `_staff_leaderboards_payload`, `_goods_kpi_execution_payload`, `_selected_staff_plan_payload`, `_client_fact_diagnostics`.
- **Кто их зовёт (все останутся в `dashboard_service`, пока задача 19 не разнесла остальное):** `fetch_plan_fact` (`:8815`, из него вызываются `_staff_leaderboards_payload` на `:8908, :8980, :9154`, `_goods_kpi_execution_payload` на `:8900, :8968, :9142`, `_selected_staff_plan_payload` `:8934`, `_metric_cells` `:8746, :9082, :9091`); `_staff_plan_groups_for_branch` (`:6751, :6758, :6771`); а `_derive_metric_values`/`_round_half_up_int`/`_round_metric_value`/`_round_optional` — ещё и сохранение/чтение плана (`:5056, :5229, :5308, :5427, :7160–:7366`) и ручные факты (`:8263–:8453`). Это важно: **в `plan_fact_payload` лежат функции, которые импортируют потом `plan_values`, `plan_settings`, `manual_fact_editor`** — он обязан быть самым нижним слоем и ни о ком из них не знать.
- Тесты, импортирующие закрытую функцию: `tests/test_dashboard_api.py:23` (`_staff_leaderboards_payload`; прямые вызовы `:4873, :4923`) и `tests/test_staff_levels.py:14, :487`.
- Потребитель по ключам таблиц: `dashboard_routes._hide_staff_leaderboard_financials` (`dashboard_routes.py:550`, вызов `:999`) и тест `tests/test_administrator_staff_view.py:7, :170`. Он режет денежные таблицы отчёта «Рейтинги» **по id таблиц** (`MONEY_METRICS[...]['leaderboard']`; `extra_services`, `cosmo_barber`) и **по полям строк** `sum`, `avg`, `pct`, которые `reports_team.py` строит из ключей `staff_leaderboards` этой функции. Это неявная цепочка «ключи payload → таблицы `reports_team` → снятие в роутере»; ключи, порождаемые `plan_fact_payload`, обязаны остаться теми же.

## Что сделать

Порядок: **коммит 0** (тест-фиксация) → **коммит 1** (дословный перенос + реэкспорт) → **коммит 2** (репойнт, публикация имён) → **коммит 3** (замыкания → функции модуля). После каждого — `ruff`, полный `pytest`, золотой прогон.

**Коммит 1.** Создать `plan_fact_payload.py` с `from __future__ import annotations`; перенести 17 определений **дословно**, сохранив их внутренний порядок. Импорты нужны только из `plan_config` (`MetricCatalog`, `REVIEWS_QTY_CODE`, …), стандартной библиотеки (`math` для округления) и типов — недостающие/лишние отловит `ruff` (`F821`/`F401`). В `dashboard_service.py` добавить явный `from plan_fact_payload import (…)  # noqa: F401` со всеми 17 именами (без `*`): этого хватает, чтобы все вызовы внутри файла (список выше) и тесты работали без правок.

**Коммит 2.**
1. Опубликовать имена, которыми будут пользоваться другие модули (после 19): `derive_metric_values`, `sum_metric_components`, `round_half_up_int`, `round_metric_value`, `round_optional`, `completion_status`, `metric_cells`, `has_fact_values`, `is_visible_staff_row`, `metric_fact_value`, `metric_fact_optional`, `metric_plan_value`, `staff_leaderboards_payload`, `goods_kpi_execution_payload`, `selected_staff_plan_payload`, `client_fact_diagnostics`; `STAFF_LEADERBOARD_LIMIT` уже публичное. Остаются приватными только вспомогательные функции коммита 3.
2. Заменить во всём `dashboard_service.py` вызовы на новые имена (ruff + `pytest` отловят пропуски), убрать реэкспорт, перевести два тестовых файла на `from plan_fact_payload import staff_leaderboards_payload`.

**Коммит 3 — поднять замыкания `_staff_leaderboards_payload` на уровень модуля.** Из 10 вложенных функций внешнее состояние берёт **только одна** — `extra_rows` (`extra_revenue_by_staff` и `extra_revenue_available`); остальные замыкания друг на друга (`top_rows`, `identity`, `share`, `average`) без внешних значений. Поэтому:

```python
def _extra_rows(source, *, include_revenue, extra_revenue_by_staff, extra_revenue_available):
    ...  # тело дословно; `identity` и `average` — функции модуля
```

Остальные девять — `_share`, `_average`, `_identity`, `_top_rows`, `_cosmo_rows`, `_opz_rows`, `_value_rows`, `_avg_check_rows`, `_avg_check_plan_rows` — функции модуля с теми же аргументами и **теми же телами**. Тело `staff_leaderboards_payload` остаётся сборкой литерала `payload` в прежнем порядке.

## Тесты (сначала)

**Охват золотого прогона проверен:** `scripts/report_payload_snapshot.py` (`cases()`, `:125–:140`) перебирает все id каталога отчётов на каждом скоупе, значит отчёт `staff_leaderboard` (рейтинги → `fetch_plan_fact(for_ratings=True)` → `staff_leaderboards_payload`) в снимок входит; виджет `widget/plan_fact` — тоже. Слепая зона: **роли и скрытие денег** (`_hide_staff_leaderboard_financials` режет по ролям) — её держат эндпоинт-тесты.

Коммит 0 — добавить в `tests/test_dashboard_api.py` (рядом с `:4842`, `:4883`) один тест фиксации формы, он зелёный на старом коде и обязан остаться зелёным после каждого коммита:

- **`test_staff_leaderboards_payload_keeps_its_key_order_and_tie_breaks`** — на синтетических группах (3 барбера, 2 администратора, `branch_groups` из одной строки): (а) `list(payload)` — точный порядок ключей `extra_services_barber_rankings, extra_services_admin, extra_services_admin_rankings, cosmo_barber_rankings, cosmo_admin_rankings, opz_barber_rankings, opz_admin, opz_admin_rankings, reviews_admin, revenue_barber, avg_check_barber, avg_check_plan_branch, avg_check_plan_staff`; (б) для ничьей по метрике порядок строк — по `(staff, company_title, company_id, staff_id)` (тест на двух тёзках в разных филиалах); (в) `cosmo_admin_rankings` **не содержит** ключа `pct` (у администратора нет выручки); (г) `extra_revenue_available=False` даёт `_partial_reasons == ['extra_service_revenue']` и `sum`/`avg` равны `None` у барберов, и ключей `sum`/`avg` нет у `extra_services_admin_rankings` (`include_revenue=False`). Это то, что ломается молча при подъёме замыканий и что читают фронт и `_hide_staff_leaderboard_financials`.
- Существующие — без изменений: `test_staff_leaderboards_sort_stably_and_require_positive_average_check_plan` (`:4842`), `test_staff_leaderboard_metric_variants_sort_by_the_selected_measure` (`:4883`), `test_staff_leaderboard_average_check_is_empty_without_quantity_or_revenue` (`:15301`), `test_staff_leaderboard_applies_component_money_permissions_without_raw_leaks` (`:4746`), `test_dashboard_staff_leaderboard_returns_partial_with_null_optional_sums` (`:4696`), `tests/test_administrator_staff_view.py` (рейтинги и денежное скрытие), `tests/test_staff_levels.py`.
- Чистые функции `round_half_up_int` и `round_metric_value`: небольшой табличный юнит-тест (`16.5 → 17`, `-16.5 → -17`, `None → None`, формат `'number'` против `'money'`) — это правило «школьного» округления, которое банковское `round()` ломает; в плане/ручных фактах от него зависят десятки чисел.

## Подводные камни

- **Порядок ключей `payload`** — сохранять до символа: словарь отдаётся наружу и сравнивается золотым прогоном; в `_staff_leaderboards_payload` литерал строится так, что `extra_services_admin` (= `rankings['qty']`) стоит между двумя другими ключами — не «приводить в порядок».
- **Сортировка `top_rows`**: ключ `(-metric, staff, company_title, company_id, staff_id)`; не менять (даёт устойчивый порядок при равных значениях), срез `[:STAFF_LEADERBOARD_LIMIT]` после сортировки.
- **Денежные ключи — контракт с `_hide_staff_leaderboard_financials`.** Доля, делящая на выручку (`pct` в `cosmo_rows` = космо ÷ личная выручка), — тоже выручка и снимается при скрытой `revenue` (AGENTS.md «Доски `extra_services*` и доли от выручки»); средний чек допуслуг и космо (`avg`) снимается вместе с `sum`. Любое переименование ключа строки (`sum`, `avg`, `pct`, `share_pct`, `qty`, `value`, `fact`, `plan`) или id таблицы — молчаливая утечка денег роли без `revenue`: **ничего не переименовывать**.
- **Нет циклов.** `plan_fact_payload` не импортирует `dashboard_service`. Если при переносе `ruff` просит имя из `dashboard_service` (например, `_group_plan_pcts`, `fetch_*`) — значит, перенесено лишнее; такие функции остаются.
- **`_has_fact_values`/`_is_visible_staff_row`** — единственные источники правила «показывать ли строку сотрудника» (уволенные: AGENTS.md «Уволенные сотрудники остаются…»); их вызывает `_staff_plan_groups_for_branch` и `_staff_without_rows`. Не копировать.
- **Тесты, которые патчат `dashboard_service`**: ни одна из 17 функций не патчится в тестах (`grep "setattr(dashboard_service"` — только `factual_now`, `yclients_analytics`, `OPZ_SURVIVOR_ID_LIMIT`, `_stored_manual_facts`, `_extra_service_revenue_by_staff`), поэтому реэкспорт безопасен. Исключение — `fetch_plan_fact` читает `_staff_leaderboards_payload` **как глобальное имя** своего модуля: пока реэкспорт жив, оно указывает на ту же функцию; после коммита 2 — на `plan_fact_payload.staff_leaderboards_payload`.
- **AGENTS.md.** Строка про `_staff_leaderboards_payload`/рейтинги в тексте AGENTS.md без пути к файлу — остаётся верной; обновить «Структура»: одна строка про `plan_fact_payload.py` («чистая сборка ответа План/факта: ячейки, рейтинги, плитка KPI товаров, округление»). Ссылки на `_round_half_up_int` в AGENTS.md нет (`grep -n _round_half_up_int AGENTS.md`).
- Ничего из задач 21 и 24 не должно ждать этой — но задача 21 (`fetch_plan_fact`/`fetch_summary`) помечена как зависящая от 18: после неё эти функции лежат в `plan_fact_payload`, и `fetch_plan_fact` на них только ссылается.

## Готово, когда

- [ ] `plan_fact_payload.py` существует, не импортирует `dashboard_service`; `grep -n "def _staff_leaderboards_payload\|def staff_leaderboards_payload" *.py` — одно определение; внутри него нет вложенных `def`.
- [ ] `.venv/bin/ruff check .`, `.venv/bin/python -m pytest` зелёные после каждого коммита; `pytest --collect-only -q | tail -1` — +2 теста (форма рейтингов, округление).
- [ ] Золотой прогон (старое `:8020`, новое из worktree `:8021`, `--out` в файлы): 0 расхождений по `staff_leaderboard` и `widget/plan_fact`.
- [ ] `dashboard_service.py` короче на ≈ 410 строк; `from plan_fact_payload import …  # noqa: F401` удалён после коммита 2.
- [ ] AGENTS.md: добавлена строка про модуль в «Структуре».

## Не делать

- Не менять порядок ключей, сортировку, округление, названия колонок и id таблиц — это перенос, а не переделка рейтингов.
- Не превращать доски в «таблицу правил»/словарь конфигурации и не вводить базовый класс «строитель доски»: девять функций по 8–20 строк на уровне модуля — достаточный результат (KISS).
- Не тянуть сюда `_staff_plan_groups_for_branch`, `_staff_without_rows`, `_filter_groups_by_level`, `staff_filter_echo`, `_plan_rules_for_branch` и прочее, что читает БД или опирается на `db`/`factual_at` — это слой запросов, их судьба — задача 21 и 24.
- Не объединять `_hide_staff_leaderboard_financials` (в `dashboard_routes`) с этим модулем и не переносить редакцию денег сюда: она зависит от роли, а здесь ролей нет.
- Не оптимизировать «лишние» проходы по `groups` (`extra_rows(barbers)` и т. п.) — это поведение «как есть».
