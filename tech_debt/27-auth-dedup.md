# 27. Дубли в авторизации

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | M | средний | 26 | AU-3, AU-5, AU-7, AU-13 |

> После задачи 26 админские функции (`admin_*`, `_active_admin_portal_account_id`, `_load_staff_link_target`) лежат в `auth_admin_routes.py`; номера строк `auth_routes:NNN` ниже относятся к файлу до раскола.

## Проблема

1. **AU-3. Выбор тенанта — четыре варианта** с разными статусами и текстами, SPA печатает `detail` дословно (разнобой виден только в тестах).
2. **AU-5. Загрузка целевого пользователя** повторена трижды (`admin_update_user`, `admin_delete_user`, `_load_staff_link_target`).
3. **AU-7. Литералы ролей** `'platform_admin'` (~27 вне определений) и `'owner'` вместо констант `auth_hierarchy`.
4. **AU-13. Мелочи:** `YClientsCredentialCreateRequest`/`UpdateRequest` без `extra='forbid'`; `HTTPException` внутри `auth_hierarchy`.

## Где

**Варианты выбора тенанта (статус / detail):**
- A `auth_routes._active_admin_portal_account_id` (`:734`): не платформенный — `actor.portal_account_id`; платформенный без заголовка — 400
  `X-Portal-Account-Id is required`; неизвестный — 400 `Unknown portal_account_id`. Используется и `_active_admin_branch_ids`; 8 вызовов в админке.
  Отдельно inline в `admin_create_user` (`:999-1022`): `Unknown portal_account_id` дважды и 400 `portal_account_id is required for tenant users`.
- B `yclients_credential_routes`: `_load_credential` (`:83`) — платформенный без заголовка 400 `X-Portal-Account-Id is required`, чужой тенант 404
  `YClients credentials not found`; `_credential_account_id` (`:104`) — 400 `portal_account_id is required`, нет тенанта 403 `Tenant account is
  required`, чужой 403 `Cannot manage credentials for another tenant`; `_validated_credential_account_id` (`:116`) — неизвестный 404
  `Portal account not found`; `_credential_failure_audit_tenant_id` (`:186`).
- C `dashboard_routes._require_visibility_portal_account_id` (`:680`): full_access берёт заголовок; проверка существования — 400
  `unknown X-Portal-Account-Id`; нет — 400 `X-Portal-Account-Id is required`. 9 вызовов.
- D `auth_scope.require_tenant_context` (`:259`): full_access без `allow_full_access` — 400 `Tenant scope is required`; платформенный без тенанта — 400
  `X-Portal-Account-Id is required`; нет тенанта 403 `Tenant account is required`. Зовут `api.py:310,370`, `dashboard_routes:928,1049`. Существования не проверяет.

**Тесты, держащие эти тексты:** `X-Portal-Account-Id is required` (test_branch_order, test_auth:1034, test_report_usage,
test_dashboard_routes_refactor, test_kpi_group_api); `unknown X-Portal-Account-Id`; `Portal account not found` (test_auth 778, 867, 973);
`portal_account_id is required` (test_auth:776). **Не покрыты:** `Unknown portal_account_id`, `Tenant account is required`,
`Tenant scope is required`, `Cannot manage credentials for another tenant`. В `web/src` ветвления по этим строкам нет.

**AU-5:** порядок во всех трёх — пользователь 404 → самого себя 403 → `_same_tenant` 404 → филиалы → `assert_can_manage_user`. Тексты «себя»
различаются: `Cannot manage your own account here` (update, staff-link) против `Cannot delete your own account` (delete). Delete читает
филиалы актора до проверки тенанта (лишний запрос).

**AU-7:** `'platform_admin'`: auth_routes 10, yclients_credential_routes 6, auth_scope 3, по одному в auth_service, dashboard_routes, report_usage,
plan_config, auth_deps, portal_tenant_ownership, portal_staff_sync, create_portal_admin ×2. `'owner'`: auth_routes 7, ещё onboarding_routes,
dashboard_routes, auth_service, plan_config, auth_scope, portal_staff_sync. Константы есть в `auth_hierarchy`: `PLATFORM_ADMIN_ROLE`,
`TENANT_OWNER_ROLE`, `USER_ADMIN_ROLES`, `CREDENTIAL_ADMIN_ROLES`; используется только в `dashboard_service:75`.
`dashboard_routes._require_visibility_admin` (`:1437`) с литералом `('owner','platform_admin')` равен `CREDENTIAL_ADMIN_ROLES` и определён
после первого использования (`:821`). `auth_hierarchy` импортирует `models`, поэтому `models` не должен импортировать `auth_hierarchy`.
`auth_routes:988` `body.role not in BRANCH_SCOPE_ROLES` — см. «Подводные камни».

