# Development Guidelines

## Core Principles
- **KISS** — простота превыше всего
- **DRY** — избегай дублирования
- **YAGNI** — не создавай лишнюю функциональность
- Приоритет: читаемость и понятность кода
- Заложить возможность масштабирования без overengineering

## Project Overview

Мультитенантная ETL/BI система: YClients API → PostgreSQL → FastAPI portal/dashboard API → Vite MPA.

### Stack
- **Python 3.12**, FastAPI, SQLAlchemy 2.0, Alembic, Pydantic 2
- **PostgreSQL 16**, Docker Compose
- **Зависимости**: pip + requirements.txt (рантайм, его ставит Dockerfile) + requirements-dev.txt (pytest, ruff, aiosqlite; CI и локально) — не uv, не poetry
- **Тесты**: pytest + pytest-asyncio (`asyncio_mode = strict`) + httpx `AsyncClient` / `ASGITransport` (`TestClient` только в
  `test_ops_security.py` и `test_security_config.py`)
  Эндпоинт-тест берёт `client` из `tests/conftest.py` (БД — его `async_session`, подмены зависимостей сбрасывает autouse-фикстура после
  каждого теста); свой `AsyncClient` — только когда нужен особый транспорт (`raise_app_exceptions=False`, адрес клиента) или несколько
  клиентов с отдельными cookie. Подмена БД — `session_override(session)` (`tests/conftest.py`; её берут `client`, `_Api` и локальные подмены):
  после каждого запроса сессия откатывается, как закрытие сессии в проде, и пропущенный `commit()` в маршруте роняет тест, который читает результат
  (чтение через ту же сессию иначе видело бы flush); слепое пятно — savepoint (`begin_nested`) первой записью маршрута: на pysqlite он начинает транзакцию, и его RELEASE фиксирует то, что маршрут не коммитил (такой маршрут проверять на PostgreSQL); `test_report_usage.py` держит обычную подмену без отката: писатель событий сидит на том же соединении

