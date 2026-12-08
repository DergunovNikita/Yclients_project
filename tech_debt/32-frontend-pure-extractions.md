# 32. Чистые функции из `main.js`, `admin.js`, отчётов — под тесты

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | M | низкий | 30 | FE-2 (a, b, c), FE-7, FE-8, WB-5, TS-12 |

## Проблема

`web/src/main.js` (4262 строки, ~150 `getElementById` и два `ResizeObserver` на верхнем уровне, финальный `init()`) в Node не
загружается, поэтому ни одно правило внутри него не покрыто тестами. Часть правил при этом чистые и вынимаются без переписывания: кто
какой вид видит (реальное правило маршрутизации доступа), как строится окно пресета Обзора, когда глобальная клавиша ←/→ не должна
сработать. То же в `reports/index.js` (каталог отчётов, LRU-кэш), `admin.js` (предикаты ролей, два фильтра), `login.js`
(`loginWithRetry`). Плюс `dashboardRequestState.js` (439 строк) — свалка из четырёх несвязанных областей.

Нельзя: «безопасный импорт» `main.js` обёрткой `start()` — это переписывание ~700 ссылок (FE-1 / S2-04). Действуем по прецеденту
`planBoard.js`, `planStaffTable.js`, `overviewCards.js`: переносим **чистую часть** в модуль, DOM-обвязка остаётся.

Политика владельца: HTML-строители (2c) тестами **не** покрываются (это были бы тесты разметки); их проверяет снимок до/после
в браузерной панели. Тесты — только на решения.

## Где

Номера строк — на `44b924a`.
- (a) `main.js`: `SETTINGS_ADMIN_ROLES`/`SETTINGS_VIEWS`/`MANUAL_FACT_VIEWS`/`BRANCH_PAYMENT_VIEWS`/`YANDEX_PAY_VIEWS`/`YANDEX_PAY_TAB`/
  `YANDEX_PAY_MODE_VIEWS`/`HIDDEN_VIEWS` (:658-673), `hasSettingsAdminAccess` (:675), `canAccessView` (:696), `defaultYandexPayView` (:705),
  `isYandexPayView` (:715), `accessibleView` (:720), `viewFromLocation` (:3438). Готовые чистые части: `manualFactAccess.js`,
  `yandexPayAccess.js` (в т. ч. `defaultYandexPayMode`), `branchPaymentsAccess.js` — все с тестами.
- (b) `main.js`: `overviewPresetRange` (:923), `previousMonthValue` (:992), `currentMonthValue` (:988), `defaultDates` (:883),
  `filterPeriod` (:3226), ←/→ обработчик `keydown` (:3941-3962). `period.js` — `defaultReportDates` (:40), `insideHorizontalScroller` (:275),
  `stepUnit`, `shiftPeriod`; тесты `tests/period-step.test.mjs`, `period-branch-day.test.mjs`.
- (c) `main.js`: `renderPlanGroupRows` (:1487), `recordsMarkHtml` (:1520), `renderPlanTableShell` (:1524), `renderPlanTable` (:1541), `jumpAttrs`
  (:1545), `planScopeHintHtml` (:1549), `renderPlanSection` (:1554), `planScopeLabel` (:1573), `STAFF_BLOCK_*` (:1581-1593),
  `renderMergedStaffSection` (:1595), `renderSelectedStaffPlanTable` (:1630), `renderPlanDiagnostics` (:1863), `renderPlanBoardSection` (:2051),
  `renderStaffWithoutRowsNote` (:2195). Разметочный контракт для `planSnapshot.js` (`keepFactRows`): `data-plan-row` (:1491),
  `data-plan-col` (:1655-1666), `data-fact-title` (:1646).
