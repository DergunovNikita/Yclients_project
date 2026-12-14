# S2-03. Отчёты, которые не открывают

| Объём | Риск | Источник аудита |
|---|---|---|
| S (скрыть) / M (удалить) | низкий (скрыть) / средний (удалить: тянет таблицу и шаг синка) | RP (challenged) |

## Что предлагается
Принять решение по четырём отчётам, у которых в журнале открытий нет ни одной записи с начала учёта (10.10.2026):
`peak_load`, `bookings_dynamics`, `top_clients_pareto`, `nps_dashboard`. Варианты: **оставить**, **скрыть из каталога** (`roles=()` или флаг, код остаётся),
**удалить** (определение + билдер + тесты).

Данные на локальной копии прода (проверено): `system.report_usage_events` — 653 события (10.10–08.12.2026), 7 разных пользователей, роли
`owner` 279, `branch_admin` 302, `manager` 71, `admin` 1; событий `platform_admin` в копии нет (его клики на чтении исключаются).
Открытий по отчётам (без `platform_admin`): `staff_leaderboard` 224, `payment_methods` 136, `year_over_year` 90, `avg_check_by_service` 67, `new_vs_returning_cross` 46,
`yandex_pay_shifts` 45, `staff_efficiency` 19, `retention_3_6_12` 9, `goods_dynamics` 7, `service_staff_profit` 4, `service_combos` 2, `revenue_at_risk` 2,
`financial_overview` 1, `booking_channels` 1. **Четыре отчёта выше — 0.** Из 14 открытых пять (`service_combos`, `revenue_at_risk`, `financial_overview`,
`booking_channels`, `service_staff_profit`) открывали 1–4 раза и последний раз 17.10 (один пользователь — похоже на проверку после релиза, не на работу).

Размер кандидатов: `build_bookings_dynamics` ~165 строк, `build_peak_load` ~80, `build_top_clients_pareto` ~150, `build_nps_dashboard` ~100 (весь `reports_feedback.py`
171 строка) плюс их тесты в `test_reports_operations.py` (385 строк, часть — про `booking_channels`/`staff_efficiency`), `test_reports_clients.py`,
`test_reports_finance_goods_feedback.py`, упоминания в `test_dashboard_api.py` (4+5+4+3), `test_multiselect_filters.py`, `test_report_usage.py`.

## Зачем (что это даст)
- ~500 строк билдеров и около сотни тестов, которые поддерживаются при каждом рефакторинге отчётов (`ReportRequest`, сравнение периодов, гейты).
- `peak_load` — единственный потребитель тепловой заливки таблиц (`heatmap_columns`, `ranking.js` `heat`, `reportTables.css`) и PostgreSQL-только ветки
  (группировка по зоне филиала; в SQLite — Python-фолбэк, то есть два пути, которые надо держать равными, см. TS-2).
- Короче каталог для пользователя: 18 → 14 отчётов; меньше шума в «Использовании отчётов».

## Почему может быть не нужно
- Учёт идёт два месяца и на 7 пользователях: «ноль открытий» значит «эти люди не открыли», не «никому не нужно». Отчёты ровно про то, что владелец может
  захотеть: загрузка по часам (`peak_load`) — решение о графике мастеров; неявки (`bookings_dynamics`) — сезонные вопросы; Парето клиентов — разовый анализ; отзывы — раз в квартал.
- **Удаление `nps_dashboard` делает таблицу `comments` (82 434 строки на копии) и шаг синка комментариев write-only**: `Comment` читает только `reports_feedback.py`
  (проверено grep по `*.py`: остальное — `models.py`, `sync_pipeline.py`, `seed_fake_data.py`, тесты). Дальше — вопрос: убирать ли и синк (шаг, окно, перезаливка,
  `drop_vanished_rows` для комментариев, покрытие) — это уже отдельная задача на M–L. Правило AGENTS.md «колонки, которые только пишутся, — решение владельца» к колонкам, а
  не к целой таблице, но это же дух решения: данные клиентов лежат ради возможного использования.
- Скрыть почти ничего не стоит и обратимо за минуту; удалить — нет: восстановление из git, но вместе с тестами и golden-снимками.
- `bookings_dynamics`/`booking_channels` делят карточки через `fetch_appointments_breakdown` (локальный режим): удаление одного затрагивает общий путь.

## Цена и риски
- Удаление: определение в `REPORT_DEFINITIONS`, билдеры, их тесты, алиасы этих отчётов (`staff_time_heatmap`, `cancellation_analysis`, `rfm_analysis`, `client_labels`,
  `client_journey`; см. S2-02), AGENTS.md («Заметки по отчётам»: `peak_load`, `booking_channels`/`bookings_dynamics`, «Список низких оценок в `nps_dashboard`…»,
  «Заливка таблиц»). `api-allowlist.conf` не затрагивается.
- Журнал открытий переживает удаление: `fetch_report_usage` перебирает каталог (`_catalog()`), а не строки журнала, так что события удалённых `report_id` просто не показываются
  (проверено по коду; `record_report_usage` пишет только известные id — `REPORT_REGISTRY[report_id]`).
- Скрытие: если «спрятать» через `roles=()`, прямые ссылки `/reports/peak_load` дадут 403 вместо данных — ровно то, что нужно; тесты на роли остаются.

## Что нужно решить владельцу
1. По каждому из четырёх: нужен ли он по смыслу бизнеса (даже если не открывали)?
2. Срок наблюдения. Журнал открытий у `platform_admin` исключается на чтении — на проде стоит проверить, не открывал ли отчёты только он (его клики не в счёте). Запрос
   владельцу (read-only, прод):
   `SELECT report_id, count(*) AS opens, count(DISTINCT user_id) AS users, max(usage_day) AS last_day FROM system.report_usage_events WHERE role <> 'platform_admin' GROUP BY 1 ORDER BY 2;`
   и список без открытий: `SELECT r FROM unnest(ARRAY['peak_load','bookings_dynamics','top_clients_pareto','nps_dashboard']) AS r WHERE r NOT IN (SELECT report_id FROM system.report_usage_events);`
3. Если удаляем `nps_dashboard` — оставляем ли синк комментариев «на потом»?

## Рекомендация
**Не удалять сейчас; повторить проверку через 3–4 месяца (≈ март–апрель 2027) и тогда решать.** Сейчас — максимум «скрыть» `peak_load` и `top_clients_pareto` из каталога,
если владелец уверен (код остаётся, тесты остаются). Удаление `nps_dashboard` — только вместе с решением про синк комментариев; без него выигрыш невелик (102 строки), а
побочный эффект (write-only 82 тыс. строк) — заметный. Критерий удаления: 0 открытий за 6 месяцев учёта при ≥ 5 активных пользователях. Минимальный план «удалить»: определение +
билдер + тесты + AGENTS.md одним PR, golden-прогон не нужен (оставшиеся отчёты не меняются), `report_usage` на старые id не реагирует.

## Решение владельца (2026-12-09)
Срок ≈ март–апрель 2027. Удаляем отчёт, если за 6 месяцев 0 открытий при ≥ 5 активных пользователях; удаление `nps_dashboard` оставит таблицу `comments` (82 434 строки) только на запись. Только запись.