### Structure
Модули в корне; фронтенд в `web/`, служебные скрипты в `scripts/`:
```
# ETL / данные
alembic/           — миграции (`0001…`); `docker/` — entrypoint; `tests/` — pytest; `docs/` — тематические правила (см. таблицу ниже)
api_types.py        — типы входа API: `INT32_MIN` / `INT32_MAX`, `Int32Id`, `MAX_BODY_ITEMS`
api.py              — FastAPI-приложение: роутеры, health-пробы (`/health` и на `HEAD`), sync control (`/sync/*`), middleware, обработчики ошибок; без `GET /` и `__main__` (запуск через uvicorn)
sync_pipeline.py    — основной ETL (extract → transform → load)
sync_orchestrator.py — оркестрация: логирование, lock, refresh views
sync_worker.py      — polling worker очереди задач
sync_control.py     — advisory locks, sync state, run tracking
sync_jobs.py        — CRUD очереди (enqueue/claim/finish)
sync_parsing.py     — парсинг дат, нормализация данных
sync_logging.py     — `TeeWriter` (stdout + файл лога); sync_notifier.py — Telegram-уведомления о прогоне
sync_security.py    — `secure_equals` и правила токена `/sync/*`
main.py             — CLI синка (`--mode`), exit code 75 — синк уже идёт
models.py           — SQLAlchemy модели (public + system schema)
database.py         — connection pooling, миграции
config.py           — переменные окружения (.env) + prod-валидация
clock.py            — `utcnow()`: наивный UTC, соглашение всех `DateTime`-колонок; синк и воркер (`sync_*.py`) берут время только
                      оттуда. Голый `datetime.now()` (время хоста) запрещён везде (ruff `DTZ005`, `DTZ011` для `date.today()` — в
                      `ruff.toml`); исключения: `sync_logging.build_log_path` (имя файла лога, ничего не хранит) и `tests/*` для `date.today()`.
                      Дашборд берёт «сейчас» из `dashboard_filters.factual_now()` → `clock.utcnow()` **в момент вызова**: тесты замораживают
                      `clock.utcnow` фикстурой `freeze_now` (`tests/conftest.py`, не autouse; datetime или вызываемый объект для тикающих
                      часов), а не `factual_now` — патч имени модуля не достанет вызывающего из другого модуля. Любой модуль с `from clock
                      import utcnow` (список — `grep -rn 'from clock import utcnow' *.py`; среди них синк, auth, `portal_audit`,
                      `dashboard_routes`) **не заморожен намеренно**: JWT и сессии теста остаются на реальных часах.
migrate.py          — миграции деплоя; пустую БД отдаёт `scripts/bootstrap_db.py` (схема из метаданных + stamp head: голый
                      `alembic upgrade head` с нуля не работает, `0001` строит таблицы по текущим моделям)
yclients_api.py     — HTTP-клиент YClients с retry/throttle
yclients_analytics.py — async-чтение аналитики YClients для дашборда
yclients_credentials.py / yclients_credential_routes.py — шифрованные креды YClients и их админка
data_sources.py     — граница адаптеров источника данных (онбординг, `companies_claimed_elsewhere`)
manual_fact_merge.py — перенос ручных фактов с зеркальной строки на настоящую (`plan_moves` / `apply_moves` / `MergeRefused`);
                      `scripts/merge_mirror_manual_facts.py` — тонкий CLI над ним, то же зовёт «Привязать к YClients»
sync.sh             — разовый прогон через `docker compose run --rm sync` (`./sync.sh <mode> <trigger> <initiator>`)
seed_fake_data.py   — генератор синтетики; scripts/seed_demo.py — демо-стенд
scripts/            — служебные: `set_reporting_window` (окно отчётности филиала, см. «Окно отчётности филиала»), `seed_demo`,
                      `merge_mirror_manual_facts` (см. «admin и barber»), `backfill_staff_schedules`, `provision_staff_accounts`
                      (как и `provision-accounts` API, требует доставляемой почты; в вывод идут только id и счётчики),
                      `local-db-refresh.sh`, `check_schema_drift.py` (сверка моделей с мигрированной схемой), `preflight.sh`,
                      `security-check.sh`, `check.sh` (полный локальный прогон: ruff, pytest, `npm test`, сборка), `dev-env.sh` (окружение `.venv`), `nginx-allowlist.mjs` (`deploy/nginx/routes.mjs` →
                      `deploy/nginx/api-allowlist.conf`), `enqueue-sync.py` (задача через `/sync/trigger`), `sync-log-summary.py`
                      (сводка `sync_*.log`), `report_payload_snapshot.py` (золотой diff ответов отчётов до/после правки),
                      `send_test_email.py` (тестовое письмо)

# Портал (личные кабинеты, multi-tenant)
auth_routes.py      — эндпоинты аутентификации: регистрация, вход, refresh, `/me`, пароль и email-токены, сессии; общие `_user_payload` /
                      `_unique_conflict` / `NewPassword` импортирует и админский модуль
auth_admin_routes.py — админка пользователей и учёток (`/admin/*`, `/portal-accounts`, привязка к YClients, провижининг, рассылка доступов);
                      включает `credential_router`; **монтирует `api.py`** (`/auth` и `/dashboard/auth`) рядом с `auth_routes`; `auth_routes` админский модуль не импортирует — цикла нет
auth_rate_limit.py  — in-memory лимитеры входа, регистрации, сброса и смены пароля и демо-входа (`enforce_auth_rate_limit`,
                      `demo_login_allowed`, `AUTH_RATE_LIMIT_ROUTES`)
auth_deps.py        — FastAPI-зависимости: require_auth, роли, forbid_demo (демо read-only), require_sync_roles (роль для `/sync/*`)
role_capabilities.py — матрица «роль × возможность» поверх `portal_metric_visibility` (каталог `CAPABILITIES`, потолок `configurable_roles`,
                      `effective_capabilities`); лист, БД не читает, читает его `auth_deps._resolve_role_access` (см. «Матрица ролей и возможностей» в `docs/roles-and-access.md`)
auth_hierarchy.py   — `ROLE_LEVEL`: ранги ролей, кто кого заводит и меняет (`assignable_roles`, `can_manage_user`); константы ролей
                      (`PLATFORM_ADMIN_ROLE`, `TENANT_OWNER_ROLE`, `USER_ADMIN_ROLES`, `CREDENTIAL_ADMIN_ROLES`) — литералы `'platform_admin'` /
                      `'owner'` в коде приложения только в определениях (`models.PORTAL_ROLES`, `ROLE_LEVEL`) и миграциях (тесты не в счёт)
open_paths.py       — `OPEN_PATHS`: единственный список маршрутов без аутентификации
create_portal_admin.py — бутстрап `platform_admin` при деплое (create-only, см. «Architecture Patterns»)
auth_service.py     — хэш паролей, JWT, email-токены, отправка почты
auth_sessions.py    — refresh-токены, cookie/CSRF, сессии
auth_scope.py       — AccessContext, скоуп доступа по филиалам; выбор тенанта (`require_tenant_context`, `require_known_portal_account` — см.
                      «API Authentication» в `docs/roles-and-access.md`)
portal_audit.py     — append-only журнал `portal_audit_events`
portal_tenant_ownership.py — кто владеет филиалами тенанта (тенант только из `platform_admin` занятым не считается)
portal_staff_sync.py / portal_account_provision.py — зеркальные строки `staff` портальных пользователей и учётки для сотрудников из CRM
portal_staff_link.py — «Привязать к YClients»: учётка `admin`/`barber` → настоящая строка `staff` (см. «admin и barber»)
set_portal_password.py — вручную задать постоянный пароль существующему пользователю
plan_config.py     — определения статических метрик План/факта (`MetricCatalog` добавляет группы запроса) и категории сотрудников
kpi_groups.py      — KPI-группы услуг: каталог групп периода (`metric_catalog(db, ids, start, end)`, кэш в `db.info`), условия «услуга в группе» /
                      «доп. услуга» **на дату визита**: дата визита в ссылке на факт сравнивается только с константами — отрезок
                      членства `kpi_group_services` выбирается сегментом `group_timeline(db)` (границы всех отрезков; `transaction_group_on(timeline)` /
                      `financial_group_on(timeline)` требуют его аргументом), состояние группы берётся из отрезка `kpi_group_periods`, на который
                      указывает `group_period_from` (равенство, инвариант I); по дате `kpi_group_periods` читают только каталоги и план.
                      Правка действует с 1-го числа текущего месяца, закрытые месяцы не меняются
kpi_group_admin.py — запись групп и привязки услуг к ним (версии отрезков; смена состояния группы режет её членство), список вкладки «Услуги»
                      (`/dashboard/services`, `/dashboard/kpi-groups`)
onboarding_routes.py — онбординг владельца (источник данных, выбор филиалов)
dashboard_routes.py / dashboard_service.py — API и агрегации дашборда (Обзор, План/факт, виджеты)
dashboard_payloads.py — pydantic-модели тел запросов дашборда (ручные факты, Яндекс Пэй, настройки плана, услуги, KPI-группы,
                      видимость метрик, порядок филиалов); `dashboard_routes` импортирует их явно (аннотации там отложены)
dashboard_redaction.py — снятие денег с ответов по ролям: `hide_summary_financials` (Обзор), `hide_plan_fact_financials`,
                      `hide_staff_leaderboard_financials` (рейтинги), `REVENUE_BLOCK_COUNT_FIELDS`; чистые функции над ответом
dashboard_filters.py — листовой модуль предикатов и окон: SQL-условия по фактам (`business_appointment_condition`,
                      `appt_revenue_filters`, `service_paid_filters`, `physical_account_condition`, …), окно отчётности
                      (`reporting_window_clause`, `ReportingWindow`), `DateRange`, `StaffSelection` (`staff_match` / `staff_in`),
                      `factual_now`, месяцы (`month_window`, `month_slices`, `plan_month_range`) и часовой пояс филиала
                      (`branch_timezone`, `company_timezone_names`, `local_event_moment`, `branch_local_moment`), кэш запроса
                      `request_cache(db, name)`; БД читает только `fetch_reporting_windows` и `company_timezone_names`,
                      `dashboard_service` не импортирует
plan_fact_payload.py — чистая сборка ответа План/факта (без БД и `dashboard_service`): ячейки метрик (`metric_cells`), рейтинги
                      (`staff_leaderboards_payload`), плитка «KPI товаров», округление (`round_half_up_int`, `round_metric_value`);
                      нижний слой: округление плана и ручных фактов берут из него, сам он `dashboard_service` не импортирует
staff_roles.py      — кто администратор, а кто барбер в каком месяце (`administrator_role_periods_by_company`,
                      `staff_role_periods_by_company` / `_by_staff`, `staff_role_segments`, `staff_row_category`, порядок строк плана — `plan_row_recency` / `newest_plan_row` / `newest_plan_categories`) и кто относится к периоду
                      (`period_relevant_staff_clause`, `counts_as_staff`, `admin_staff_ids_by_company`); единый вход для строк
                      План/факта, «Текущих ОПЗ» и Обзора администратора — `BranchStaffContext` и генератор `role_segments_with_events`
                      (`RoleSegment`); нижний слой, `dashboard_service` не импортирует; кэши ролей в `db.info` (`ROLE_DERIVED_CACHES`)
                      сбрасывает `drop_role_period_caches`
opz_events.py       — событие ОПЗ на визит: `OpzEvent`, `fetch_opz_events` (правило якорного визита, SQL-префильтр, кэш `db.info['opz_events']`),
                      `scope_opz_events`, `match_opz_events` (чистое сопоставление), базы первых визитов (`first_visit_join`,
                      `first_visit_count`), потолок `OPZ_SURVIVOR_ID_LIMIT`; нижний слой, `dashboard_service` не импортирует
branches.py         — какие филиалы видны запросу и их порядок: `branch_order_by()` (единый порядок всех списков), `fetch_branches`,
                      `resolve_allowed_company_ids` / `branch_company_ids`, порядок владельца (`fetch_tenant_branch_order`,
                      `save_branch_order`); нижний слой, `dashboard_service` не импортирует
manual_fact_values.py — чтение ручных фактов (отзывы, доп. ОПЗ) для витрин: правило подсчёта (`_manual_row_counts_clause` в SQL и
                      его близнец `_manual_row_counts`, `countable_manual_months`), значения по сотрудникам и ролям
                      (`manual_fact_values_by_staff`, `manual_fact_values_for_role_periods`), добавка ОПЗ (`manual_opz_scope_total`,
                      `manual_opz_by_month`, `apply_manual_opz`); нижний слой, `dashboard_service` не импортирует
manual_fact_editor.py — редакторы ручных фактов (отзывы, доп. ОПЗ): чтение строк дня (`fetch_manual_review_facts`,
                      `fetch_manual_opz_facts`, `manual_fact_entry_keys`), запись с оптимистичной блокировкой (`save_manual_facts`,
                      `_write_manual_facts`, `_stored_manual_facts`), `ManualFactConflict` / `ManualFactRowNotOpen`; верхний слой:
                      импортирует `dashboard_service` и из него не реэкспортируется — импортировать имена отсюда
plan_values.py      — чистые правила плана без БД: потолок `MAX_INPUT_VALUE`, разбор набранных чисел (`parse_setting_number`,
                      `normalize_plan_settings_payload`), метрики, которые подразумевает строка плана (`staff_metric_values_from_input`,
                      `calculate_plan_settings_metrics`, `metric_preview`), поля настроек (`BRANCH_SETTING_FIELDS`, `STAFF_INPUT_FIELDS`);
                      нижний слой, `dashboard_service` не импортирует
plan_settings.py    — редактор плана: месяц как сохранён (`fetch_plan_settings`), превью и сохранение (`save_plan_settings`; advisory-замок
                      `PLAN_SETTINGS_LOCK_NAMESPACE`, `PlanSettingsConflict`); верхний слой: импортирует `dashboard_service` и из него
                      не реэкспортируется — импортировать имена отсюда
dashboard_reports.py — реестр отчётов (`REPORT_DEFINITIONS`), диспетчер `fetch_report_data`, сравнение периодов
report_payload.py   — форма ответа отчёта: `ReportRequest`, `card`/`chart`/`table`/`ranking_table`, `ReportInputError`,
                      константы форматов колонок (`MONEY_FORMAT` … `TEXT_FORMAT`, `DATE_FORMAT`)
report_common.py    — помощники нескольких билдеров (`appointment_conditions`, `period_key`/`period_starts`,
                      `month_starts(start, end)` — единственная помесячная ось (длиннее `MAX_PERIOD_BUCKETS` — `ReportInputError`
                      до любого запроса), `percent(part, whole, digits=None)`, подписи месяцев и дат)
reports_finance.py / reports_services.py / reports_clients.py / reports_operations.py /
reports_goods.py / reports_feedback.py / reports_team.py / reports_year_over_year.py / reports_payments.py — билдеры
                      отчётов по группам: «Финансовый обзор» — в finance, «Сравнение по годам» (`YOY_SOURCES`, читатели `fetch_year_over_year_facts` / `fetch_opz_year_facts`) — в year_over_year,
                      читатель платных товаров `fetch_paid_goods_rows` — в goods,
                      «Формы оплаты» и «Яндекс Пэй по сменам» — в payments, «Новые и вернувшиеся» — в clients, «Рейтинги» — в team
report_usage.py     — учёт открытий отчётов и отчёт «Использование отчётов»
payment_methods.py  — формы оплаты и месячный ввод Яндекс Пэй до 01.11.2026 (отчёт `payment_methods`, `/dashboard/payments/yandex_pay`);
                      `DAILY_ENTRY_FROM` — дата перехода на ввод по дням, `fetch_yandex_pay_daily_entries` — чтение дневных строк
yandex_pay_daily.py — Яндекс Пэй по дням и администраторам: распределение безнала по сменам, дневной редактор
                      (`/dashboard/payments/yandex_pay_daily`), источник отчёта `yandex_pay_shifts`
web/                — Vite MPA (dashboard/reports, auth, onboarding, settings, admin, i18n: пока в сборке только ru,
                      переключателя языка нет; en/it лежат в `web/locales` и держатся в паритете — см. `web/locales/README.md`)
deploy/nginx/      — nginx на VM: `routes.mjs` (таблица маршрутов API — единственный источник), `api-allowlist.conf` (генерируется из неё),
                      `static-headers.conf` (заголовки безопасности статики); site-конфиг с доменом и секретом — в приватной документации
```

## Тематические документы: правишь X — читай Y

Здесь только ядро: общие правила и то, что нужно в любой задаче. Инварианты по областям лежат в `docs/` и **в контекст сами не
подгружаются** — перед правкой в области откройте её файл целиком; затрагивает несколько областей — все подходящие. Разделы
ссылаются друг на друга по заголовку: найти (`grep -rnE '^#+ <заголовок>' AGENTS.md docs/`), сомневаетесь — `grep -rn "<идентификатор>" docs/`.

| Правишь | Читай |
|---|---|
| `dashboard_filters.py`, `plan_fact_payload.py`, `branches.py`, `dashboard_service.py` (окно отчётности, база сравнения, корзины клиентов), `dashboard_reports.py`, `reports_*.py`, `report_*.py`, `yclients_analytics.py`, порядок филиалов, сравнение периодов; на фронте `period.js`, `reportingWindow.js`, `reports/` | `docs/reporting.md` |
| ОПЗ (`opz_events.py`), `staff_roles.py`, режим администратора на Обзоре, уволенные сотрудники, уровни барберов, смены, доп. услуги администраторов | `docs/opz-and-staff-attribution.md` |
| `manual_fact*`, `plan_values.py`, `plan_settings.py`, `payment_methods.py`, `yandex_pay_daily.py`, сохранение плана, редакторы ввода, черновики; на фронте `manualEntryEditor.js`, `manualEditors.js`, `editorDrafts.js` | `docs/manual-facts-and-payments.md` |
| `auth_*.py`, `portal_*.py`, `role_capabilities.py`, `open_paths.py`, `onboarding_routes.py`, `data_sources.py`, `yclients_credential*.py`, роли и зеркальные строки `staff` (`models.py`), скоуп `company_ids` / `staff_ids`, скрытие денег и блоков; на фронте `auth.js`, `idleSession.js`, `personalScope.js`, `multiSelect.js` | `docs/roles-and-access.md` |
| `sync_*.py`, `yclients_api.py`, `deploy/`, `.github/workflows/`, nginx | `docs/sync-and-infra.md` |
| `web/`: разметка, стили, графики, навигация, тема, снимок таблицы (по теме файла — см. строки выше: период и отчёты, редакторы ввода, сессия и доступ) | `docs/web-ui.md` |
| `kpi_group*.py`, вкладка «Услуги» (`kpiGroups.js`) | `docs/kpi-groups.md` |
| `dashboard_routes.py`, `dashboard_payloads.py`, `dashboard_redaction.py`, `api.py`, `plan_config.py` — по теме эндпоинта или метрики: отчёты → `reporting`, роли и скрытие денег (`MONEY_METRICS`, `PAYLOAD_MONEY_CODES`) → `roles-and-access`, ввод и план → `manual-facts-and-payments`, KPI-группы → `kpi-groups` | `docs/*.md` |

Сквозные инварианты, которые нарушают чаще всего:
- Окно отчётности филиала стоит на **каждом** пути, считающем факты; новый запрос по фактам обязан добавить и его.
- Определение допов (флаг группы, архив, группа услуги) читается **на дату визита** из отрезка членства, выбранного сегментом `group_timeline` (дату визита сравнивать только с константами: сравнение `appointments.date` со столбцом `kpi_group_*` — лотерея планировщика, измерено 0,3 с → 24 с), и отрезка группы, на который он указывает (`group_period_from`, соединение равенством; флаги группы на таблицу членства не копировать — три провала измерены, см. `docs/kpi-groups.md`), не из зеркальных колонок `KpiGroup`; закрытый месяц правкой не меняется.
- Правило с SQL- и Python-близнецом правится в обоих местах сразу.
- Категория сотрудника за месяц читается одним порядком строк плана (`plan_row_recency`), а не «последней пришедшей» из запроса без `ORDER BY`; сохранение плана не оставляет две категории у человека, которого оно получило (`docs/opz-and-staff-attribution.md`).
- Английские `detail` ошибок, на которые ветвится фронт (KPI-группы, редакторы ввода), — контракт: SPA печатает их дословно, правка строки требует правки `web/`.
- Роль не должна получить то, что скрыто, — лишнее вычищается на сервере, а не прячется на клиенте.
- Ручные факты и Яндекс Пэй пишутся с оптимистичной блокировкой: чужое значение — 409 на весь пакет, ничего не пишется (План сохраняется без неё: побеждает последнее сохранение).
- Тесты не проверяют текст интерфейса, CSS и магические числа; тест называет поломку, которую ловит.

## Code Style & Quality

### Python
- **PEP8** строго, проверять через `ruff check .`
- **Type hints** — где улучшает понимание, не ради формальности
- **Pydantic** — для API request/response schemas
- Максимальная длина строки — 120 символов; её проверяет `ruff check .` (`ruff.toml`: дефолтные правила, E501, DTZ005/DTZ011, B, ASYNC и RUF100 — устаревший `noqa` краснит линтер; игнор только B905)

### Docstrings
- Английский язык
- Только для: публичных API, сложной логики, неочевидного поведения
- Формат: краткое описание + Args/Returns/Raises при необходимости
- НЕ дублировать информацию из сигнатуры функции

### Comments
- Только при максимальной необходимости
- Объясняй "почему", а не "что"
- Код должен быть self-explanatory

### Logging
- Sync-процессы используют `print()` + `TeeWriter` (stdout + файл в `logs/`)
- FastAPI и auth используют стандартный `logging`; логгеры приложения — под `yclients.*` (`yclients.api`, `yclients.auth`,
  `yclients.reports`, `yclients.dashboard`, `yclients.credentials`): handler и уровень `api._configure_logging` вешает на `yclients`,
  логгер с именем модуля теряет всё ниже WARNING
- Логи лаконичные — ошибки, начало/завершение операций, критические решения; не логировать credentials и токены
- Оба движка БД (`database.py`) созданы с `hide_parameters=True`: ошибки БД в логах, `sync_*.log` и `step_results` без блока
  `[parameters: …]` (ПДн клиентов); собственный текст PostgreSQL (`DETAIL: Key (…)=(…)`) остаётся
- Формат sync-файлов: `sync_{timestamp}_{mode}_{trigger}.log`

## Running

```bash
docker compose up -d                    # postgres, api, worker
docker compose run --rm migrate         # alembic migrations
docker compose run --rm sync            # разовая синхронизация
python -m scripts.seed_demo             # host: провижининг встроенного read-only demo tenant в основной БД
cd web && npm run dev                   # frontend: http://127.0.0.1:5173
```

- API: http://127.0.0.1:8000
- Frontend: http://127.0.0.1:5173
- PostgreSQL: 127.0.0.1:5433 (Homebrew `postgresql@16`; на 5432 сидит чужой `postgresql@14`)

### Локальная разработка на копии прода
Боевая база маленькая (~420 МБ, дамп ~26 МБ), поэтому локально держится полная копия —
ни SSH-туннеля, ни staging на сервере не нужно. Docker локально не используется.

#### Обязательный порядок продвижения изменений
- Термин **«локальный staging»** означает локальную полную копию production-БД на `127.0.0.1:5433`.
- Все изменения кода, схемы, миграций и данных сначала выполнять и проверять только на локальном staging.
- По умолчанию production-БД не изменять, deployment не запускать, `git push` не выполнять и изменения
  в `main` не сливать.
- Переход к production (push/merge в `main`, deployment, применение миграций или исправление данных)
  разрешён только после явной команды пользователя в текущей задаче. Просьбы «продолжай», «проверь» или
  «исправь» таким разрешением не считаются.
- Перед запросом разрешения на production предоставить результаты локальной проверки и отдельно перечислить
  предполагаемые действия в production.

```bash
./scripts/local-db-refresh.sh          # заново залить локальную БД из прода (~1 мин)
.venv/bin/python -m uvicorn api:app --port 8000
cd web && npm run dev
```

- Порядок проверки: обновить локальную БД → `python migrate.py` (репетиция миграции)
  → посмотреть на `:5173` → `ruff check .` и `pytest tests/` → пуш.
  Деплой применяет `migrate` к бою сам, откатывать там уже поздно.
- Доступ к VM для дампа — в `.env.local` (`VM_TARGET`, `VM_SSH_KEY`), файл под `.gitignore`;
  реальный хост в репозиторий не коммитить. Дампы лежат вне репозитория, в `DUMP_DIR`.
- Скрипт дропает базу, на которую указывает `.env`, поэтому падает, если `DB_HOST` не локальный **или `DB_PORT` не 5433**
  (SSH-туннель на `localhost:<порт>` ведёт в прод; обход — `LOCAL_DB_REFRESH_ALLOW_PORT=<порт>`). `.env` не исполняется как
  shell, ключи читаются `sed`-ом; приоритет — окружение, `.env.local`, `.env`.

## Database

- **Database name**: `yclients_db`
- **Schemas**: `public` (данные YClients) + `system` (sync state/jobs/runs + портал: аккаунты, пользователи, сессии, email-токены, филиалы)
- **ORM**: SQLAlchemy 2.0 — sync (`Session`) для ETL, async (`AsyncSession`) для API
- **Batch operations**: chunked по DB_BATCH_SIZE (1000)
- **Справочники YClients** живут только в филиальных `*_catalog`: услуги (`service_catalog`), кассы (`account_catalog`),
  категории товаров и товары читает дашборд; `service_category_catalog` — только сам синк (`sync_services` берёт из неё
  категории, когда ответ API их не несёт). Должностей и складов в справочниках нет (не возвращать: их никто не читал):
  уровень барбера — из `staff.position_id` и `staff_position_months`, склад товарной операции — id и название в самой строке
  `goods_transactions`. Глобальных двойников справочников нет; членство услуги в KPI-группе (`kpi_group_services`) на `service_catalog` FK не
  имеет намеренно (см. «KPI-группы услуг»).
- **Concurrency**: pg_advisory_lock, один sync за раз

### Migrations (Alembic)
- Нумерация: `0001_<description>`, `0002_<description>`
- Всегда проверять upgrade и downgrade
- **Модели и боевая схема сверяются скриптом**: тестовая PG-база и `bootstrap_db` строятся из метаданных, прод — из миграций, и
  больше их ничто не связывает. После `python migrate.py` на локальной копии прода — `SCHEMA_DRIFT_DATABASE_URL=<локальная база> python
  scripts/check_schema_drift.py` (его же зовёт `preflight.sh`, когда переменная задана; PG-тест `tests/test_schema_drift.py` читает её же).
  Сверяются колонки и типы, FK с `ondelete`, уникальные ограничения, индексы и их имена; не сверяются значения `server_default`,
  CHECK-ограничения (`ck_portal_users_platform_admin_no_tenant` есть только в боевой схеме) и имена безымянных UNIQUE. Расхождение —
  правка **моделей** (прод уже в целевом состоянии), а не миграция; допустимое отличие записывается в `ALLOWED` с причиной. Индексы
  `system`-таблиц без префикса схемы задаёт `naming_convention` у `Base` (`ix_<таблица>_<колонка>`); индексы, которые `create_all`
  завёл колонкам `sync_state`, `sync_runs` и `sync_jobs` (`mode`, `status`, `requested_at`, `started_at`, `finished_at`, `run_id`…), в
  базе называются `ix_system_…` и объявлены в моделях явно; остальные индексы этих таблиц (`portal_account_id`, `credential_id`) — по соглашению.
- Запуск: `docker compose run --rm migrate` или `python migrate.py`
- Миграции идут с `lock_timeout=30 с` (`database.migration_connect_args` → `alembic/env.py`): DDL, не получивший
  блокировку за 30 с, падает и откатывается, таймер деплоя повторит через 5 минут — вместо очереди за долгим запросом

## Architecture Patterns
- **API (FastAPI)**: async request/DB layer — `AsyncSession` + `asyncpg`; блокирующие legacy-вызовы выносить через `asyncio.to_thread()`
- **ETL pipeline**: синхронный — `Session` + `psycopg2`, requests (не async)
- **Два engine**: async для API (`init_async_database`), sync для ETL (`init_database`)
- **`statement_timeout` = 170 с — только у async-engine API.** Выше `proxy_read_timeout` nginx (150 с): nginx отвечает 504
  раньше, а запрос в базе дорабатывает не дольше 20 с. Starlette не отменяет обычный обработчик при уходе клиента, и брошенные
  медленные отчёты держали бы соединения пула (30 таких — весь пул, `/auth/me` падает по `pool_timeout`). Лимит действует на
  каждое сообщение Execute; отменённый запрос — JSON 500 из общего обработчика (`Internal server error`).
  У sync-engine ETL лимита нет намеренно: шаги синка идут минутами.
- **`plan_cache_mode=force_custom_plan` и `jit=off` — тоже только у async-engine API.** Запросы зависят от значений параметров (филиалы, окно
  дат): generic-план, на который PostgreSQL переключается с 6-го выполнения prepared statement, втрое медленнее и держится на соединении
  навсегда; JIT на планах со стоимостью в миллионах тратит на LLVM больше времени, чем на выполнение. Не убирать без перемера 6-го подряд
  запроса (8 прогонов, не 1). Пулы под `max_connections=100`: API 15 + 15 overflow (`pool_timeout=10`), воркер до ~30, ad hoc 10; один
  uvicorn-процесс, пул API — потолок приложения; новый долгоживущий движок или `--workers` требуют пересчёта.
- **Advisory lock синка берётся только через `SyncControlService.held_lock(engine)`** (контекстный менеджер; отдаёт `acquired: bool`; им
  пользуются `run_sync_job`, холостой проход воркера и `scripts/backfill_staff_schedules.py` — руками `acquire_lock` / `release_lock` не
  вызывать). Замок живёт на отдельном `AUTOCOMMIT`-соединении `lock_conn`: сессионный замок привязан к физическому соединению, а ORM-сессия
  возвращает его в пул на каждом `commit()` — unlock ушёл бы на другое соединение, замок застрял бы, и каждый следующий прогон отвечал бы
  `already_running`. Снятие замка (только если он взят) и `lock_conn.close()` стоят в `finally` менеджера, при любом выходе из тела и даже
  если сам `release_lock` бросил; `run_sync_job` закрывает `control_db` отдельным `finally` вокруг блока, а уведомление идёт после выхода
  из `with`, то есть уже после снятия замка. Новый выход из `run_sync_job` обязан остаться внутри `with`; всё, что может зависнуть или
  упасть (Telegram, сборка сообщения), — после него.
- **Worker queue**: polling sync_jobs таблицы, без Celery/Redis
- **Advisory locks**: предотвращение параллельных sync. Брошенные `running`-строки (`sync_runs`, `sync_jobs`) закрывает холостой
  проход воркера, и только пока лок свободен (`SyncControlService.held_lock`): живой sync, в том числе многочасовой
  `full`, держит лок, поэтому по возрасту такие строки не рвутся. Один `Database` на воркер переиспользуется в `run_sync_job`.
- **Ключи `system.sync_state`** — только то, что читает код: контрольные точки (`transactions_last_success_date:company:<id>`,
  `historical_source_coverage_v1:company:<id>`; ключи `transactional_state_key` / `historical_coverage_state_key` и имена
  источников покрытия `PERSONAL_ACCOUNT_SOURCE` / `STAFF_SCHEDULE_SOURCE` живут в `sync_control.py`, API и дашборд импортируют
  их оттуда, не из `sync_pipeline`), `last_successful_sync_at` (виджет статуса), `last_unscoped_sync_at` (гейт автосинка) и три
  отметки чисток (`last_run_retention_at`, `last_job_retention_at`, `last_report_usage_retention_at`). Состояние прогонов — в
  `sync_runs`; `create_run` / `finish_run` ключей `last_run_*` / `last_successful_run_id` не пишут. Новый ключ — только вместе с читателем.
- **Прогресс прогона — best-effort.** `progress_callback` вызывается из `run_sync_step` и `emit_progress` через `_notify_progress`:
  сбой записи (например, оборванное соединение `control_db` в `sync_orchestrator`) печатает одну строку с именем класса исключения,
  не подменяет результат шага и не обрывает прогон. Колбэк оркестратора при сбое делает `control_db.rollback()` и бросает дальше:
  иначе сессия осталась бы в аборт-состоянии и каждая следующая запись прогресса падала бы тоже.
- **Хранение прогонов**: `purge_old_runs` вместе со строками `sync_runs` удаляет и их файлы логов (`sync_*.log` в
  `SYNC_LOG_DIR`, best-effort): иначе `logs/` росла бы вечно.
- **Режимы синхронизации**: `incremental` (по МСК ежечасно в :35 с 08:35 до 22:35, ночью в 02:35 и 06:35; дочитывает `SYNC_LOOKBACK_DAYS`
  вокруг чекпоинта и убирает в этом окне удалённое в YClients), `refresh` (ночью, перечитывает последние `SYNC_REFRESH_DAYS`), `full`
  (раз в неделю, вся история). См. «Окна синхронизации».
- **Кто запускает синк — два механизма с разными ролями** (решение владельца 09.12.2026: оставить оба). systemd-таймеры (`deploy/systemd/`, на VM
  ставятся руками) — основной планировщик и единственный источник `refresh` и `full`; автопостановка воркера (`SYNC_AUTO_ENQUEUE_*`) — страховка на
  случай остановки таймеров: ставит только `incremental`, пока `last_unscoped_sync_at` старше интервала, поэтому при живых таймерах задач не
  создаёт (`sync_jobs` почти не растёт). Удалять её — только если деплой сам начнёт ставить таймеры; перед этим — `SYNC_AUTO_ENQUEUE_ENABLED=false`
  на неделю без кода.
- **Multi-tenant портал**: `PortalAccount` = тенант, `PortalUser` с ролями (`platform_admin`, `owner`, `branch_admin`, `manager`, `admin`, `barber`); доступ скоупится по филиалам (`company_ids`). Аутентификация email+пароль (не OAuth). `admin` и `barber` — **один уровень доступа под двумя именами**, см. «admin и barber».
- **Креды YClients — две поверхности, и это сознательно** (решение владельца 09.12.2026). Вкладка «Источники» в настройках — самообслуживание
  владельца (добавить, включить/выключить, удалить; филиалы подтягиваются все); раздел админки «Команда» — разбор платформенного админа (правка,
  проверка соединения, выбор филиалов, перенос между тенантами). Бэкенд один (`yclients_credential_routes.py`); возвращаться к вопросу, если
  владельцев станет больше нескольких или владелец попросит выбор части филиалов.
- **API auth**: JWT-сессии в httpOnly-cookie (+ Bearer), refresh-токены с ротацией, CSRF для cookie-запросов. Альтернатива сессии — глобальный `X-API-Key` (full-access; фронтовая сторона — `VITE_API_KEY`, только dev-сборка, см. «API Authentication» в `docs/roles-and-access.md`); `/sync/*` требуют ещё и `X-Sync-Token`, а сессионному пользователю — роль из `CREDENTIAL_ADMIN_ROLES` (`require_sync_roles`, мягкая: ключ API без пользователя проходит — так ходит `scripts/enqueue-sync.py`). Скоуп/роли через `require_auth`/`get_dashboard_access`; демо-аккаунт read-only через `forbid_demo`
- **Почта в console-режиме**: в production (`IS_PRODUCTION`) в лог пишутся только получатель и тема, тело письма (ссылка со
  сбросом/приглашением — bearer-токен) не печатается; вне production виден полный текст. Без SMTP в проде письма не доставляются.
  Ссылка-приглашение живёт `INVITE_TTL_HOURS` (72 ч), сброс пароля — 2 ч (приглашение читают, когда доберутся до почты); в тексте
  письма срок — `{INVITE_TTL_HOURS} часа`, без склонения «дней».
- **Доставляется ли почта — `auth_service.email_is_deliverable()`** (SMTP настроен и режим не console); её значение отдаёт
  `GET /auth/admin/meta` как `invites_deliverable` (больше ничего из конфигурации наружу не идёт). Пока `false`, приглашению некуда
  доехать, поэтому 400: `create-account` и `POST /auth/admin/users` без `password` («учётка, в которую никто не войдёт»), массовое
  заведение `POST /auth/admin/provision-accounts` (пароля не получает), рассылка `POST /auth/admin/distribute-credentials`
  («Invite e-mails need e-mail delivery»: в console-режиме отправка «удаётся» без доставки, и админка отчиталась бы о письмах,
  которых никто не получил). С паролем `create-account` работает как обычно. «Забыли пароль» (публичный) не меняется — он ничего не раскрывает.
- **Бутстрап платформенного админа при деплое — create-only.** `create_portal_admin.py` существующего пользователя не трогает
  (пароль, роль, тенант, активность; печатает `exists, skipped`): иначе каждый деплой откатывал бы смену пароля и включал бы
  деактивированного админа. Перезапись — только явным `--reset-password`, вручную. Как и `set_portal_password.py`, он завершает все сессии и reset-ссылки (`replace_password_sync`). Пароль — из `PORTAL_ADMIN_PASSWORD` в окружении
  контейнера (`env_file: .env`), не из argv. Длиннее 72 байт он может быть только у уже существующего админа (его пропускают): при
  заведении и `--reset-password` такой пароль отклоняется с кодом 2. Деплой заводит только `PORTAL_ADMIN_EMAIL` и
  `PORTAL_EXTRA_ADMIN_EMAILS` (через запятую); зашитых адресов нет. Скрипт и деплой e-mail не печатают (только id): журнал юнита уходит в лог Actions.
- **Скрипт деплоя** не исполняет `.env` как shell (`env_value` читает ключи `sed`-ом); ветка «уже раздаётся эта ревизия» тоже
  проверяет `/health/ready` (иначе упавший после выкладки API читался бы «нечего деплоить»); после неудачных `build`/`migrate`
  тег образа возвращается на прежний. `API_PORT` в контейнере всегда 8000 (`.env` задаёт только порт хоста; `API_HOST` читают
  `docker/entrypoint.sh` (из окружения) и `scripts/enqueue-sync.py`, `API_PORT` — они же, `docker-compose.yml` и скрипт деплоя (порт хоста); `config` их не знает).
- **Шаг CI «Deploy backend on VM»** после `systemctl start` сверяет `/app/REVISION` раздаваемого api с `$GITHUB_SHA` (или его
  потомком): таймер мог начать прогон до пуша, поэтому при несовпадении юнит запускается ещё раз, и если ревизия не та и после
  этого — шаг падает. `post_deploy_sync_*.log` старше 30 дней удаляются при каждом постдеплойном sync.
- **Prod fail-closed**: в production `config` требует сильный `AUTH_JWT_SECRET` (≥ 32 символов) и `SYNC_API_TOKEN` не из заглушек (нижней границы длины у токена нет сознательно: боевой токен короче 32 символов, и подъём порога не дал бы загрузиться api, worker и migrate), `AUTH_COOKIE_SECURE=true` и выключенную публичную регистрацию; `AUTH_REQUIRE_LOGIN=false` допустим только при заданном сильном `API_KEY`; при отправке почты через SMTP (не console) `APP_PUBLIC_URL` обязан быть публичным https-адресом (ссылки в письмах), `LOG_LEVEL` — известным именем уровня

## Testing

```bash
cd web && npm test                      # все web/tests/*.test.mjs по глобу; test:auth — быстрое подмножество (auth-runtime), его зовёт preflight.sh
cd web && npm run scan:auth-tokens      # токены авторизации в исходниках web/ (CI и scripts/check.sh); scan:auth-build — то же по dist
pytest tests/                           # все тесты; `pytest.ini` задаёт `testpaths = tests`
pytest tests/test_sync_parsing.py       # unit без БД
pytest tests/test_api.py                # app-уровень: auth-гейты, sync control, health-пробы, middleware (SQLite in-memory)
pytest tests/test_auth_*.py             # авторизация по темам: сессии, лимитер, пароли, демо, админ-пользователи, тенанты и креды, учётки сотрудников;
                                        # фикстуры `auth_db` / `two_tenants` — в `tests/conftest.py`, общие помощники — `tests/auth_helpers.py`
pytest tests/test_dashboard_*.py        # тесты дашборда лежат по областям (суффикс файла = область; рядом — прежние узкие файлы `filters`, `redaction`, `service_*` и др.): `overview` (Обзор, bundle, видимость денег, каталог услуг, отчёты на цифрах Обзора),
                                        # `plan_fact` / `plan_settings` / `plan_rules`, `year_over_year`, `reporting_window`, `factual_cutoff`, `manual_fact_editor` / `manual_fact_values`,
                                        # `admin_attribution`, `reports_registry`, `branch_scope`; сиды, нужные нескольким областям, — `tests/report_helpers.py`
pytest tests/test_plan_fact_characterization.py tests/test_summary_characterization.py   # форма ответов План/факта и сводки по снимкам `tests/data/*.json`;
                                        # осознанная смена ответа — `PLAN_FACT_SNAPSHOT_UPDATE=1 pytest …` и разбор диффа снимков в ревью (с флагом тест сам с собой проходит)

# Интеграционные (нужен PostgreSQL; тесты дропают схемы `public` и `system`)
# база обязана быть локальной, без query-параметров в URL и оканчиваться на `_test` — иначе тесты откажутся запускаться; в CI переменную задаёт сервис PostgreSQL
TEST_DATABASE_URL=postgresql+psycopg2://<user>@127.0.0.1:5433/yclients_pg_test \
  pytest tests/test_postgres_integration.py

# Весь набор на PostgreSQL (opt-in; основной движок тестов по-прежнему SQLite in-memory, без переменной ничего не меняется).
# Фикстура `async_session` с этой переменной дропает схемы `public` и `system` — защита базы та же, что у TEST_DATABASE_URL.
# Не параллельно с другим прогоном на той же базе; ~5–10 минут. Ночной и ручной прогон — `.github/workflows/tests-postgres.yml`.
TEST_DATABASE_URL=postgresql+psycopg2://<user>@127.0.0.1:5433/yclients_pg_test \
TEST_ASYNC_DATABASE_URL=postgresql+asyncpg://<user>@127.0.0.1:5433/yclients_pg_test \
  pytest tests/
```
В этом режиме внешние ключи по умолчанию выключены (`session_replication_role=replica` на соединениях): тесты кладут `Company(group_id=1)` без
`Group`, чего прод не примет; `TEST_ASYNC_PG_FK=1` включает их, как в проде (очередь слоя 3 — «по мере касания» — в
`tech_debt/stage2/S2-13-tests-on-postgres.md`). Явные `id` в тестах PostgreSQL-последовательность не видит: после каждого flush её выравнивает
`realign_sequences` (`tests/conftest.py`); таблицу схемы `system` тест, который подделывает её отсутствие, дропает с указанием схемы (`DROP TABLE system.portal_branches`): без неё PostgreSQL таблицу не находит (`search_path`).

## Security
Раздел «API Authentication» (сессии, `X-Proxy-Secret`, refresh-cookie) лежит в `docs/roles-and-access.md`, «Фронтенд на VM: nginx, same-origin» — в `docs/sync-and-infra.md`.

### Credentials & Secrets
- Все секреты через `.env` — НИКОГДА не коммитить
- `.gitignore` содержит: `.env`, `*.log`, `logs/`
- docker-compose: переменные через `env_file`, не hardcode
- Перед коммитом: убедиться, что нет секретов в diff

### SQL Safety
- Прикладные запросы используют SQLAlchemy ORM/Core и параметризованные выражения
- Raw SQL допустим для инфраструктурных операций: advisory locks, атомарный claim очереди и bootstrap/maintenance; user input нельзя интерполировать в SQL
- Параметры запросов валидируются типами FastAPI/Pydantic (например, `date`): мусор — 422

### Public Repository Hygiene
- Do not commit production hosts, IP addresses, DNS, routing diagrams or deployment runbooks
- Do not commit real Google Sheets IDs or URLs with business data
- Keep SSH, systemd, nginx and CI/CD operational details in private documentation

### Pre-commit Checks
- `ruff check .` — линтер
- CI запускает `gitleaks` с `.gitleaks.toml` для поиска секретов, production IP в `VM_HOST` / `VM_API_ORIGIN` и опубликованных Google Sheets URL
- Локально, если установлен `gitleaks` (macOS: `brew install gitleaks`): `gitleaks git --config .gitleaks.toml --redact .`

## Common Patterns

### Добавление нового endpoint
1. Портальные/дашборд-эндпоинты — в `auth_routes.py` (сессии) / `auth_admin_routes.py` (админка) / `dashboard_routes.py` / `onboarding_routes.py`
   с зависимостями доступа (`get_dashboard_access`, роли); модель в `models.py` и тест рядом, `api.py` не трогаем (новый роутер — другое дело: его монтирует `api.py` под обоими префиксами, `/auth` и `/dashboard/auth` (или `/onboarding` и `/dashboard/onboarding`), иначе на сайте он отвечает 404 — симметрию держит `test_every_portal_route_is_served_under_both_prefixes`). На мутации навешивать `forbid_demo` (демо read-only).
   Кто может войти на маршрут, назван в таблице `ACCESS_CONTRACT` (`tests/test_route_access_contract.py`): новый маршрут вносится туда осознанно, роли — литералами;
   тест читает цепочку зависимостей, поэтому сужение роли внутри тела маршрута (`_require_capability`, `_require_owner`) он не видит.
   Все скалярные id в query/path/header/телах — `Int32Id` из `api_types.py` (весь диапазон int32, иначе 422: номер вне него упал бы на
   int32-колонке 500-кой; знак не проверяется — id демо-тенанта отрицательные); списки в телах — не длиннее `MAX_BODY_ITEMS`.
   Настройки тенанта (`/dashboard/metric-visibility`, `/dashboard/branch-order` — через `_require_visibility_portal_account_id`): у ключа API и
   платформенного админа своего тенанта нет, поэтому они обязаны назвать его заголовком `X-Portal-Account-Id` (400 без него или с
   несуществующим id: иначе неизвестный id всплывал бы 409 от внешнего ключа); «самого маленького id» и автосоздания аккаунта из GET нет.
   `/dashboard/services*` его не требует (каталог и привязка групп идут по филиалам; группы тенанта — `/dashboard/kpi-groups`, ему нужен). `ValueError` сервиса в этих роутах превращается в 400 одним
   `_value_error_as_400()` вокруг всего try/except (а не вместо узких обработчиков 409), вторую копию писать не надо; он же пишет
   в `yclients.dashboard` одну строку `info` — класс исключения и текст (экранированный, не длиннее 200 символов: текст бывает эхом ключа тела).
   Вызов сервиса с параметром `force_allowed` (`fetch_branches`, `fetch_staff`, `save_*`, редакторы) обязан его назвать: маршруты берут флаг
   из `query_scope` / `user_branch_ids(ctx)` (у ключа API это явный `False`, не умолчание), отчёты с уже разрешённым скоупом ставят
   `True`. Без флага отсутствующий список филиалов откатывается к `portal_branches` всех тенантов, а пустая таблица читается как «все
   филиалы»; `tests/test_force_allowed_contract.py` находит такие функции обходом кода сам и падает на вызове без флага.
2. Маршрут в таблицу `deploy/nginx/routes.mjs`, затем `node scripts/nginx-allowlist.mjs > deploy/nginx/api-allowlist.conf` (локально всё
   работает и без этого, на сайте запрос вернёт 404); `web/tests/nginx-allowlist.test.mjs` падает на устаревшем файле. Вложенный путь
   (`plan/settings`, `payments/yandex_pay`) достаточно внести в таблицу. Файл ставится на VM по приватному ранбуку (копия в `/etc/nginx` и
   `nginx -s reload`; пока этого нет, маршрут на сайте отвечает 404, шаг CI печатает warning). Клиентские заголовки запроса, кроме явного
   списка (`Accept`, `Content-Type`, `Cookie`, `User-Agent`, `X-CSRF-Token`, `X-Portal-Account-Id`), nginx отбрасывает: новому заголовку
   нужен `proxy_set_header` в site-конфиге (приватная документация).