- FE-7: `src/dashboardRequestState.js` — экспорты и потребители (проверено grep):
  - **запрос и область** (остаётся): `responseError`, `createLatestRequestScope`, `createTimedAbortContext`, `staffRefreshAllowsDataLoad`, `scopeParams`
    — потребители `dashboardApi.js`, `main.js`, `reports/index.js`, `tests/loader.test.mjs`;
  - **URL и фильтры отчётов** (≈150 строк): `DEFAULT_GRANULARITY`, `REPORT_FILTER_KEYS`, `LEGACY_SCALAR_KEYS` (внутр.), `reportFiltersFromParams`,
    `reportCompareParams`, `reportComparisonRequest`, `reportDataParams`, `reportSearchParams`, `reportHistoryAction`, `reportRequestFilters`,
    `reportPeriodIsValid`, `reportLinkSearch`, `reportStaffApplies`, `reportFilterVisibility`, `reportRefreshPresentation`,
    `reportScopedFilterAllowsLoad`, `reportDataCacheKey` — потребители `reports/index.js`, `reports/format.js` (`reportFilterVisibility`),
    `main.js` (`reportSearchParams`), `tests/report-comparison.test.mjs`;
  - **«Услуги»** (≈90 строк): `serviceManagementChanges`, `serviceManagementControls`, `serviceManagementLoadAllowed`,
    `latestServiceManagementTimestamp`, `filterServiceManagementResult`, `settleServiceManagementLoad`, `runServiceManagementMutation`,
    `mergeServiceManagementResult` — только `main.js`;
  - **графики**: `shouldRenderReportDataLabel`, `chartTooltipValue` — `reports/charts.js`, `reports/chartSpec.js`.
  - Тест `tests/dashboard-request-state.test.mjs` — 704 строки, смешан так же.
- FE-8: `src/reports/index.js:62-150` — `rememberReportData` + `REPORT_DATA_CACHE_LIMIT` (20), `getFavorites`/`saveFavorites`/`FAVORITES_KEY`,
  `uniqueSorted`, `optionHtml`, `reportMatches`, `reportPath`, `reportIdFromLocation`. `migrateStoredFavorites` зовёт уже тестируемый
  `routing.js:migrateFavorites`.
- WB-5: `src/admin.js` — `rolesForEdit` (:242), `scopedBranches` (:249), `canManageUsers` (:280), `invitesDeliverable` (:288),
  `canManageYclientsCredentials` (:292), `canManageMetricVisibility` (:303), `isPlatformAdmin` (:312), `selectedPortalAccountId` (:316),
  `canLinkStaff` (:503), `staffLinkLabel` (:507), `filterUsers` (:863), `filterInitialPasswords` (:918); чистый модуль-приёмник — `src/adminPage.js`
  (89 строк, 100 % покрытие, `tests/admin-page.test.mjs`).
- TS-12: `src/login.js:27-40` `loginWithRetry` (две попытки, повтор только при `isTransientAuthError`, пауза 450 мс); `login.js` в Node не
  грузится (верхний уровень читает DOM), поэтому функцию нужно перенести.

## Что сделать

Каждый пункт — **отдельный коммит**, тесты — тем же коммитом (сначала красные, потом перенос). Порядок: (a) → (b) → (c) → FE-7 → FE-8 → WB-5 → TS-12.

### (a) `web/src/viewAccess.js`
1. Файл с константами видов (экспортировать, потому что `main.js` ещё читает `MANUAL_FACT_VIEWS` в `setActiveView` (:3490), `YANDEX_PAY_TAB` (:3496, :4115),
   `SETTINGS_VIEWS`/`BRANCH_PAYMENT_VIEWS`/`YANDEX_PAY_VIEWS` в `applyDashboardPermissions`) и чистыми функциями с явным контекстом
   `ctx = { user, hasApiKey, today }` (`today` — строка `YYYY-MM-DD`, как отдаёт `inputDateValue(branchToday())`):
   ```js
   export function canAccessView(view, ctx) { /* тело из main.js, hasX() → hasX(ctx) */ }
   export function defaultYandexPayView(ctx) {...}   // defaultYandexPayMode({daily, monthly, today: ctx.today, dailyFrom: ctx.user?.yandex_pay_daily_from || null})
   export function accessibleView(view, ctx) {...}
   export function viewFromLocation(location, ctx) {...}   // {pathname, hash}
   ```
   `isYandexPayView(view)` и `hasSettingsAdminAccess(user, hasApiKey)` — тоже экспорт. Роли `USER_ADMIN_ROLES` берутся из `auth.js` (после задачи 30
   `auth.js` грузится в Node; без неё — получать набор аргументом).
