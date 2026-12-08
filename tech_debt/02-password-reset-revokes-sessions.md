# 02. Сброс пароля гасит сессии, лимит на смену пароля

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P1 | S | низкий | — | AU-6 |

## Проблема

Правило «новый пароль ⇒ старые сессии умирают» записано руками в каждом месте, где ставится пароль, и в одном месте
забыто. Копий — четыре:

| # | Место | Хэш | `password_changed_at` | `bump_user_token_version` | Удаление refresh-токенов | Сброс reset-токенов |
|---|---|---|---|---|---|---|
| 1 | `reset_password` (`auth_routes.py:705-710`) | да | да | да | `revoke_user_sessions` | да |
| 2 | `change_password` (`auth_routes.py:725-730`) | да | да | да | `revoke_user_sessions` | да |
| 3 | `set_portal_password.py:52-56` (CLI) | да | да | да | `delete(PortalRefreshToken)` | — |
| 4 | `create_portal_admin.py:74-80` (`--reset-password`) | да | **нет** | **нет** | **нет** | — |

Копия 4 — дыра: `--reset-password` — это ровно тот инструмент, которым платформенного админа восстанавливают после
подозрения на компрометацию. Он меняет хэш, но не трогает `token_version` и `portal_refresh_tokens`: у злоумышленника остаются
живыми и access-токен (до 90 минут), и refresh-токен (до `AUTH_SESSION_MAX_AGE_DAYS`, 90 дней, с ротацией — то есть
фактически бессрочно, пока он заходит). Админ видит «Reset platform_admin user», а доступ у чужого сохраняется. Также не
ставится `password_changed_at`, поэтому `/auth/me` отдаёт `password_changed: false` (флаг «постоянный пароль»; `set_portal_password`
ставит его намеренно, см. его докстринг).

Порядок: задача 26 переносит лимитер (`AUTH_RATE_LIMIT_ROUTES`, `enforce_auth_rate_limit`) в `auth_rate_limit.py` и идёт **после** этой задачи; новый ключ здесь добавляется в старом месте (`auth_routes.py`).

Вторая дыра: `change_password` (`auth_routes.py:714`) не вызывает `enforce_auth_rate_limit`. Лимитер стоит только на
`register` (`:297`), `login` (`:364`), `forgot_password` (`:685`), `reset_password` (`:701`) — проверено grep по файлу. Угнанная
сессия (access-токен) позволяет перебирать `current_password` без ограничений: каждая попытка стоит один bcrypt-раунд, но
никакого 429 нет.

Смежное, не входит в задачу: `admin_update_user` (`auth_routes.py:1125-1128`) при отключении учётки или смене email делает
`bump_user_token_version` + `revoke_user_sessions` — тоже две строки руками, но там пароль не ставится; их можно свернуть в
тот же хелпер (шаг 2), но это не обязательно.

## Где

- `reset_password`, `change_password` (`auth_routes.py:700-730`) — копии 1 и 2.
- `set_portal_password.main` (`set_portal_password.py`) — копия 3.
- `create_portal_admin.main` (`create_portal_admin.py`, ветка `--reset-password`) — копия 4 (дефектная).
- `bump_user_token_version` (`auth_sessions.py:336`), `revoke_user_sessions` (`auth_sessions.py:223`),
  `invalidate_email_tokens` (`auth_service.py:114`) — готовые кирпичи.
- `AUTH_RATE_LIMIT_ROUTES` (`auth_routes.py:118`), `enforce_auth_rate_limit` (`auth_routes.py:432`) — лимитер; настройки
  `AUTH_RATE_LIMIT_MAX_REQUESTS` (на пару email+IP), `AUTH_RATE_LIMIT_IP_MAX_REQUESTS`, `AUTH_RATE_LIMIT_WINDOW_SECONDS` (`config.py:231-236`).
- Тесты: `test_set_portal_password_script_revokes_sessions` (`tests/test_auth.py:4515`), тесты `--reset-password`
  (`tests/test_ops_security.py:~165`, фикстура `admin_db` и `run_bootstrap` — готовый каркас), тесты лимитера входа
  (`tests/test_auth.py:1562-1700`, `monkeypatch.setattr('auth_routes.AUTH_RATE_LIMIT_MAX_REQUESTS', …)`).
- Создание пароля при заведении пользователя (`auth_routes.py:306, 1035`, `portal_account_provision.py:120`) — **не** копии: там
  сессий нет, `password_changed_at` намеренно пуст (учётка с временным паролем).

## Что сделать

Один PR, два коммита.

