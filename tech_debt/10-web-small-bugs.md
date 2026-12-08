# 10. Мелкие баги веба

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P2 | S | низкий | — | WB-1, WB-2, WB-3, WB-13, FE-5, FE-10, FE-9 (часть) |

## Проблема

Набор мелочей фронта, каждая из которых либо уже ломает вид (несуществующий класс кнопки), либо прячет опечатки (`?.` на
элементах, которые есть всегда), либо создаёт расхождение между экранами (подпись филиала у сотрудника в отчётах — голое число,
на Обзоре — слово). Все правки маленькие и независимые: **один коммит на пункт**.

Политика владельца: тесты на CSS, разметку и тексты запрещены. Поэтому пункты 1-4 и 7 проверяются **глазами в панели браузера**
(что смотреть — указано), пункты 5-6 — юнит-тестами на чистую логику.

## Где и что сделать

### 1. `btn--small` не существует (WB-1)

- `web/src/admin.js` (~940, 1037, 1038, 1039 — 4 использования) ставят класс `btn--small`; такого правила нет нигде. Определён
  `btn--sm` (`web/src/auth.css:~1079`: min-height 30, padding 4px 10px, font 12px, weight 600).
- **Уточнение к аудиту:** правило `.admin-page .btn--sm { min-height: 30px }` (`auth.css:~1086`) **не лишнее**: селектор
  `.admin-page .btn` (`auth.css:~544`, специфичность 0,2,0: min-height 34, padding 6px 12px, font 13) перебивает `.btn--sm`, и
  именно этот override возвращает высоту 30. Его не удалять.
- Шаг: переименовать в `btn--sm` в четырёх местах. **Видимое изменение (намеренное):** эти 4 кнопки админки станут 30 px вместо 34 px,
  с 12px-шрифтом и меньшими отступами; указать это в описании PR, чтобы владелец не принял за регрессию.
- Проверка глазами: страница Команды — таблица пользователей («Повторить приглашение») и таблица учётных данных YClients;
  светлая и тёмная тема, ширина ≤560 px.

### 2. Мёртвые классы (WB-2)

Нет ни CSS, ни JS-зацепки: `admin-card--tenant` (`web/admin.html:~42`), `admin-checkbox` (`admin.js:~1134`, `admin.html:~130`),
`reports-calculation-scope` (`web/src/reports/generic.js:~50`), `reports-compare` (`generic.js:~213`). Тестов, которые их
называют, нет. Удалить классы из разметки (чисто атрибут `class`; при единственном классе — весь атрибут).

**Оставить:** `reports-note--info` — динамический модификатор (`reports-note--${note.kind || 'info'}`, `generic.js:~31`), стиль несёт
`.reports-note`; `table-snapshot-dialog__hint` (`index.html:~2803`) — покрыт `.table-snapshot-dialog p`, безвреден.
Перед удалением `grep -rn <класс> web/` (src, html, css, tests).
Проверка глазами: Команда (карточка тенанта, чекбоксы), открытый отчёт с блоком «Что считается» и сравнением — вид не изменился.

### 3. Мёртвые правила `.btn--ghost` в онбординге (WB-3)

`web/src/onboarding.css:~94` и `~101` (`.btn--ghost`, `.btn--ghost:hover`): ни `onboarding.html`, ни `onboarding.js` класса не
содержат. Удалить оба правила. Проверка: страница онбординга — шаги выглядят как раньше.

### 4. Лишние `?.` в `admin.js` (WB-13)

Элементы, которые всегда есть в `admin.html`, обращены через `?.`: опечатка в id превращается в тихое «ничего не происходит».
Убрать `?.` у:
- `metricVisibilityBody` (~1185), `yclientsCredentialsForm` (`.reset()` ~1205 и слушатель ~1586), `createStaffAccountForm` (~1388),
  `yclientsCredentialsBody` (~1507);
- `initialPasswordsSearch`, `initialPasswordsBody`, `usersSearch` (~884, 949, 1579-1585);
- `testYclientsCredentialDraftBtn`, `cancelYclientsCredentialEditBtn`, `provisionAccountsBtn`, `saveCredentialsExcelBtn`,
  `distributeCredentialsBtn` (~1587-1593);
- `tenantSelect` (~1693); `credentialsModal.querySelector('[data-close-modal="credentials"]')` (в разметке один раз).
Каждый id сверить с `web/admin.html` до правки.

**Оставить `?.`:** `mountLanguageSwitcher(...)?` (~39 — при одной локали возвращает `null`), всё, что зависит от данных
времени выполнения (`menu?`, `watchedModals.get(modal)?`, `adminMeta?`, `user?`).
Проверка: открыть Команду под `owner` и `platform_admin`, пройти по кнопкам (создать/правка кредов, тест кредов, раздача
доступов, поиск, выбор тенанта), консоль без ошибок.

### 5. Подпись сотрудника в селекторе отчётов — расхождение (FE-5)

- `web/src/main.js` `loadStaff` (~3300-3330) строит `option` через `staffOption(staff, { branchTitle: singleBranch ? '' :
  branchRowTitle(staff, t), translate: t })`, пишет `option.textContent` и `option.dataset.name`.
- `web/src/reports/index.js` `loadStaff` (~540-560) подставляет `person.company_title || String(person.company_id)` — при пустом
  названии в подписи **голое число**, тогда как `branchRowTitle` (`web/src/staffLabel.js`) даёт `translate('dash.branchFallbackWithId', {id})`.