2. В `main.js`: одна обёртка `const accessCtx = () => ({ user: currentUser, hasApiKey: Boolean(apiKey), today: inputDateValue(branchToday()) })`,
   `canAccessView(view)` и др. становятся однострочниками `viewAccess.canAccessView(view, accessCtx())` (или заменить вызовы напрямую: их ~15). «Сегодня» читается
   **при каждом вызове** (AGENTS.md «База сравнения на Обзоре»: филиальный день, не при загрузке страницы) — `accessCtx` обязан быть функцией, не константой.

### (b) `period.js`
3. Добавить в `period.js` (рядом с `defaultReportDates`): `overviewPresetRange(preset, today = branchToday())` (тело без изменений: `getDay() || 7` для недели,
   квартал `Math.floor(month / 3) * 3`), `previousMonthValue(month, today = branchToday())`, `filterPeriod(filter)` (читает `filter.start/end/day/month?.value`;
   `monthRange` уже в модуле). Удалить копии из `main.js`.
4. Предикат клавиши: `periodStepForKey(event, state)` → `-1 | 1 | null`. `event` — `{key, ctrlKey, metaKey, altKey, shiftKey, defaultPrevented, isComposing, repeat}`;
   `state` — готовые булевы значения, которые считает DOM-обвязка: `{ inEditable, inMonthPicker, modalOpen, columnMenuOpen, inScroller }` (порядок
   проверок как сейчас; любая истина → `null`). Эксорт также `PERIOD_STEP_SCOPES = { overview: '#overview-view', plan: '#plan-view', reports: '#reports-viewer.visible' }`.
   В `main.js` обработчик остаётся (он трогает DOM: `closest`, `querySelector`, `lastPointerTarget`), но решение «срабатывать ли» берёт у предиката.
5. `defaultDates(filter)` в `main.js` (:883) переписывает `defaultReportDates` (начало месяца … сегодня): заменить две строки на
   `const { start, end } = defaultReportDates(now)`. Это дедупликация чистого кода — входит в коммит.

### (c) `web/src/planFactHtml.js`
6. **Механический перенос** функций из «Где (c)» (≈330 строк) в модуль. Зависимости — только `t`, `escapeHtml`, `formatMetricValue` (`overviewCards.js`), `formatNumber`,
   `planBoard`, `mergedStaffTable`, `spansBranches`, `isScheduleAttributionDiagnostic`. `chartValue` (:1679) используют и графики — **не** переносить, при необходимости
   экспортировать из общего места. Кроме перечисленного, функциям нужны ещё четыре определения `main.js` (проверено разбором свободных идентификаторов): `PLAN_ROW_TYPES` (:1478), `PLAN_SCOPE_HINT_KEYS` (:1550), `PLAN_SCOPE_ORDER` (:1566, читается и вне переносимых — :1805) и `formatPlanRule` (:2047). Те, что читает и остаток `main.js` (`PLAN_SCOPE_ORDER`, `planScopeLabel` — :1814), живут в `planFactHtml.js` одним определением и экспортируются; не копировать. `main.js` импортирует `renderPlanSection`, `renderPlanTable`, `renderMergedStaffSection`, `renderSelectedStaffPlanTable`,
   `renderPlanDiagnostics`, `renderPlanBoardSection`, `renderStaffWithoutRowsNote`. Вычисление `scopeText` (:2185-2188) и заголовка/подписи снимка
   (`openPlanSnapshot` :2114) можно вынести чистыми функциями там же (по желанию, без тестов разметки).
7. Контракт разметки для `keepFactRows` (`data-plan-row`, `data-plan-col`, `data-fact-title`) держать в **одном** файле и одним комментарием («эту разметку читает `planSnapshot.js`»).
8. AGENTS.md, «Мобильная адаптация» → «План/факт по сотрудникам…» (~:1545): `renderMergedStaffSection` теперь в `planFactHtml.js`; ~:1129 `renderStaffWithoutRowsNote`.