**Коммит 1 — один хелпер и его применение.**
1. В `auth_sessions.py` (рядом с `bump_user_token_version`; модуль уже импортирует `auth_service`, цикла не будет) добавить
   синхронную функцию без БД, она — единственное место, знающее, что значит «пароль сменён»:
   ```python
   def apply_new_password(user: PortalUser, password_hash: str) -> None:
       """Set the hash and end every access token; callers must also drop the refresh tokens."""
       user.password_hash = password_hash
       user.password_changed_at = utcnow()
       bump_user_token_version(user)
   ```
   И асинхронную обёртку для роутов, чтобы две ветки (`reset_password`, `change_password`) не повторяли ещё три строки:
   ```python
   async def replace_password(db: AsyncSession, user: PortalUser, password_hash: str) -> None:
       apply_new_password(user, password_hash)
       await revoke_user_sessions(db, user.id)
       await invalidate_email_tokens(db, user.id, TOKEN_PURPOSE_RESET)
   ```
   Хэширование (`await asyncio.to_thread(hash_password, …)`) остаётся в роуте: оно блокирующее и это решение вызывающего.
2. `reset_password` и `change_password` заменить вызовом `replace_password`; `set_portal_password.py` и `create_portal_admin.py` —
   вызовом `apply_new_password` плюс своим синхронным `db.execute(delete(PortalRefreshToken).where(user_id == user.id))`
   (скрипты на sync-`Session`, async-обёртка им не подходит; это одна строка, дублирования хелпера в ней нет).
   В `create_portal_admin` вызвать перед остальными присваиваниями ветки `--reset-password` (роль, тенант, активность и т. д.
   остаются как есть, это явный перезапис).
3. По желанию (дёшево): `admin_update_user` (`auth_routes.py:1125-1128`) — не менять; оставить как есть, там нет пароля.

**Коммит 2 — лимит на смену пароля.**
4. В `AUTH_RATE_LIMIT_ROUTES` добавить `'change_password': '/auth/change-password'` (ключ корзины — фиксированная строка, как у
   остальных; пути `/auth/…` и `/dashboard/auth/…` делят корзину — это поведение логина, оставить).
5. В `change_password` добавить параметр `request: Request` и первой строкой
   `enforce_auth_rate_limit(request, AUTH_RATE_LIMIT_ROUTES['change_password'], user.email)`. Лимит считает все попытки (как у
   входа), 429 с `Retry-After` приходит из существующего `_check_rate_limit_bucket`. Новые настройки не заводить.
6. В AGENTS.md («Architecture Patterns», абзац про бутстрап платформенного админа) дописать: `--reset-password` теперь, как
   `set_portal_password.py`, завершает все сессии (повышает `token_version`, удаляет refresh-токены, ставит `password_changed_at`);
   в абзаце про сессии (раздел «Security → Сессии») — что смена пароля в приложении ограничена лимитером. Правило «пароль не
   длиннее 72 байт» и «create-only без флага» не менять.

## Тесты (сначала)

Писать до правки: тесты 1–2 должны упасть на текущем коде.

1. `test_reset_password_flag_ends_the_users_sessions` (`tests/test_ops_security.py`, на `admin_db`): создать админа через
   `run_bootstrap`, вручную добавить `PortalRefreshToken` и записать `token_version`, затем `run_bootstrap(..., '--reset-password')` →
   `token_version` вырос, `password_changed_at` не пуст, строк `PortalRefreshToken` у пользователя ноль. (Таблицу
   `PortalRefreshToken` добавить в `create_all(tables=[…])` фикстуры.) Ловит: исходный дефект.
2. Эндпоинт-вариант того же (в `tests/test_auth.py`, на `auth_db` + `_Api`): войти (`/auth/login` → refresh-cookie), сделать
   сброс паролем через вызов `create_portal_admin.main()` нельзя (другая БД) — поэтому проверять на уровне хелпера:
   `test_replace_password_makes_old_refresh_token_unusable`: после `replace_password` запрос `/auth/refresh` со старой cookie → 401.
   Покрывает контракт «хелпер ⇒ refresh мёртв» и для `reset_password`/`change_password`.
3. `test_change_password_is_rate_limited` (`tests/test_auth.py`, по образцу `test_login_rate_limit_is_scoped_by_email_and_ip`):
   в тесте `monkeypatch.setattr('auth_routes.AUTH_RATE_LIMIT_MAX_REQUESTS', n)` с малым `n` (значение задаёт сам тест, а не
   «магическое число боя»), столько же запросов с неверным `current_password` → 400, следующий → 429 с `Retry-After`; другой
   пользователь/IP — не ограничен. Ловит: снятие вызова `enforce_auth_rate_limit`.
