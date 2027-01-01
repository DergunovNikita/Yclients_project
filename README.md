# YClients BI System

Мультитенантный аналитический сервис: синхронизирует данные YClients в PostgreSQL, отдаёт портал и продуктовые отчёты через FastAPI и обслуживает Vite-интерфейс.

## Формулы среднего чека

- Общий: положительные оплаты услуг завершённых визитов, товаров и пополнений личных счетов, делённые на сумму уникальных клиентов завершённых визитов, завершённых записей без клиента и уникальных товарных документов.
- По услугам: оплаченные услуги / завершённые записи.
- По товарам: оплаченные товары / количество проданных товарных единиц.
- По допуслугам: оплаченные допуслуги / количество оказанных допуслуг.

Доход общего среднего чека относится к дате платежа, клиентская часть знаменателя — к дате визита. До подтверждённой синхронизации детализированных финансовых транзакций API возвращает `average_check.source_status = "partial"`.

## Контракты dashboard

Правила, на которых держатся цифры Обзора, План/факта и отчётов (ОПЗ, ручные факты, окно отчётности, база сравнения), описаны
в тематических документах: [отчётность](docs/reporting.md), [ОПЗ и атрибуция администраторов](docs/opz-and-staff-attribution.md),
[ручные факты, план и Яндекс Пэй](docs/manual-facts-and-payments.md), [роли и доступ](docs/roles-and-access.md),
[KPI-группы](docs/kpi-groups.md); общее ядро правил — `AGENTS.md`.

- Процентные настройки планов API принимает и возвращает в диапазоне `1–100`; в PostgreSQL они продолжают храниться как доли `0–1`.

## Что входит в проект

- `api.py` - FastAPI-приложение: подключает роутеры портала и дашборда, health-пробы, постановка sync в очередь и статус
- `auth_*.py` - аутентификация, сессии, роли и скоуп доступа по филиалам
- `onboarding_routes.py` / `yclients_credentials.py` - онбординг и зашифрованные credentials YClients
- `sync_pipeline.py` - ETL pipeline YClients -> PostgreSQL
- `sync_worker.py` - worker, который обрабатывает queued sync jobs
- `main.py` - ручной CLI-запуск синхронизации
- `migrate.py` - применение Alembic миграций
- `dashboard_service.py` / `dashboard_routes.py` / `dashboard_reports.py` — агрегаты и отчёты продуктового дашборда (JSON)
- `web/` - Vite MPA: дашборд, отчёты, auth, onboarding, settings и admin
- `deploy/nginx/` - nginx на VM: таблица маршрутов API (`routes.mjs`), из неё `scripts/nginx-allowlist.mjs` генерирует `api-allowlist.conf`; `static-headers.conf` - заголовки безопасности статики
- `docker-compose.yml` - запуск `api`, `worker` и PostgreSQL (на VM); локальная разработка идёт без Docker
- `sync.sh` - ручной запуск one-shot sync через Docker Compose

## Стек

- Python
- FastAPI
- SQLAlchemy
- Alembic
- PostgreSQL
- Docker Compose

## Дашборд

Каталог [`web/`](web/) содержит Vite MPA: основной Chart.js dashboard/reports и отдельные страницы auth, onboarding, settings и admin. В локальной разработке Vite проксирует запросы в FastAPI; production-сборка раздаётся nginx на VM и ходит в API тем же origin под `/api`.


## Быстрый старт

Ниже — запуск через Docker Compose: так проверяют путь Docker/VM. Повседневная локальная разработка идёт на полной копии
production-БД (`./scripts/local-db-refresh.sh`, PostgreSQL на `127.0.0.1:5433`, без Docker) —
порядок описан в `AGENTS.md`, раздел «Локальная разработка на копии прода».

### 1. Подготовить окружение

```bash
cp .env.example .env
```

Заполните минимум:

- `APP_ENV=local` для локального запуска
- `DB_PASSWORD`
- `SYNC_API_TOKEN`
- стабильный `AUTH_JWT_SECRET` длиной не менее 32 символов
- стабильный `PORTAL_CREDENTIALS_ENCRYPTION_KEY` длиной не менее 32 символов
- `AUTH_COOKIE_SECURE=false` и `AUTH_CONSOLE_EMAIL=true` для локального HTTP без SMTP

Учётные данные YClients в `.env` не задаются: они сохраняются в зашифрованном виде через onboarding/admin.

### 2. Применить миграции

```bash
docker compose run --rm migrate
```

### 3. Поднять сервисы

```bash
docker compose up -d postgres api worker
```

После запуска будут доступны:

- API: `http://127.0.0.1:8000`

### 4. Запустить frontend

```bash
source scripts/dev-env.sh
cd web
npm ci
npm run dev
```

Frontend будет доступен на `http://127.0.0.1:5173`. Зарегистрируйте владельца через `register.html`; при локальном `AUTH_CONSOLE_EMAIL=true` ссылка подтверждения появится в логах API. Затем onboarding сохранит credentials, предложит выбрать филиалы и поставит начальную синхронизацию в очередь.

## Полезные команды

Проверка контейнеров:

```bash
docker compose ps
```

Ручной one-shot sync:

```bash
./sync.sh incremental manual cli
./sync.sh refresh manual cli      # перечитать последние SYNC_REFRESH_DAYS с очисткой окна
./sync.sh full manual cli         # то же по всей истории
```

Логи worker:

```bash
docker compose logs -f worker
```

