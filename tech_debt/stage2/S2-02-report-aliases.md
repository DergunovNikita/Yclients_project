# S2-02. Алиасы отчётов

| Объём | Риск | Источник аудита |
|---|---|---|
| S–M | низкий | RP-9 (+ WB-11) |

## Что предлагается
Удалить механизм алиасов старых id отчётов: поле `aliases` в `ReportDefinition` (`dashboard_reports.py`), проверку дублей алиасов в `_build_registry()`,
`resolve_report_id` и `REPORT_ALIASES`, поле `requested_report_id` в ответе и колонку `report_usage_events.requested_report_id`, а на фронте —
`buildAliasMap`/`migrateFavorites`/переписывание адреса (`web/src/reports/routing.js`, `migrateStoredFavorites` в `reports/index.js`). Старый id станет
обычным «неизвестный отчёт» (400 → «Отчёт не найден»).

Алиасы сейчас есть у 10 из 18 отчётов (`revenue_dynamics`, `avg_check_dynamics`, `revenue_decomposition`, `day_overview`, `seasonality`, `service_trends`,
`staff_services`, `staff_time_heatmap`, `cancellation_analysis`, `rfm_analysis`, `client_labels`, `client_journey`, `client_cohorts`, `month_return`,
`lost_clients_list`, `return_priorities`, `losses_by_staff`, `churn_dynamics`, `top_goods_revenue`, `goods_by_staff`, `goods_conversion` — всего 21 id).
Они появились 09.10.2026 при слиянии каталога 62 → 18 отчётов, чтобы живые закладки и избранное не умерли.

## Зачем (что это даст)
- Убирается второй слой идентификаторов: каждый отчёт с одним id, гейты (`DEMO_UNAVAILABLE_REPORTS`, деньги, `BRANCH_PAYMENT_REPORTS`) стоят на одном
  имени без оговорки «каноническом» — исчезает целый абзац правил в AGENTS.md («Каталог отчётов: реестр, алиасы, гейты»).
- Меньше кода: `resolve_report_id`, проверки в реестре, поле каталога `aliases` (+ поиск по алиасам на странице отчётов), ветка переписывания избранного.

## Почему может быть не нужно
Данные на локальной копии прода (проверено): в `system.report_usage_events` 653 события с 10.10 по 08.12.2026 (7 разных пользователей), из них с
`requested_report_id IS NOT NULL` — **0**. То есть через API никто не открывал отчёт по старому id за два месяца.

Но это **не** покрывает два пути, которые журнал не видит:
1. **Избранное в `localStorage`** (`yclients_reports_favorites`): `migrateStoredFavorites` переписывает старые id при первой же загрузке каталога и сохраняет
   результат обратно. Значит, у каждого, кто заходил на страницу отчётов после 09.10 (то есть у всех активных), старые id уже заменены. Остаются люди,
   ни разу не открывавшие отчёты за два месяца, и их избранное из-за этого превратится в «пустую звезду» — потерь данных нет, но звезду придётся поставить заново.
2. **Закладки и ссылки из писем/чатов** (`/reports/<старый id>`): `resolveReportRoute` переписывает такой адрес на канонический **до** запроса данных, поэтому API-вызов всегда идёт
   с каноническим id, и `requested_report_id` в журнале пуст при любом числе открытых старых ссылок. **0 в журнале не доказывает, что закладок нет** — это
   слепая зона журнала (`requested_report_id` заполнит только прямой вызов API со старым id). Реальных данных о том, живут ли закладки, нет.

Цена удаления алиасов мала и обратима, цена их хранения — тоже мала (21 строка в таблице + ~25 строк кода). Это уборка, а не исправление.

## Цена и риски
- Бэкенд: убрать поле из `ReportDefinition`, из `as_catalog_entry` (`'aliases'`), из `_build_registry`, `dashboard_report_data` (`canonical_id`/`requested_report_id`
  → просто `report_id`), `report_usage` (параметр `requested_report_id`, `record_report_usage`). Колонка в БД — **миграция** (следующий свободный номер на момент мержа, downgrade добавляет
  колонку обратно, данных нет: во всех строках `NULL`); либо оставить колонку неиспользуемой (YAGNI-compliant, но «мёртвая колонка»).
- Фронт: `routing.js` (`buildAliasMap`, `migrateFavorites`, поле `renamed`), `index.js` (`migrateStoredFavorites`, поиск по `aliases`), тесты
  `report-comparison.test.mjs`/`nginx-allowlist.test.mjs` упоминают алиасы; тесты бэкенда: `test_auth.py`, `test_dashboard_api.py`, `test_staff_roles.py`.
- AGENTS.md: блок «Алиасы — это ссылки, а не отчёты» и фраза про `requested_report_id` в «Учёте использования отчётов».
- Копия `api-allowlist.conf` не меняется (маршруты те же).

## Что нужно решить владельцу
1. Готов ли принять, что старая закладка на `/reports/<старый id>` даст «Отчёт не найден»? Хотя бы одну проверку полезно сделать сам: открыть историю
   браузера/закладки на предмет `/reports/revenue_dynamics`, `/reports/day_overview` и т. п.
2. Нужен ли ещё срок наблюдения? Журнал показывает только API-вызовы; чтобы увидеть именно **открытия по старому адресу**, можно на неделю добавить в `reportIdFromLocation`
   одну строку записи (или лог nginx: `grep -E '/reports/(revenue_dynamics|avg_check_dynamics|revenue_decomposition|day_overview|seasonality|service_trends|staff_services|staff_time_heatmap|cancellation_analysis|rfm_analysis|client_labels|client_journey|client_cohorts|month_return|lost_clients_list|return_priorities|losses_by_staff|churn_dynamics|top_goods_revenue|goods_by_staff|goods_conversion)' <access.log>` — владелец запускает на VM сам; SPA-страницы nginx отдаёт `try_files`, и такие заходы в access.log есть).
3. Прод-проверка журнала (read-only): `SELECT count(*) FILTER (WHERE requested_report_id IS NOT NULL), count(*) FROM system.report_usage_events;`

## Рекомендация
**Делать позже и частично.** Минимум без риска: удалить серверную часть алиасов (резолв, `requested_report_id`, поле каталога) **не раньше**, чем через ~3 месяца после
слияния каталога (≈ январь 2027) и после проверки access.log (вопрос 2). Клиентское переписывание избранного/адреса (`routing.js`, ~25 строк) оставить
ещё на полгода: оно ничего не стоит и единственное, что защищает реальных людей. Если access.log чист — удалить всё одним PR, колонку
`requested_report_id` оставить (миграция ради пустой колонки не окупается) и только пометить комментарием.

## Решение владельца (2026-12-09)
Срок ≈ январь 2027: проверить access.log nginx и убрать серверные алиасы; переписывание адресов на клиенте держать ещё ≈ 6 месяцев. Только запись.