4. Контракт «все копии идут через хелпер»: тест не по тексту кода, а по поведению — параметризованный по четырём путям
   (`reset_password`, `change_password`, `set_portal_password`, `--reset-password`): после действия `token_version` вырос и
   `password_changed_at` стоит. Для двух скриптов — через их `main()` на SQLite-фикстурах, для двух роутов — через эндпоинты.
   (Если параметризация громоздка — достаточно 1–3 плюс существующий `test_set_portal_password_script_revokes_sessions`.)
5. Должны остаться зелёными: `test_set_portal_password_script_revokes_sessions`, `test_reset_password_flag_restores_the_old_overwrite`,
   `test_bootstrap_leaves_an_existing_user_alone`, `test_bootstrap_creates_a_missing_admin_…`, `test_change_password_invalidates_outstanding_reset_tokens`,
   все `change-password`-тесты (`test_auth.py:420-446, 2687, 4150`, `test_portal_admin.py:793`).

## Подводные камни

- **Лимитер глобальный на процесс** (`_auth_rate_limit_hits`, очищается только в отдельных тестах — `tests/test_auth.py:3276, 4183`).
  Новый лимит на `change-password` по умолчанию 10 запросов за 60 с на пару (IP, email) и 50 на IP: если несколько
  существующих тестов бьют `change-password` одним `testclient`-IP за минуту, возможен случайный 429. Проверить прогоном
  всего `test_auth.py` + `test_portal_admin.py`; при необходимости добавить в `tests/conftest.py` autouse-фикстуру,
  очищающую `auth_routes._auth_rate_limit_hits`, а не менять пороги.
- Не считать лимитом только неудачи: тогда злоумышленник с угнанной сессией не ограничен на верных попытках — но и не
  нужно: ему важны неверные. Принято то же, что у входа — счёт всех обращений.
- `create_portal_admin` на деплое запускается на каждый пуш; изменения затрагивают **только** ветку `--reset-password`. Ветка
  «пользователь уже есть, skipped» и «создан новый» не меняются (AGENTS.md: create-only, e-mail не печатается, пароль из
  `PORTAL_ADMIN_PASSWORD`). Тест `test_bootstrap_leaves_an_existing_user_alone` обязан остаться зелёным.
- 72-байтовое правило (`PASSWORD_MAX_BYTES`): проверка остаётся в скриптах и в Pydantic-типе `NewPassword`; хелпер хэш не
  считает и длину не проверяет.
- `apply_new_password` не коммитит — вызывающий коммитит сам (в `reset_password` транзакция одна с `consume_email_token`,
  см. AGENTS.md «Жизненный цикл учёток»).
- `revoke_user_sessions` async, у скриптов sync-`Session` — поэтому хелпер разделён; не пытаться сделать «универсальный»
  через `run_sync` или второй движок.
- Импорт `utcnow` в `auth_sessions.py` — из `clock` (голый `datetime.now()` запрещён ruff `DTZ005`).
- Старый сеанс владельца пароля (тот, кто нажал «сменить») тоже умирает — это уже текущее поведение (`Войдите снова`), не менять.

## Готово, когда

- [ ] `grep -n "bump_user_token_version\|password_changed_at = " *.py` — присваивание `password_changed_at` и вызов bump для
  смены пароля остались только внутри `apply_new_password` (плюс осознанные `logout_all`/`admin_update_user`).
- [ ] `.venv/bin/python -m pytest tests/test_auth.py tests/test_ops_security.py tests/test_portal_admin.py -q` зелёный; тесты 1–3 падали до правки.
- [ ] `--reset-password` на SQLite-фикстуре убивает refresh-токен (тест 1), `change-password` после лимита отвечает 429 (тест 3).
- [ ] `.venv/bin/ruff check .` чист; строки AGENTS.md обновлены.

## Не делать

- Не делать общий «PasswordService», класс, DI или базовый класс для скриптов и роутов — две маленькие функции в
  `auth_sessions.py` достаточно.
- Не менять `--reset-password` на «по умолчанию»: AGENTS.md требует create-only, перезапись только явным флагом.
- Не добавлять новые настройки лимитера, Redis/внешний лимитер, блокировку учётки после N неудач.
- Не добавлять логирование паролей/хэшей/адресов; в выводе скрипта e-mail по-прежнему не печатать (в `set_portal_password`
  он печатается сегодня — не копировать это в `create_portal_admin`).
- Не трогать `admin_update_user` и пути создания учёток сверх сказанного в шаге 3.