### FE-7 `dashboardRequestState.js`
9. Перенос по областям (**без изменения логики**), потребителей меньше шести, поэтому прямое обновление импортов вместо шима:
   - `web/src/reports/filters.js` ← URL и фильтры отчётов (см. «Где»);
   - `web/src/serviceManagement.js` ← восемь функций «Услуг» (в `kpiGroups.js` не класть: он про группы, и `dashboardRequestState` сам тянет оттуда `rowMatchesGroupFilter`);
   - `web/src/reports/chartSpec.js` ← `shouldRenderReportDataLabel`, `chartTooltipValue` (`chartSpec.js` уже импортирует первую — станет локальной);
   - в `dashboardRequestState.js` остаются запрос и область (≈90 строк).
10. Разрезать `tests/dashboard-request-state.test.mjs` теми же границами (`report-filters.test.mjs`, `service-management.test.mjs`; тесты переезжают с функциями).
    Добавить тест `reportRefreshPresentation` (две ветки) — единственная функция домена без теста.

### FE-8 `reports/catalogModel.js`
11. Перенести шесть помощников + избранное: `rememberReportData`, `uniqueSorted`, `optionHtml`, `reportMatches`, `reportPath`, `reportIdFromLocation`, `getFavorites`,
    `saveFavorites`. Две сигнатуры меняются ради теста (по умолчанию то же поведение): `reportIdFromLocation(location = window.location)`,
    `getFavorites(storage = localStorage)` / `saveFavorites(favorites, storage = localStorage)`. `migrateStoredFavorites` остаётся в `index.js` (или переезжает вместе).

### WB-5 `adminPage.js`
12. В `adminPage.js` (чистый модуль, без импорта DOM и `auth.js`): `filterUsers(rows, query, { t, branchTitles })`, `filterInitialPasswords(rows, query, { branchTitles })`,
    `canManageUsers(adminMeta, role, adminRoles)`, `invitesDeliverable(adminMeta)`, `canManageYclientsCredentials(adminMeta, role)`,
    `canManageMetricVisibility(adminMeta, role)`, `isPlatformAdmin(adminMeta, role)`, `rolesForEdit(adminMeta, user)`, `scopedBranches(adminMeta, branches)`,
    `canLinkStaff(user, staffAccountRoles)`, `staffLinkLabel(row, t)`; `role` — это `currentUserRole`, поведение `currentUserRole || adminMeta?.role` сохранить внутри.
    В `admin.js` остаются однострочные обёртки над глобалами. Идентичность-защиты (`linkingUser === user`, `tenantRequestGuard`) и `ADMIN_ROLES = new Set(USER_ADMIN_ROLES)`
    остаются в `admin.js` (единственный импорт списка из `auth.js`).

### TS-12 `loginWithRetry`
13. Перенести `loginWithRetry(email, password, { fetcher = authFetch, pause = wait } = {})` в `auth.js` рядом с `isTransientAuthError` и `wait`; `login.js` импортирует.

## Тесты (сначала)

Все — юнит-тесты на чистых функциях (политика: поведение, не текст интерфейса; тексты и локализация не проверяются; подстановки `t` — тождественные).

- **(a) `tests/view-access.test.mjs`, матрица пользователь × вид** (доступ задают серверные флаги, роль решает только настройки — проверено по `manualFactAccess.js`,
  `yandexPayAccess.js`, `branchPaymentsAccess.js`):
  - роли `owner`, `branch_admin`, `platform_admin` (в `USER_ADMIN_ROLES`) → `planSettings`/`serviceManagement` доступны; `manager`, `admin`, `barber` → нет, `accessibleView` отдаёт `overview`;
  - `manual_fact_scope` `'branch'`/`'self'` → `reviewFacts` доступен, `'none'`/нет поля/неизвестное → нет; **`opzFacts` недоступен всем** (`HIDDEN_VIEWS`), включая `hasApiKey`;
  - `yandex_pay_scope` → `yandexPayFacts`; `branch_payments_access === true` → `yandexPayMonthly`;
  - нет пользователя: `hasApiKey: true` → всё открыто, кроме `opzFacts`; `hasApiKey: false` → только обзор/план/отчёты;
  - `'yandexPay'`: открыт оба режима, `today < yandex_pay_daily_from` → месячный, `today >= daily_from` → дневной; доступен один режим → он; ни одного → `overview`;
    ссылка на закрытый редактор → ближайший доступный;
  - `viewFromLocation`: `/reports`, `/reports/`, `/reports/x` → `reports`; `/reportsx` → `overview`; хэши `#plan-fact`, `#plan-settings`, `#services`, `#review-facts`,
    `#yandex-pay`, `#yandex-pay-daily`, `#yandex-pay-monthly`; `#opz-facts` и неизвестный хэш → `overview`; хэш закрытого вида → `overview`.
