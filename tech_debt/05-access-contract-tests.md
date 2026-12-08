# 05. Контрактные тесты доступа

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P1 | S–M | низкий | — | TS-3, TS-5, RP-3 |

Три независимых части; каждая — отдельный коммит, мерджить можно по одной. Порядок: (a) → (b) → (c).

## Проблема

1. **Демо read-only держится на дисциплине.** Правило «каждый мутирующий маршрут вешает `forbid_demo`» (`auth_deps.forbid_demo`,
   `auth_deps.py:200`; AGENTS.md: «на мутации навешивать `forbid_demo`») соблюдается вручную. `forbid_demo` нельзя вешать на
   роутер целиком (роутеры отдают и чтения демо), поэтому забытая зависимость на новом POST — молчаливая дыра: демо-учётка
   (публичная, читает любой желающий) сможет писать в боевые данные демо-тенанта. Сегодня дыры нет — это и есть момент
   зафиксировать инвариант тестом.
2. **Денежный гейт отчётов проверен на пустой базе.** `test_a_report_declared_money_free_carries_no_money_anywhere`
   (`tests/test_dashboard_api.py:~259`) обещает «`requires_financials=False` — обещание про весь payload», но гоняет `fetch_report_data` на
   пустой БД. На пустой базе ловится только **форма** (`format == 'money'`, имена полей `revenue/amount/price`, символ `₽` в строке);
   утечка **значения** — заметка вида «выручка N», число в карточке без `format`, колонка со смешанным именем — при отсутствии
   данных не возникает вообще, тест зелёный при настоящей дыре. Второй слабый вход: тест вызывает билдер напрямую, а не маршрут
   роли, поэтому вычищение денег роутером (`_hide_staff_leaderboard_financials`) не проверяется данными.
3. **Гейт доступа к отчёту написан дважды.** Каталог (`fetch_report_registry`, `dashboard_reports.py:413`) принимает четыре флага
   `hide_*` и условия «демо / деньги / платежи филиала / Яндекс Пэй / использование отчётов»; маршрут данных
   (`dashboard_report_data`, `dashboard_routes.py:881`, проверки на `:912-925`) повторяет те же условия другим кодом. Контракта «если
   отчёт в каталоге роли — данные не 403» нет ни в одном тесте. Добавление нового гейта (а они уже добавлялись: Яндекс Пэй,
   `report_usage`) требует правки в двух местах; забытое второе место даёт либо карточку, ведущую на 403, либо данные в обход каталога.

## Где

- `forbid_demo` (`auth_deps.py:200`) — зависимость; `OPEN_PATHS` (`open_paths.py`) — публичные маршруты (16 мутирующих: 8 действий × 2 префикса
  `/auth` и `/dashboard/auth`: `register, login, demo-login, refresh, logout, verify-email, forgot-password, reset-password`).
- `api.app.routes` — все `APIRoute`; зависимости маршрута — `route.dependant.dependencies` (рекурсивно, у каждой `.call`).
- `fetch_report_registry` (`dashboard_reports.py:413`): единственный вызов — `dashboard_reports` route (`dashboard_routes.py:864-877`);
  в тестах напрямую не используется (grep).
- Гейты по каноническому id: `DEMO_UNAVAILABLE_REPORTS`, `BRANCH_PAYMENT_REPORTS`, `YANDEX_PAY_REPORTS`, `REPORT_USAGE_ID`,
  `report_requires_financials` (`dashboard_reports.py:392-410`); предикаты — `auth_scope.can_view_financials`, `can_view_branch_payments`
  (`:222`), `can_view_yandex_pay` (`:234`), `can_view_report_usage` (`:245`), `require_financial_access` (`:254`);
  `_require_branch_payments_access` (`dashboard_routes.py:369`).
- Тексты `detail` (их печатает SPA дословно): `'Financial metrics are not allowed for this role'`,
  `'Payment totals are not allowed for this role'`, `'Yandex Pay is not allowed for this role'`,
  `'Report usage is not available for this role'` (403); `'Report is not available in the demo tenant'` (404 для демо).
- Фикстура-образец: `seeded` в `tests/test_payment_methods.py:94` — тенант, пользователи всех ролей (`owner`, `branch_admin`,
  `manager`, `admin`, `barber`, демо), сессии и выручка; `_money_leaks` — `tests/test_dashboard_api.py:~245`.
- AGENTS.md: «Каталог отчётов: реестр, алиасы, гейты» («Гейты стоят на каноническом id … Новый гейт обязан смотреть на канонический id»),
  «Недоступный блок убирается, а не показывается с ошибкой» (каталог сужается по роли, 403 не должен быть единственным ответом).

## Что сделать

