# 03. Аудит заведения учёток и рассылки доступов

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P1 | S | низкий | — | AU-1 |

## Проблема

Журнал `portal_audit_events` — append-only след админских действий. В `auth_routes.py` `log_portal_audit` вызывается ровно
три раза (проверено grep): `admin_create_user` (`portal_user.created`, `:1049`), `admin_update_user` (`portal_user.updated`, `:1139`),
`admin_delete_user` (`portal_user.deleted`, `:1176`). Три других действия, меняющих состояние учёток или рассылающих
доступы, следа не оставляют:

1. `admin_create_staff_account` (`POST /auth/admin/staff/{id}/create-account`, `:1324`) — **заводит учётку** (пользователь + привязка
   филиалов + `staff.portal_user_id`), в журнале пусто. «Создать пользователя» (`admin_create_user`) ту же сущность журналирует.
2. `admin_provision_accounts` (`POST /auth/admin/provision-accounts`, `:1301`) — массово заводит учётки для всех
   непривязанных сотрудников; нет ни одной записи о том, кто и когда это сделал и сколько учёток появилось.
3. `admin_distribute_credentials` (`POST /auth/admin/distribute-credentials`, `:1410`) — рассылает письма-приглашения
   (выдаёт ссылку-токен, по которой задаётся пароль), следа нет. На расследовании «кому и кто выслал доступ» ответить нечем.

Для сравнения: привязка к YClients (`portal_user.staff_linked`, `portal_staff_link.py:188`), креды, ручные факты, план — все
пишут событие до `commit`.

## Где

- `admin_create_staff_account` (`auth_routes.py:1324`): после `provision_staff_account` — `await db.commit()`, ответ `_provisioned_payload(account)`.
- `admin_provision_accounts` (`auth_routes.py:1301`): `provision_all_unlinked_staff` → `await db.commit()`; результат — список
  `ProvisionedAccount(staff_id, user_id, email, full_name, company_id, role)` и `errors`.
- `admin_distribute_credentials` (`auth_routes.py:1410`): в цикле `send_account_invite_email(db, user)`. **Коммит живёт внутри
  отправителя**: `auth_service._send_token_email` (`:280`) создаёт токен (`commit=False`), шлёт письмо, затем `await db.commit()`; при
  любой ошибке — `rollback()` и повторный `raise`. Поэтому один получатель = одна транзакция.
- `log_portal_audit` (`portal_audit.py:13`) — именованные аргументы `actor_user_id`, `portal_account_id`, `action`, `target_type`,
  `target_id`, `metadata`; ничего не коммитит.
- Существующие имена действий: `portal_user.created|updated|deleted|staff_linked|staff_unlinked`, `yclients_credentials.*`,
  `plan_settings.updated`, `manual_fact.updated`, `kpi_group.*`, `sync.started`, `onboarding.completed` — формат `<сущность>.<глагол в прошедшем>`.
- Тенант и актор: `_active_admin_portal_account_id(db, actor, x_portal_account_id)` (`auth_routes.py:734`) — id тенанта (у
  `platform_admin` берётся из заголовка `X-Portal-Account-Id`, без него 400).
- AGENTS.md: абзац «`POST /auth/admin/distribute-credentials` читает нужное циклу … в локальные значения до отправки»
  (раздел «Architecture Patterns»), правило «аудит до `commit` в той же транзакции».

## Что сделать

Один PR, один коммит. Метаданные — только идентификаторы и числа, **никогда e-mail** (ПДн; в тексте журнала им не место).

1. **`create-account`.** Перед `await db.commit()` (`auth_routes.py` после блока `try/except`):
   ```python
   await log_portal_audit(
       db, actor_user_id=actor.id, portal_account_id=<тенант учётки>, action='portal_user.created',
       target_type='portal_user', target_id=account.user_id,
       metadata={'role': account.role, 'company_ids': company_ids, 'staff_id': account.staff_id},
   )
   ```
   Действие то же `portal_user.created`, что у «Создать пользователя»: это одно и то же событие «появилась учётка»; источник
   различает ключ `staff_id` в метаданных (у ручного заведения его нет). Тенант — вернуть из уже вызванной
   `_active_admin_portal_account_id(...)` (в коде она вызывается внутри `_validate_company_ids_in_tenant(...)` — вынести результат в
   локальную переменную, второй вызов не нужен).
