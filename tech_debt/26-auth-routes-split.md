# 26. Раскол `auth_routes.py`

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | M | низкий | 02, 03, 15 | AU-2, AU-10, AU-11, AU-12 |

## Проблема

`auth_routes.py` — 1477 строк, 26 маршрутов. Три разные темы живут в одном файле:

1. **Сессии и регистрация** (register / login / refresh / me / пароль / сессии) — `:1-733`.
2. **Админка пользователей и учёток** (~740 строк, `:734-1477`): `/admin/meta`, `/portal-accounts`, `/admin/users` (list/create/patch/delete),
   staff-links (GET/POST/DELETE), `/admin/provision-accounts`, `/admin/staff/{id}/create-account`, `/admin/initial-passwords`,
   `/admin/distribute-credentials` и их помощники.
3. **Лимитер запросов** (`:384-465`): in-memory состояние и функции, не имеющие отношения к маршрутам.

`tests/test_auth.py` — 5022 строки, 129 тестов в одном файле; админские и сессионные тесты перемешаны.

Дополнительно: `_manual_fact_scope` / `_yandex_pay_scope` (`:577-607`) тянут в модуль авторизации `manual_fact_entry_keys`
(`dashboard_service`), `has_yandex_pay_entry` (`yandex_pay_daily`), `DAILY_ENTRY_FROM` (`payment_methods`) ради одного `/me`.

## Где

- Админский регион: `_active_admin_portal_account_id`, `_active_admin_branch_ids`, `_same_tenant`, `_tenant_scoped_users`,
  `_validate_company_ids_in_tenant`, `_validate_company_ids_exist`, `_load_staff_link_target`, `_staff_link_errors`, `_load_staff_links`,
  `_load_access_branch_ids_by_user`, `_needs_staff_link`, `_provisioned_payload`, `_staff_payload`, `_load_manageable_staff`.
- Админские модели запросов (`:165-195`): `AdminStaffCreateAccountRequest`, `DistributeCredentialsRequest`, `AdminUserUpdateRequest`,
  `AdminStaffLinkRequest`, `AdminUserCreateRequest`.
- Лимитер (`:384-465`): `_DEMO_LOGIN_WINDOW_SECONDS`, `_DEMO_LOGIN_MAX_PER_WINDOW`, `_RATE_LIMIT_SWEEP_INTERVAL_SECONDS`,
  `_demo_login_hits`, `_auth_rate_limit_hits`, `_last_rate_limit_sweep`, `_sweep_idle_rate_limit_keys`, `_auth_rate_limit_client_ip`,
  `_check_rate_limit_bucket`, `enforce_auth_rate_limit`, `_demo_login_allowed`; `AUTH_RATE_LIMIT_ROUTES` (`:118`) читается только внутри
  `auth_routes` (`:297, 364, 685, 701`).
- Общие для обеих половин: `_user_payload`, `_unique_conflict` (регистрация/login/me и админка) — риск циклического импорта.
- `credential_router` (`yclients_credential_routes`) включается в `auth_routes` на `:117`.
- Роутер монтируется дважды: `/auth` и `/dashboard/auth` (`api.py:239-240`).
- Ссылки в тестах: 63 строки `auth_routes` в `test_auth.py`, 5 в `test_portal_admin.py`; 22 строковых monkeypatch `auth_routes.AUTH_RATE_LIMIT_*`;
  24 использования приватных имён (`_auth_rate_limit_hits`, `_demo_login_hits`, `_sweep_idle_rate_limit_keys`, `_last_rate_limit_sweep`,
  `_DEMO_LOGIN_MAX_PER_WINDOW`, `_queue_auth_email`, `_auth_emails_in_flight`); `email_is_deliverable` и `send_account_invite_email`
  патчатся в `test_auth.py` (52, 2953, 2966, 2999, 3018, 3024, 3105, 3187) и `test_portal_admin.py` (63, 401, 442).
- Autouse-фикстура `_reset_demo_login_limiter` (`test_auth.py:3273`) чистит состояние лимитера на весь модуль.
- AU-12: `YClientsDataSourceAdapter.materialize_branches` (`data_sources.py:187-257`).

## Что сделать

Порядок: после 03 (аудит админских маршрутов правит те же функции) и 15; **задача 02** добавляет ключ `change_password` в `AUTH_RATE_LIMIT_ROUTES` и вызов `enforce_auth_rate_limit` —
**26 делается строго после 02** (иначе конфликт в переезжающем коде); в `auth_rate_limit.py` едет уже дополненная таблица. Один коммит на шаг ниже, поведение и пути
не меняются.

1. **`auth_rate_limit.py`** (AU-10): вынести состояние и функции лимитера и `AUTH_RATE_LIMIT_ROUTES`. `auth_routes` импортирует
   `enforce_auth_rate_limit`, `_demo_login_allowed` (переименовать в публичное имя). Тесты и фикстура указывают на новый модуль.
2. **`auth_admin_routes.py`** (AU-2): админский регион и админские модели запросов — свой `APIRouter`. Общие `_user_payload` и
   `_unique_conflict` админский модуль импортирует из `auth_routes`; **`api.py` сам монтирует `auth_admin_routes.router`** под `/auth` и
   `/dashboard/auth` (так `auth_routes` не импортирует админский модуль — цикла нет). Альтернативы: вынести два помощника в маленький
   модуль или оставить include в `auth_routes`; не `auth_service` (там нет fastapi). `credential_router` можно подключить рядом с админским.
   В модуле без `from __future__ import annotations` аннотации обработчиков не требуют импорта, с ним — каждое имя в аннотациях
   обязано быть импортировано в модуле обработчика.