### (a) Структурный тест `forbid_demo` (S)
Тест `tests/test_demo_write_contract.py` (без БД, обычный набор). Обойти `api.app.routes`, для каждого `APIRoute` с методом из
`{POST, PUT, PATCH, DELETE}` и путём **не** из `OPEN_PATHS` требовать, что `forbid_demo` есть среди `.call` в дереве
`route.dependant` (рекурсивно: `forbid_demo` может стоять и в `dependencies=[…]` декоратора, и внутри другой зависимости). Явный список
исключений `DEMO_WRITE_EXCEPTIONS: dict[tuple[str, str], str]` (метод, путь → причина), сегодня **пустой**: замер на `44b924a` дал
63 мутирующих маршрута = 47 с `forbid_demo` + 16 открытых (`OPEN_PATHS`); ни одного защищённого без `forbid_demo`. Если в будущем
маршрут должен остаться доступным демо (например, `logout` — но он и так в `OPEN_PATHS`), он вносится в словарь с причиной.
Дополнительный ассерт, что исключения не устарели (каждый ключ — реальный маршрут). Сообщение об ошибке перечисляет «метод путь».

### (b) Деньги в отчётах — на данных (S–M)
В `tests/test_dashboard_api.py` (или новом `tests/test_report_money_guard.py`) переписать охранный тест так, чтобы он мог упасть:
1. Засеять филиал **с выручкой**: визиты и платежи (по образцу `seeded` в `tests/test_payment_methods.py` и `_paid_service_revenue_filter_rows()`
   в начале `tests/test_dashboard_api.py`), в том числе товарные платежи и безнал; суммы — различимые константы тестового набора
   (`REVENUE_AMOUNTS = (1234.5, 678.25, …)`), чтобы искать **значения**, а не имена полей.
2. Для каждого отчёта с `requires_financials=False` (кроме `staff_leaderboard`, `report_usage` — у них отдельные проверки) получить
   payload **через маршрут** `GET /dashboard/reports/data` с контекстом роли, у которой деньги закрыты (`AccessContext.from_user(role='manager',
   money_metrics=frozenset())`, как в `test_dashboard_reports_catalog_hides_money_reports…`), и запустить усиленный детектор:
   `_money_leaks` + рекурсивный обход всех **числовых и строковых листьев** с поиском засеянных сумм (с учётом форматирования: число и
   строка с пробелами-разделителями). Падает на любом совпадении.
3. Отдельным тестом то же для `staff_leaderboard` под ролью без `revenue`: роутер обязан вырезать денежные таблицы/колонки
   (`_hide_staff_leaderboard_financials`), засеянные суммы в ответе отсутствуют (по значению, не по ключу).
4. Сохранить существующую проверку формы на пустой БД (она быстрая и ловит новые колонки) — не удалять, а дополнить.

### (c) Один гейт отчёта (S–M) — сначала контрактный тест, затем извлечение
1. **Тест сначала** (`tests/test_report_access_contract.py`, на фикстуре с ролями по образцу `seeded`): для набора контекстов
   `R` = {владелец, `branch_admin`, `manager` с деньгами по умолчанию, `manager` с закрытой выручкой, `admin`, `barber`, платформенный
   админ с тенантом, демо, API-ключ} и **каждого** канонического id из `REPORT_REGISTRY` проверить эквивалентность:
   «id есть в `GET /dashboard/reports` для `R`» ⇔ «`GET /dashboard/reports/data?report_id=<id>` не отвечает 403/404 из-за доступа».
   Статус 400 (нужен тенант/параметр) и 200 считаются «доступ есть», 403 и 404-для-демо — «доступа нет». Ловит расхождение любой
   из двух копий условий. Ожидаемые множества в тесте **не** зашиваются списком — только эквивалентность двух путей (плюс два-три
   смысловых якоря: демо не видит `yandex_pay_shifts`, `manager` без выручки не видит `financial_overview`).
2. **Затем извлечь** `report_access_denied(ctx, canonical_id) -> tuple[int, str] | None` в `dashboard_reports.py` (импорт предикатов из
   `auth_scope` — `dashboard_reports` не импортируется `auth_scope`, цикла нет; проверить `python -c "import dashboard_routes"`).
   Функция возвращает `(status_code, detail)` первого сработавшего условия **в том же порядке**, что сейчас в маршруте:
   демо → 404; `requires_financials` → 403; `BRANCH_PAYMENT_REPORTS` → 403; `YANDEX_PAY_REPORTS` → 403; `report_usage` → 403.
   - `fetch_report_registry(ctx)` фильтрует `report_access_denied(ctx, id) is None` (четыре флага `hide_*` и `is_demo` уходят из сигнатуры; единственный
     вызов — `dashboard_routes.py:870`).
   - Маршрут данных: `denied = report_access_denied(ctx, canonical_id); if denied: raise HTTPException(*denied)`; строки `detail` не меняются.
   - `_require_branch_payments_access` остаётся (его зовут редакторы Яндекс Пэй); использовать в нём тот же предикат — не трогать.