2. **`provision-accounts`.** После `provision_all_unlinked_staff`, до `commit`: по одному событию `portal_user.created` на каждую
   созданную учётку (`created` — список `ProvisionedAccount`), метаданные — те же + `'bulk': True`. Решение «одно событие на
   учётку, а не одно сводное»: тогда `target_id` отвечает на «кто и когда завёл учётку X» одним запросом, как у остальных путей;
   объём ничтожен (разовое массовое действие, десятки строк). Тенант — `_active_admin_portal_account_id`. Отказы по строкам
   (`errors`) — не события: состояние не менялось. Ничего не писать, если `created` пуст.
3. **`distribute-credentials`: минимальная корректная расстановка.** Событие пишется на получателя, в **той же транзакции**, что
   и токен с `password_reset_sent_at`. Это достигается без правки `auth_service`: вызвать `log_portal_audit` **перед**
   `send_account_invite_email` (внутри `try`, после `db.refresh` при необходимости):
   ```python
   if sa_inspect(user).expired:
       await db.refresh(user)
   await log_portal_audit(db, actor_user_id=actor_id, portal_account_id=tenant_id, action='portal_user.invite_sent',
                          target_type='portal_user', target_id=user_id, metadata={'role': user_role})
   await send_account_invite_email(db, user)   # шлёт письмо, затем commit токена, sent_at и этого события
   ```
   Событие лежит в сессии как pending; коммит внутри `_send_token_email` вносит его вместе с токеном. Если письмо не ушло или
   коммит упал — отправитель делает `rollback()`, pending-событие откатывается вместе с токеном: следа об отправке нет, как
   и самой отправки (в ответе получатель попадёт в `errors`). Отдельного второго коммита и правки `_send_token_email` не нужно.
   Событие говорит «приглашение выдано и письмо принято SMTP-сервером»; о доставке в ящик оно не говорит.
   - `actor_id` и `tenant_id` (`active_portal_account_id`) — **в локальные значения до цикла**, рядом с `actor_role = actor.role`.
     Откат гасит атрибуты загруженных строк (`actor` тоже): `actor.id` в цикле после первого сбоя поднял бы `MissingGreenlet`
     (AGENTS.md: «читает нужное циклу … в локальные значения до отправки»).
   - Новый шаг в абзац AGENTS.md про `distribute-credentials`: «пишет `portal_user.invite_sent` на каждого получателя в той же
     транзакции, что токен; ошибка отправки откатывает и событие».
4. Общего перечня аудируемых действий в AGENTS.md нет (имена встречаются точечно, например `portal_user.staff_linked` в абзаце «Привязать к
   YClients»). Достаточно упоминания `portal_user.invite_sent` в абзаце про `distribute-credentials` (шаг 3) и фразы в абзаце про
   `create-account`/массовое заведение: «пишут `portal_user.created` с `staff_id`».

## Тесты (сначала)

Эндпоинт-тесты в `tests/test_auth.py` рядом с существующими (`create-account` — `:2634, 2839…`, `provision-accounts` — `:2756, 3084`,
`distribute-credentials` — `:3043, 3146, 3197`), на `auth_db`/`_Api`. Выбирать события `select(PortalAuditEvent).where(action == …)`,
как в `:616, 783, 2347`. Все новые тесты падают на текущем коде.

1. `test_create_staff_account_writes_an_audit_event`: успешный `create-account` → ровно одна запись `portal_user.created`,
   `actor_user_id` = актор, `target_id` = id новой учётки, `portal_account_id` = тенант, в метаданных `role`, `company_ids`,
   `staff_id`. Утверждать структурные поля, не текст.
2. `test_create_staff_account_audit_has_no_email`: тот же сценарий; в `metadata_json` (как JSON-строка) нет адреса, заведённого в
   запросе и нет `email` среди ключей. Ловит: утечку ПДн в журнал.