**AU-13:** модели кредов — `yclients_credential_routes`; SPA шлёт только `title, is_active, company_ids, portal_account_id` (платформенный),
`partner_token, login, password` (`admin.js` 1465-1500; `settings.js` — `title, partner_token, login, password` и `{is_active}`).

## Что сделать

1. **Характеризация сначала** (раздел «Тесты»), затем правки по одной.
2. **AU-3 (честный минимум).** Маленький общий помощник «тенант из заголовка существует» с параметрами для реальных различий
   (статус/текст неизвестного id). Каждое место сохраняет **свои** status и detail. B и D сохраняют свою обработку входа (разные правила для
   full_access и ролей). Объединять тексты нельзя — их печатает SPA.
3. **AU-5.** `_load_manageable_user(db, actor, user_id, *, self_detail)`: сохраняет порядок 404 до 403 и разные `self_detail`; delete
   перестаёт читать филиалы до проверки тенанта только если порядок ответов от этого не меняется (иначе оставить).
4. **AU-7.** Заменить литералы на `PLATFORM_ADMIN_ROLE` / `TENANT_OWNER_ROLE` / `CREDENTIAL_ADMIN_ROLES` (`_require_visibility_admin` — на
   `CREDENTIAL_ADMIN_ROLES`, переопределение выше первого использования не нужно). Для `auth_routes:988` — именованная константа «роли без
   личной строки» (`models.PORTAL_MIRROR_POSITIONS` = `PORTAL_ROLES` − {admin, barber} — точное множество) вместо `BRANCH_SCOPE_ROLES`.
5. **AU-13.** `extra='forbid'` для создания и правки кредов — **решение владельца**: для SPA безопасно, для внешних клиентов это
   поведение (тихое игнорирование → 422). `HTTPException` в `auth_hierarchy` — оставить, если нет реальной причины. `from_user`
   `company_ids or []` — не менять (безвредно, платформенный админ без заголовка получает 403 `No branch access assigned` в любом случае);
   максимум поправить комментарий поля.

## Тесты (сначала)

1. Параметризованный тест статуса и `detail` для каждого варианта A–D и inline-ветки `admin_create_user` — в том числе четыре непокрытых
   текста. Ловит: случайное объединение текстов.
2. Параметризованный тест AU-5 по трём маршрутам: чужой тенант → 404, себя → 403 с **своим** текстом, нет прав → 403; порядок: несуществующий id
   отвечает 404 раньше «себя».
3. Тест на создание роли `admin`/`barber` через `POST /auth/admin/users` → 400 (держит `:988`; не должен измениться после замены множества).
4. Существующие тесты ролей/кредов/видимости/ветвей остаются зелёными без правки ассертов.

## Подводные камни

- `auth_routes:988` **не баг сегодня**: `assert_can_assign_role` отрабатывает раньше и отбивает неверные роли; проверка эквивалентна
  «роль в {admin, barber}». Это случайное переиспользование предиката «видит весь скоуп филиалов»; будущая роль вне `BRANCH_SCOPE_ROLES`
  молча перестанет создаваться. Замена — профилактика, не исправление.
- Статус 404 против 403 в `_load_credential` и 403 в `_credential_account_id` — разные по смыслу (не раскрывать существование); не сводить.
- Циклический импорт: `models` → `auth_hierarchy` нельзя.
- Зависит от 26: правки идут уже в `auth_admin_routes.py`.

## Готово, когда

- [ ] Тесты характеризации зелёные до и после; четыре непокрытых текста теперь покрыты.
- [ ] `grep -rn "'platform_admin'" *.py` — только определения и места, где литерал оправдан (модели, миграции).
- [ ] `.venv/bin/python -m pytest tests/ -q`, `.venv/bin/ruff check .` чисты.

## Не делать

- Не унифицировать status/detail между вариантами A–D.
- Не менять порядок проверок 404/403.
- Не включать `extra='forbid'` без решения владельца.
- Не добавлять импорт `auth_hierarchy` в `models`.