- **(b)** `tests/period-step.test.mjs` / новый `period-preset.test.mjs`: `overviewPresetRange` при фиксированном `today` — неделя (**воскресенье 2026-12-06 → начало 2026-11-30**, вторник → понедельник того же дня),
  месяц, квартал (15.11 → 01.10; 05.01 → 01.01), год, неизвестный пресет → окно из одного дня; `previousMonthValue('2026-01') === '2025-12'`, пусто → месяц перед `today`;
  `filterPeriod` для `{start,end}`, `{day}`, `{month}` (`''` → пустое окно); `periodStepForKey`: ←/→ → -1/+1; с любым модификатором, `repeat`, `isComposing`, `defaultPrevented`,
  в поле ввода, в месячном пикере, при открытом диалоге, при открытом меню столбцов, в прокручиваемом блоке → `null`; другая клавиша → `null`.
- **(c)** характеризационного теста нет (разметка). **Снимок до/после в браузерной панели** (демо-тенант, данные март–июль 2026; не браузер владельца): перед переносом сохранить
  `innerHTML` хэши `#plan-fact-table` в режимах «Таблица» и «Планы» для: сеть, один филиал, один сотрудник, выбранная группа сотрудников, неделя/месяц; тот же прогон после. Хэши
  равны; кнопка «Снимок» даёт тот же фактовый вид (проверяет `keepFactRows`).
- **FE-7/FE-8:** существующие тесты переезжают и остаются зелёными. Новые: `reportMatches` (поиск по `id`, по алиасу, по названию/описанию; фильтры группа/роль/тема; «только избранное»);
  `rememberReportData` (после 21-й вставки вытеснен самый старый; повторная запись ключа делает его самым новым); `reportPath('a b', 'x=1') === '/reports/a%20b?x=1'`, пустой id;
  `reportIdFromLocation` (старый `?report=<id>`, хвостовые слэши, закодированный сегмент, чужой путь → `''`); `getFavorites` на `'{bad'` → пустое множество, `saveFavorites` при
  бросающем хранилище не падает.
- **WB-5:** таблицы `(role, adminMeta)` → видимость: `manager` заблокирован, `branch_admin` не управляет кредами, платформенный админ без выбранного тенанта, `can_manage_users` явным булевым
  главнее роли, `invites_deliverable: false` → ложь, `undefined` → истина; `rolesForEdit` включает собственную роль пользователя и назначаемые; `scopedBranches` с `company_ids` и без;
  `filterUsers`: поиск по id/staff_id/email/роли/названию филиала, пустой запрос возвращает те же строки, строка `'—'` не участвует в корпусе; `canLinkStaff`.
- **TS-12:** `tests/login-retry.test.mjs`: временная ошибка → успех (два вызова, одна пауза); нетемпорарная — один вызов, ошибка пробрасывается; временная дважды — второй вызов, бросается последняя ошибка;
  паузы передаются через `pause`, реальных таймеров нет.

## Подводные камни

- **Загрузка `auth.js` в Node** (для (a), WB-5 и `loginWithRetry`): до задачи 30 он тянет `.css` и `import.meta.env`. Поэтому задача зависит от 30; иначе нужны инъекции.
- **`main.js` по-прежнему не грузится** — не пытаться его импортировать ради теста. Проверять, что новые модули не импортируют ничего с DOM на верхнем уровне
  (`viewAccess.js` — только чистые модули; `planFactHtml.js` берёт `t` из `i18n.js`, которая в Node грузится).