3. **`/me`-хелперы** (AU-11): `_manual_fact_scope`, `_yandex_pay_scope` переехать вместе с `/me` в модуль сессионных маршрутов либо
   остаться; цель — чтобы `auth_routes` не тянул `dashboard_service`/`payment_methods` ради одного эндпоинта. Если выигрыш не виден — оставить.
4. **AU-12 (необязательно, ценность низкая):** цикл по компаниям в `materialize_branches` (Group/Company/PortalBranch upsert и перенос) —
   в `portal_tenant_ownership`. `data_sources` уже импортирует `portal_tenant_ownership`, а `companies_claimed_elsewhere` остаётся в
   `data_sources`: обратного импорта нет. Метод адаптера остаётся (его зовут `tests/test_data_sources.py`, `tests/test_portal_admin.py:499`).
5. Разнести `tests/test_auth.py` по темам (после задачи 20 — по её правилам): сессии/cookie/csrf/refresh (тесты 1-9, 20, 86, 94, 113, 116-121,
   127-128), лимитер и `client_ip` (29-33, 72, 110-112, 114-115), регистрация/токены/пароль (26-28, 53, 87-91, 100-108), демо (69-75),
   админ-пользователи и иерархия (35-43, 49-50, 77-78, 95-99, 123-129), креды/тенанты/онбординг (10-19, 22-25, 34, 44-48), учётки
   сотрудников, provision, distribute (51-52, 54-68, 79-85). Номера приблизительные (индекс в файле). Фикстуры `auth_db`, `_Api`, `_bearer`,
   `two_tenants`, `_issue`, `_rotate`, `_session_row`, `_request`, `PUBLIC_PATHS` — в общий модуль/`conftest.py`; `_reset_demo_login_limiter` — в
   `tests/conftest.py`, указывая на `auth_rate_limit`, иначе состояние потечёт между файлами.
6. AGENTS.md: строка `auth_routes.py` в «Structure», новые модули; ссылки на `auth_routes.py` в тексте.

## Тесты (сначала)

1. **Характеризация до переноса** (одноразово): сравнить `app.openapi()` и отсортированный список `app.routes` до и после — должны совпасть.
2. **Контракт маршрутов — владелец задача 05** (`tests/test_demo_write_contract.py` обходит `api.app.routes`; здесь второй тест не заводить).
   Если к моменту 26 задача 05 не влита — достаточно одноразового сравнения из п. 1; при влитой 05 её тест обязан остаться зелёным. Для
   справки, что 05 может сверять: отсортированные `(path, methods, имена зависимостей, присутствие forbid_demo)`. Роли `require_roles` читать из `call.__closure__[0].cell_contents`: у всех замыканий одинаковый `__name__`.
3. Существующий структурный тест «каждый маршрут, кроме публичных, требует credentials» (`test_auth.py:~4855`) обходит `app.routes` — после
   монтирования админского роутера из `api.py` он обязан остаться зелёным.
4. После переноса поправить monkeypatch-цели: `AUTH_RATE_LIMIT_*` → `auth_rate_limit`; `email_is_deliverable`, `send_account_invite_email` →
   `auth_admin_routes` (`email_is_deliverable` используется только админским кодом: `830, 993, 1307, 1340, 1417`). Остаются в `auth_routes`:
   `AUTH_PUBLIC_REGISTRATION_ENABLED`, `AUTH_EMAIL_VERIFY_REQUIRED`, `verify_password`, `get_async_session_factory`, пара
   `_queue_auth_email` / `_auth_emails_in_flight` (`:647-675`).
5. Все существующие тесты зелёные без изменения ассертов; `/me`: `test_me_reports_the_manual_fact_scope`, `test_me_reports_the_yandex_pay_scope`.

## Подводные камни

- После переноса неверная цель monkeypatch даёт `AttributeError` — громко, но их 40+: править одним проходом с grep.
- Забытая фикстура лимитера в `conftest.py` не падает, а делает тесты зависимыми от порядка запуска.
- Два монтирования (`/auth`, `/dashboard/auth`): оба должны получить и админский роутер.
- `deploy/nginx/routes.mjs` не меняется (пути те же); тест `nginx-allowlist` это подтверждает.
- Задача 03 добавляет аудит в админские функции, задача 27 меняет их внутренности: не мержить 26 параллельно с ними.

## Готово, когда

- [ ] `wc -l auth_routes.py` существенно меньше (ориентир — вдвое), админские маршруты в `auth_admin_routes.py`, лимитер в `auth_rate_limit.py`.
- [ ] Сравнение `openapi()` до/после — идентично; тест контракта маршрутов зелёный.
- [ ] `.venv/bin/python -m pytest tests/ -q`, `.venv/bin/ruff check .` чисты; `cd web && npm test`.
- [ ] AGENTS.md («Structure») обновлён.

## Не делать

- Не менять пути, методы, зависимости, тексты ошибок и порядок проверок маршрутов.
- Не переносить `_user_payload` / `_unique_conflict` в `auth_service` (там нет fastapi).
- Не делать AU-12 ради самого переноса, если выигрыш неочевиден.
- Не менять семантику лимитера (ключи, окна, очистка) — только место.