- Шаг: в `staffLabel.js` добавить чистую `staffFilterOptions(staffItems, { singleBranch, translate })`, возвращающую
  `[{ value, text, name }]`; оба вызова превращают данные в свою разметку (в отчётах — через `optionHtml`). Побочно устраняется
  расхождение подписи. Другого поведения быть не должно.
- Тест (в существующем `web/tests/staff-label.test.mjs`, **до** правки): `staffFilterOptions` — один филиал → подпись без названия
  филиала; несколько → с названием; пустое название филиала → то же, что `branchRowTitle` (а не число); `name` — голое имя
  без уровня/филиала (его читают заголовки «Личные показатели»). Не сверять итоговые русские слова, только равенство с
  результатом `branchRowTitle`/`staffOption` и наличие различий между режимами.

### 6. `loadKpiGroups`: ручной счётчик вместо общего примитива (FE-10)

- `web/src/main.js` (~3055): `let kpiGroupsLoadSequence = 0; async function loadKpiGroups() { const sequence = ++kpiGroupsLoadSequence; … }`
  с проверками `sequence !== kpiGroupsLoadSequence || kpiGroupsDirty || kpiGroupsBusy` в `try` и в `catch`.
- В `dashboardRequestState.js` (~367) уже есть `createLatestRequestScope()`: `start()` → `{ signal, isCurrent, finish }`, `abort()`.
  Заменить счётчик на `const kpiGroupsRequests = createLatestRequestScope();`, передать `signal` в `fetchJson`, оставить
  `isSupersededRequest` и проверки «грязно/занято».
- Это **не** ключ `viewRequestScopes` (там overview, plan, planSettings, serviceManagement, reviewFacts, opzFacts,
  yandexPayFacts, yandexPayMonthly, branches, syncStatus) — отдельный `scope`.
- Подводный камень: `start()` прерывает предыдущий запрос; прерванный `fetchJson` бросает «superseded»-ошибку — она должна
  ловиться тем же `isSupersededRequest`, не показываться баннером.
- Проверка глазами: «Услуги» → панель «KPI-группы»: быстрая смена фильтров/«Обновить» — нет мигающей ошибки; правка при
  открытой панели не затирается ответом (проверка «грязно»).
- Юнит-тест на примитив уже есть (если нет — добавить в тест `dashboardRequestState`: два `start()`, первый `isCurrent()` ложен).

### 7. Настройки: у перестановки филиалов нет `beforeunload` (из задачи 35)

- `web/src/settings.js`: редактор порядка филиалов регистрирует `registerUnsavedWork(() => branchOrderChanged(branchOrderSaved,
  branchOrderWorking))`, но не вешает `beforeunload`: закрытие вкладки с несохранённой перестановкой молча её теряет (в `admin.js`
  и `main.js` диалог браузера есть).
- Шаг (минимально, без общего хелпера — он появится в задаче 35): в `settings.js` рядом — флаг `sessionLeaving`, слушатель
  `portal:session-transition` и `beforeunload` с `event.preventDefault(); event.returnValue = ''`, если `!sessionLeaving` и перестановка
  изменена (тот же трёхстрочный образец, что в `admin.js` у `hasUnsavedEdits`). **Это изменение поведения** (владелец увидит
  браузерный диалог при закрытии вкладки с несохранённым порядком) — указать в PR. Задача 35 затем заменит копию общим `guardUnsavedPage`.
- Проверка глазами: переставить филиал без сохранения, закрыть/перезагрузить вкладку — диалог; после «Сохранить» — без диалога.

## Тесты

См. пункты 5 и 6. Для 1-4 тестов нет **намеренно** (CSS/разметка). `cd web && npm test` обязан остаться зелёным; тест на
«нет голых `?.`» не писать.

## Подводные камни

- Номера строк в аудите уехали (`main.js`, `admin.js`); искать по имени функции.
- `.admin-page .btn--sm` — не трогать (см. п. 1), иначе кнопки вернутся к 34 px и снова «выпадут» из таблиц.
- В `admin.js` после снятия `?.` ошибка в отсутствующем id становится исключением при загрузке страницы — это и есть цель, но
  проверьте **оба** языка/роли: `admin.html` один, элементы одни.
- `staffOption`/`optionHtml` — разные потребители: не переписывать отчёты на DOM-хелпер.
- Не забыть `CSP`: правки не вводят inline-скриптов; `web/tests/csp-script-src.test.mjs` зелёный.

## Готово, когда

- [ ] `cd web && npm test` зелёный; `npm run build` проходит.
- [ ] `grep -rn "btn--small" web/` пусто; `grep -rn "admin-card--tenant\|reports-calculation-scope\|reports-compare\b" web/` пусто.
- [ ] Визуальная проверка по пунктам 1-4 и 6 выполнена в панели браузера (светлая и тёмная тема, 375 px и десктоп).

## Не делать

- Не переписывать `main.js` `loadStaff` целиком и не выносить общий «компонент селектора» — только чистая функция подписей.
- Не удалять `reports-note--info` и `table-snapshot-dialog__hint`.
- Не писать тесты на CSS-классы, высоту кнопок или тексты (политика владельца).
- Не трогать `viewRequestScopes` (отдельный механизм видов).