Smoke check local API:

```bash
curl http://127.0.0.1:8000/health
```

## Демо-режим

Общий read-only демо-стенд с синтетическими данными — чтобы показывать дашборд
потенциальным клиентам без реальных данных YClients. Кнопка «View demo» на странице
входа делает беспарольный вход (`POST /auth/demo-login`) и открывает дашборд с
демо-баннером; любой запрос на запись под демо-сессией возвращает `403`. Если стенд
не провижинен, `/auth/demo-login` отвечает `503` — кнопка показывает ошибку.

Демо живёт в **основной базе как отдельный portal tenant**:
`PortalAccount(is_demo=True)` с синтетическими филиалами `source_type='demo'`.
Это не отдельный сайт и не отдельная БД.

### Запуск в основной БД

Создать или переиспользовать встроенный read-only демо-тенант:

```bash
python -m scripts.seed_demo
```

Скрипт можно запускать рядом с реальными tenant'ами: он создаёт только demo account,
demo owner и demo companies. Реальные компании не удаляются и не перезаписываются.

### Что создаётся

- N синтетических компаний с `source_type='demo'` и активностью (клиенты, услуги, записи, продажи);
- один `PortalAccount(is_demo=True)` и по одному `PortalBranch` на компанию;
- беспарольный демо-владелец `demo@portal.local` (`is_demo=True`).

Флаги `seed_demo`: `--companies`, `--days`, `--staff-per-company`,
`--appointments-per-day-min/--appointments-per-day-max`. Услуги, товары, кассы и клиенты задаются самим
генератором (`demo_activity`), отдельных флагов для них нет.
Повторный запуск переиспользует стенд и доливает активность до сегодняшнего дня. История короче окна (`--days`
по умолчанию — полтора года) пересоздаётся целиком: так же поступает и worker, у него окно своё.

### Свежие даты

Делать ничего не нужно: sync worker раз в день сам доливает демо до сегодня и убирает дни старше окна.
Без worker'а то же делает повторный `python -m scripts.seed_demo`; удалять демо-данные вручную не нужно.

## Тесты

Локальное окружение проекта уже содержит Python tooling и Node.js в `.venv/bin`
(dev-инструменты — `pytest`, `ruff` и т. д. — ставятся из `requirements-dev.txt`;
`requirements.txt` — только то, что нужно рантайму и Docker-образу).
Для ручных команд в текущем shell:

```bash
source scripts/dev-env.sh
node --version
npm --version
pytest --version
```

Быстрый гейт перед коммитом (ruff + syntax + fast pytest + gitleaks):

```bash
./scripts/preflight.sh
```

В `.github/workflows/deploy-vm.yml` перед деплоем обязательно проходят `ruff check .`, `pytest`
и frontend-проверки (`npm test`, `scan:auth-tokens`, `build`, `scan:auth-build`).

В CI отдельный workflow `.github/workflows/security.yml` запускает:

- `gitleaks` остаётся в deploy workflow как full-history secrets gate;
- `pip-audit` и `npm audit --audit-level=high` делают коммит красным при известных уязвимостях, но деплой не блокируют:
  `deploy-vm.yml` от `security.yml` не зависит;
- `Checkov` (Dockerfile, GitHub Actions, secrets) блокирует `security.yml` при находках; `Semgrep` работает как report/SARIF check для triage.

`pip-audit` падает на любой известной Python vulnerability: у Python advisory
severity доступна не всегда, поэтому high/critical threshold применяется явно
только к `npm audit`.

Frontend audit — штатный `npm audit --audit-level=high`: любой high/critical в зависимостях
(включая dev) делает проверку красной. Allowlist исключений не ведётся; если понадобится первая suppression,
добавлять её отдельным решением после risk review.

Локального двойника этих проверок нет: версии инструментов закреплены в `security.yml`, и второй их набор расходился бы с первым.
Локально — только поиск секретов: `gitleaks git --config .gitleaks.toml --redact .`; `preflight.sh` проверяет им же изменения, подготовленные к коммиту.

Краткий разбор последнего sync-лога (top slowest шаги + ошибки):

```bash
python scripts/sync-log-summary.py            # последний лог
python scripts/sync-log-summary.py --last 5   # сводка по последним 5 запускам
```

Постановка sync-джобы без ручного curl (авто-читает `.env`):

```bash
python scripts/enqueue-sync.py --tenant 1 --mode incremental
python scripts/enqueue-sync.py --tenant 1 --mode refresh          # перечитать последние SYNC_REFRESH_DAYS
python scripts/enqueue-sync.py --global --mode full --dry-run   # печатает curl
python scripts/enqueue-sync.py --status                          # текущий статус
```

Полная проверка backend + frontend build:

```bash
./scripts/check.sh
```

Локальные unit/API тесты:

```bash
./scripts/check.sh tests/test_sync_parsing.py tests/test_api.py tests/test_dashboard_overview.py
```

Postgres integration tests (they drop the `public` and `system` schemas, so the database must be local, end with `_test`
and the URL must have no query parameters — the tests refuse to run otherwise):

```bash
TEST_DATABASE_URL=postgresql+psycopg2://<user>@127.0.0.1:5433/yclients_pg_test \
./scripts/check.sh tests/test_postgres_integration.py
```

## Примечания

- предметные BI-таблицы пересобираются миграциями и последующим full sync
- `system.*` таблицы состояния и истории запусков сохраняются отдельно
- production deployment details intentionally live outside this public repository