- **«Сегодня» — филиальный день на каждом вызове** (AGENTS.md «База сравнения на Обзоре»): в `viewAccess` и `period.js` нельзя фиксировать `today` при загрузке модуля; параметр по умолчанию `= branchToday()` вычисляется на вызове — оставить так.
- **`opzFacts` скрыт владельцем 22.11.2026** (AGENTS.md «Ручные факты»): матрица обязана закрепить «всегда `overview`», а не «зависит от роли»; не «чинить» это.
- **Режим только для разработки `VITE_API_KEY`**: параметр `hasApiKey` в матрице остаётся; его удаление — отдельное решение владельца (S2-08).
- **Разметочный контракт `planSnapshot.js`**: при переносе (c) легко потерять `data-plan-row` / `data-plan-col` / `data-fact-title` — снимок PNG станет «планом и фактом» вместо «факта»; в тесте это не видно, проверять кнопкой «Снимок» в панели.
- **AGENTS.md называет функции `main.js`** (`renderMergedStaffSection`, `renderStaffWithoutRowsNote`, `scopeParams()` в `dashboardRequestState.js` — строка ~1055); обновить в тех же коммитах (поиск по имени).
- **Циклы импорта:** `reports/filters.js` ← `dashboardRequestState.js`? нет: новый модуль не должен импортировать `dashboardRequestState.js` обратно; `staffLevels.js`/`multiSelect.js` — листья. `reports/format.js` теперь импортирует `./filters.js` (раньше `../dashboardRequestState.js`) — проверить `report-charts.test.mjs`.
- `optionHtml` — разметка (HTML-строка с `data-name`, `data-key`): переносится без теста; её потребители — `renderBranches`/`renderLevels` и `staffOption` (`staff-label.test.mjs` уже держит данные).
- Три копии кода шагов периода (`stepOverviewPeriod`, `stepPlanPeriod`, `stepPeriod` в отчётах) в эту задачу **не входят**: они отличаются порядком побочных эффектов (подсветка пресета, `syncMonthPicker`, `renderBranches`, `refreshPeriodSteps`, `scheduleReload`) и не сводятся к чистой функции без новой абстракции — это Дедупликация, а не извлечение.

## Готово, когда

- [ ] `cd web && npm test` зелёный, число тестов выросло; `npm run build` зелёный.
- [ ] В `main.js` нет определений `canAccessView`, `accessibleView`, `viewFromLocation`, `overviewPresetRange`, `previousMonthValue`, `filterPeriod` и строителей План/факта из списка; строк стало меньше примерно на 450.
- [ ] `dashboardRequestState.js` — только запрос и область; `grep -rn "dashboardRequestState" web/src` не находит потребителей перенесённых функций.
- [ ] Покрытие: строки для `viewAccess.js`, `reports/filters.js`, `reports/catalogModel.js`, `serviceManagement.js`, `adminPage.js` (≥ 95 %), `login`-функция в `auth.js`.
- [ ] Снимок `#plan-fact-table` до/после (c) совпал по хэшам для всех сочетаний из списка; результат записан в описании PR.
- [ ] AGENTS.md не ссылается на перенесённые имена по старому адресу.

## Не делать

- Не оборачивать `main.js` в `start()` и не делить его на фабрики видов (FE-1 → S2-04).
- Не писать тесты разметки `planFactHtml.js`, `optionHtml` и любых строителей HTML.
- Не объединять `reports/index.js` и `main.js` построители опций филиалов/сотрудников (FE-5): расхождение подписи филиала без названия — отдельный дефект и правится в задаче 10.
- Не вводить класс/контекст доступа с состоянием и не менять сигнатуры access-хелперов (`hasApiKey`) в этой задаче.
- Не разбивать `admin.js` на модули по ответственностям (WB-5, шаг 3 — второй этап): только чистые предикаты и два фильтра.
- Не расширять `reports/index.js` заодно FE-4/FE-5.