3. `report_usage`: проверка `can_view_report_usage` в маршруте стоит **после** валидации `granularity` и до сборки отчёта. Вынос в
   `report_access_denied` сдвигает её раньше (запрос с плохой `granularity` от роли без права получит 403, а не 400). Это допустимое
   изменение порядка (оба ответа — отказ), но его нужно сделать осознанно и зафиксировать тестом.

## Тесты (сначала)

- (a): сам по себе тест; написать до чего-либо и убедиться, что он зелёный (инвариант уже выполнен). Контроль: временно убрать
  `forbid_demo` с одного маршрута — тест падает (проверить руками, не коммитить).
- (b): засеянный тест обязан падать, если искусственно вернуть сумму в одну карточку «безденежного» отчёта (проверить руками).
- (c): контрактный тест эквивалентности пишется до извлечения и проходит на старом коде; после извлечения проходит без правок.
- Остаются зелёными: `test_dashboard_reports_registry_contract`, `test_dashboard_reports_catalog_hides_money_reports_but_keeps_overview_link_target`,
  `test_report_requires_financials_reads_the_resolved_definition`, `test_report_data_alias_resolves_to_canonical_id`, тесты
  `payment_methods`/`yandex_pay_shifts`/`report_usage`, `tests/test_demo_*`.

## Подводные камни

- `forbid_demo` — **мягкая** зависимость: ключ API, sync-токен и анонимные не затрагиваются (AGENTS.md); тест проверяет наличие зависимости,
  а не её срабатывание. Сам эффект уже тестируют `test_forbid_demo_blocks_writes_but_allows_reads` и родственные.
- `route.dependant.dependencies` вложены: зависимость может быть не на маршруте, а внутри `Depends(require_roles(...))` (`require_roles`
  возвращает замыкание, не `forbid_demo`); искать равенство `.call is forbid_demo`, а не по имени функции.
- Маршруты `/auth/*` монтируются дважды (`/auth` и `/dashboard/auth`) и вложенный `credential_router` — обход `app.routes` увидит все копии; у
  открытых путей проверка «не в `OPEN_PATHS`» работает по точным путям.
- `OPEN_PATHS` в непродакшен-режиме включает `/openapi.json`, `/docs`, `/redoc` (GET) — мутаций у них нет, на тест не влияют.
- `fetch_report_registry` меняет сигнатуру — убедиться grep, что других вызывающих нет (на `44b924a` нет).
- **Тексты `detail` и статусы не менять** (SPA печатает их дословно); демо получает 404, не 403 — сохранить.
- Порядок проверок в маршруте: сначала 404 демо, затем деньги, платежи, Яндекс Пэй, потом `granularity` (400), потом `report_usage`.
  Любая перестановка меняет, какой код увидит неправомочный клиент — это допустимо только как осознанное решение (п. c.3).
- Алиасы: гейт обязан смотреть на канонический id (AGENTS.md); `report_access_denied` принимает уже канонический id, резолв остаётся в маршруте.
- Новые фикстуры не должны ходить в реальную сеть/SMTP; данные — SQLite in-memory через `async_session`.
- Для платформенного админа отчёт `report_usage` требует тенанта (`X-Portal-Account-Id`): без него ответ 400 — в контракте это «доступ есть».
- Тест (b) на засеянных данных медленнее пустого; не гонять по всем отчётам с `compare_previous=True` дважды без нужды.

## Готово, когда

- [ ] `.venv/bin/python -m pytest tests/test_demo_write_contract.py tests/test_report_access_contract.py -q` зелёный.
- [ ] Ручная проверка: убрать `forbid_demo` с любого POST → (a) красный; вернуть в карточку денежного отчёта сумму → (b) красный.
- [ ] `grep -rn "hide_financials\|hide_branch_payments\|hide_yandex_pay\|hide_report_usage" --include=*.py .` пусто (после (c)).
- [ ] `.venv/bin/python -m pytest tests/test_dashboard_api.py tests/test_payment_methods.py -q` и `.venv/bin/ruff check .` зелёные.
- [ ] Золотой diff не нужен (payload отчётов не меняется); при сомнении — `scripts/report_payload_snapshot.py` для финансовых отчётов (слепа к ролям).

## Смежное

Структурный тест «каждый вызов с `force_allowed`» из `stage2/S2-12` (вариант 1) — того же рода (обход AST/маршрутов, без БД, полдня). Если владелец согласует S2-12, делать его в этом же PR третьей частью; без согласия — не включать.

## Не делать

- Не вводить систему политик/декораторов доступа и «реестр правил»: одна функция `report_access_denied` достаточно.
- Не менять набор ролей, которые видят отчёты, и тексты `detail`; не добавлять новый гейт «заодно».
- Не навешивать `forbid_demo` на роутеры целиком.
- Не заменять существующий пустой-БД тест (b) — только дополнить; не делать тест по строковым фразам интерфейса.
- Не переносить гейты в `auth_scope` или базовый класс определения отчёта.