3. `test_refused_create_account_writes_no_audit_event`: 400/403/409-отказ (например, роль `manager`, как в `:2895`, или занятый
   e-mail) → в `portal_audit_events` ни одной строки.
4. `test_bulk_provision_writes_one_event_per_created_account`: `provision-accounts` с N непривязанными сотрудниками →
   N событий, `target_id` множества = `user_id` из ответа; сотрудник, получивший ошибку (`errors`), события не имеет; пустое
   множество — нет событий.
5. `test_distribute_credentials_audits_each_sent_invite`: два получателя, отправитель пропущен как успешный (как в `:3043`) →
   два события `portal_user.invite_sent`, `target_id` = id получателей, в метаданных нет e-mail.
6. `test_distribute_credentials_failed_send_leaves_no_audit_event`: отправитель падает у первого получателя (`:3146`-подобный
   сценарий) → у него события нет, у второго (успех) — есть; сессия после отката живая. Ловит: событие, записанное до
   падения, и `MissingGreenlet` при чтении `actor.id` после rollback.
7. Отказные ветки (`email_is_deliverable() == False` → 400; пользователь чужого тенанта/без прав → в `errors`) — событий нет.
8. Остаются зелёными: тесты `:2634-3260` без правок, `test_api_input_bounds.py`.

## Подводные камни

- **Порядок внутри цикла рассылки.** Pending-событие обязано быть добавлено до `send_account_invite_email`, но не раньше проверок
  `can_manage_user`/`is_deliverable_portal_email` — иначе событие появится для пропущенных. Расстановка: после `continue`-проверок,
  в `try` вместе с `refresh`.
- Откат одного получателя откатывает **всю** pending-работу сессии на этот момент; к началу итерации сессия чистая (предыдущий
  получатель закоммичен), поэтому события предыдущих не теряются.
- `log_portal_audit` не коммитит и не делает `flush`; id события в тестах читать после коммита ответа.
- `portal_account_id` для `create-account` — тенант учётки (у `platform_admin` берётся из заголовка); не `actor.portal_account_id` (у
  `platform_admin` он `NULL`, `ck_portal_users_platform_admin_no_tenant`).
- Журнал в продакшене может иметь хранение/чистку — новая строка того же вида, что остальные; отдельных миграций не нужно
  (таблица, `metadata_json` JSON уже есть).
- В bulk нельзя писать audit внутри `begin_nested()`-блока `provision_all_unlinked_staff`: достаточно после возврата, ему
  нужны только итоговые `created`.
- Демо: все три маршрута под `forbid_demo`, события для демо не пишутся.
- В метаданных `company_ids` — список ints, не названий филиалов.

## Готово, когда

- [ ] `grep -n "log_portal_audit(" auth_routes.py` показывает вызовы в `admin_create_staff_account`, `admin_provision_accounts`,
  `admin_distribute_credentials`.
- [ ] Тесты 1–7 зелёные (падали до правки): `.venv/bin/python -m pytest tests/test_auth.py -q -k "audit or distribute or provision or create_staff"`.
- [ ] Полный `tests/test_auth.py`, `tests/test_portal_admin.py` зелёные; `.venv/bin/ruff check .` чист.
- [ ] AGENTS.md: абзацы про `distribute-credentials` и заведение учёток из CRM обновлены.

## Не делать

- Не писать в журнал e-mail, имена, пароли, тела писем и токены — только id, роль, числа.
- Не менять `_send_token_email` и не добавлять ему параметр «audit callback»: события пишутся вызывающим до отправки.
- Не заводить второй коммит после отправки ради события: он бы оставил окно «письмо ушло, события нет» и лишнюю транзакцию.
- Не выносить отправку писем из запроса в фон (AGENTS.md: «Письма уходят в запросе»).
- Не аудировать смену пароля/выход всех сессий в этой задаче (опционально, отдельным решением): это расширение скоупа.
- Не добавлять сводные события «bulk_provisioned», новые таблицы и новые типы целей.
