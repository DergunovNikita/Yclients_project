# 31. Реестр редакторов в `main.js`

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | S–M | средний | — | FE-3 (разблокирует FE-1 и задачу 34) |

## Проблема

Ответ на вопрос «что в этом виде не сохранено / сохраняется / как это отбросить / как сохранить» записан в `web/src/main.js`
семью местами (перечислены ниже; `navigationNeedsGuard` лишь комбинирует два других) плюс 10-флаговая сигнатура
`editorSaveDockState`. Три редактора ручных
фактов (отзывы, ОПЗ, Яндекс Пэй по дням/по месяцам) уже отдают единую форму `{ dirty, saving, discard(), save() }`
(`manualEditors.byView`, `manualEditors.js:604`), а План-настройки и «Услуги»/«KPI-группы» перечисляются поимённо — флагами
модульного уровня (`planSettingsDirty`, `planSettingsSaving`, `serviceManagementDirty`, `serviceManagementMutationPending`,
`kpiGroupsDirty`, `kpiGroupsBusy`).

Чем грозит: новый редактор (так добавлялся месячный Яндекс Пэй) нужно вписать в 7 мест; пропущенное место — молчаливая потеря
несохранённого ввода (нет диалога при уходе) либо плавающая кнопка, которая не появляется. Две единицы того же ряда уже
разъехались: `hasUnsavedEditorWork` смотрит все виды сразу, остальные — только активный.

## Где

Все номера строк — `main.js` на `44b924a`.
- `hasProtectedDirtyChanges` (:489) — активный вид, только `dirty`; сервисы: `serviceManagementDirty || kpiGroupsDirty`.
- `protectedSavePending` (:497) — активный вид, `saving`; сервисы: `serviceManagementMutationPending || kpiGroupsBusy`.
- `discardProtectedChanges` (:505) — `resetPlanSettingsToSaved` / `resetServiceManagementToSaved` + `resetKpiGroupsToSaved` / `manualEditors.byView[activeView]?.discard()`.
- `updateFloatingEditorSave` (:558) — собирает 10 флагов для `editorSaveDockState`, плюс `planSettingsLoading` / `serviceManagementLoading`
  отключают кнопку (:581-582).
- `hasUnsavedEditorWork` (:633) — **все** виды, `dirty || saving`; регистрируется `registerUnsavedWork` (:642) и читается `beforeunload` (:4257).
- обработчик клика `els.floatingEditorSaveButton` (:~3998-4006) — `savePlanSettings` / `saveKpiGroups` (если `kpiGroupsDirty`) иначе
  `saveServiceManagement` / `manualEditors.byView[activeView]?.save()`.
- `navigationNeedsGuard` (:4145) — `protectedSavePending() || hasProtectedDirtyChanges()` для popstate.
- `editorSaveDockState` (`unsavedChanges.js:31`) — вызывается из `main.js:559` и **из `admin.js:1107`** (редактор видимости метрик, вид
  `metricVisibility`). Тесты: `tests/unsaved-changes.test.mjs` (строки 80–190, 282–305 — таблица видимости по видам).
- `createManualEditors` (`manualEditors.js:325`), `manualEditors.byView` (`:604`) — форма-образец; поля `dirty`/`saving` там обычные свойства
  объекта редактора (`manualEntryEditor.js:40-41`), не геттеры.

## Что сделать

Порядок коммитов (каждый зелёный и проверяемый отдельно):

1. **Чистые помощники** в `unsavedChanges.js` (рядом с `createUnsavedChangesGuard`), без DOM:
   ```js
   export const editorIsDirty = (editors, view) => Boolean(editors[view]?.dirty);
   export const editorIsSaving = (editors, view) => Boolean(editors[view]?.saving);
   export const anyEditorUnsaved = (editors) => Object.values(editors).some((e) => e.dirty || e.saving);
   ```
   + тест (ниже). Больше ничего нового — никаких классов.
2. **Два адаптера и реестр** в `main.js`, после `const manualEditors = createManualEditors(...)` (до `hasUnsavedEditorWork`):
   ```js
   const editorsByView = {
     planSettings: {
       get dirty() { return planSettingsDirty; },
       get saving() { return planSettingsSaving; },
       get loading() { return planSettingsLoading; },
       discard: resetPlanSettingsToSaved, save: savePlanSettings,
     },
     serviceManagement: {
       get dirty() { return serviceManagementDirty || kpiGroupsDirty; },
       get saving() { return serviceManagementMutationPending || kpiGroupsBusy; },
       get loading() { return serviceManagementLoading; },
       discard() { resetServiceManagementToSaved(); resetKpiGroupsToSaved(); },
       save() { return kpiGroupsDirty ? saveKpiGroups() : saveServiceManagement(); },
     },
     ...manualEditors.byView,
   };
   ```
   Переписать на реестр: `hasProtectedDirtyChanges` → `editorIsDirty(editorsByView, activeView)`, `protectedSavePending` →
   `editorIsSaving(...)`, `discardProtectedChanges` → `editorsByView[activeView]?.discard()`, `hasUnsavedEditorWork` →
   `anyEditorUnsaved(editorsByView)`, клик по плавающей кнопке → `editorsByView[activeView]?.save()`,
   `navigationNeedsGuard` остаётся комбинацией двух. Тела старых функций удалить.
3. **Док.** `editorSaveDockState({ activeView, editors, isDemo })`: `const editor = editors[activeView]; if (!editor || isDemo) return
   {visible:false, saving:false}; return { visible: Boolean(editor.dirty || editor.saving), saving: Boolean(editor.saving) }`.
   `main.js`: `editorSaveDockState({ activeView, editors: editorsByView, isDemo })`; отключение кнопки —
   `state.saving || Boolean(editorsByView[activeView]?.loading)` вместо двух `activeView === …`. `admin.js:1107`: передать
   `editors: { metricVisibility: { dirty, saving: metricVisibilitySaving } }`. Перенести таблицу `unsaved-changes.test.mjs` на новую
   сигнатуру (сценарии те же).
4. **AGENTS.md** («Общий функционал страниц», пункт «Плавающая кнопка сохранения», ~:1641): «Новый редактор — новый ключ в
   `editorSaveDockState`» → «новый редактор — запись в `editorsByView` (`main.js`) в форме `{dirty, saving, discard, save}`».

## Тесты (сначала)

Политика владельца: поведение, не разметка; никаких проверок текста.
1. **До шага 1** — характеризационная таблица на **старой** сигнатуре уже есть (`unsaved-changes.test.mjs`: «floating save dock …»,
   «…follows the Yandex Pay editors», services, metricVisibility). Запустить `cd web && node --import ./tests/json-modules.mjs --test tests/unsaved-changes.test.mjs` —
   зелёный. Это и есть контракт видимости по виду × `dirty`/`saving` × демо; шаг 3 переносит его, не меняя ожидаемых значений.
2. **Новый тест на помощники** (шаг 1), в том же файле: `editorIsDirty`/`editorIsSaving` берут только активный вид (грязный
   `planSettings` не делает грязным `reviewFacts`); неизвестный вид (`overview`) → `false`; `anyEditorUnsaved` истинен, если грязен
   **любой** вид, включая неактивный (контракт `beforeunload`), и ложен для пустого реестра.
3. **Тест адаптера сервисов** без `main.js`: адаптеры живут в `main.js` и в Node не грузятся (нет DOM, ~150 `getElementById` на
   верхнем уровне), поэтому правило «грязно, если грязна любая из двух панелей; сохраняется, если занята любая; save → группы, если
   они грязны» проверяется в браузерной панели (ниже), а не юнитом. Выносить адаптер в отдельный модуль ради теста — не нужно.
4. **Проверка в браузерной панели** (встроенный браузер, демо-тенант; не браузер владельца), по редакторам:
   - План-настройки: ввести значение → появилась плавающая кнопка; клик по ссылке другой вкладки → диалог «Есть несохранённые
     изменения»; «Остаться» — ввод цел; закрыть вкладку (`beforeunload`) → предупреждение; «Отменить» → кнопка исчезла.
   - «Услуги»: сменить группу строки → кнопка; в панели «KPI-групп» ввод блокируется (взаимоисключение) — это поведение не должно
     пропасть; кнопка сохраняет каталог. Затем наоборот: правка в KPI-группах → кнопка сохраняет группы.
   - Отзывы / Яндекс Пэй: то же. Демо-пользователь: кнопки нет.
   - Выход через «Выйти» с несохранённым вводом не показывает системный диалог закрытия вкладки (это `sessionLeaving`, не трогаем).
   Результат — короткий чек-лист в описании PR.

## Подводные камни

- **Взаимное исключение двух панелей «Услуги»** (AGENTS.md, «Услуги» → «Фронт ведёт себя как остальные редакторы»): каталог и KPI-группы
  блокируют друг друга (`updateServiceManagementControls`, `kpiGroupControls`), поэтому `save()` выбирает «группы, если они грязны»;
  менять порядок нельзя. Адаптер обязан читать **обе** флаги, а не только каталожные.
- `serviceManagementDirty` / `kpiGroupsDirty` пишутся ровно в одном месте (`setServiceManagementDirty`, `setKpiGroupsDirty`), `saving` —
  `setServiceManagementMutationPending` и `kpiGroupsBusy`; геттеры читают актуальные значения на каждый вызов (замыкание над `let`).
- **TDZ.** `editorsByView` должен стоять после `const manualEditors` (`:518`) и до первого вызова из `registerUnsavedWork(...)` (`:642` —
  колбэк ленивый, безопасно). `protectedChangesGuard` (`:~512`) создаётся раньше и вызывает `hasProtectedDirtyChanges` лениво — тоже безопасно,
  но не вызывать guard синхронно при инициализации модуля.
- `discard` у плана — `resetPlanSettingsToSaved` (с `editorDrafts.clear`), у услуг — две функции; **черновики** (`editorDrafts.js`):
  `discard()` обязан чистить их так же, как сейчас (AGENTS.md «Черновики несохранённого ввода»): подключать адаптеры к тем же функциям,
  а не писать новые. Удаление черновика при выходе (`bindDraftFlush`, причина `logout`) от реестра не зависит — слушатель
  `portal:session-transition` в `editorDrafts.js` ничего не читает из `main.js`.
- **`portal:session-transition`** в `main.js` (:647) реестр не читает (он ставит `sessionLeaving`, сбрасывает запросы, загрузчики,
  `currentPlanFactPayload`). В задание на реестр его включать не нужно; объединение двух слушателей — задача 34.
- **Демо** (`document.body.classList.contains('demo-mode')`): кнопка скрыта; в новой сигнатуре `isDemo` остаётся отдельным аргументом.
- `hasUnsavedEditorWork` смотрит **все** виды (в том числе скрытый `opzFacts`, он остаётся в `byView`): не сужать до активного.
- `admin.js` — единственный другой вызывающий `editorSaveDockState`; не забыть при смене сигнатуры (`grep -rn editorSaveDockState web/src`).
- Метод `loading` у адаптеров нужен лишь для отключения кнопки (`planSettingsLoading`, `serviceManagementLoading`); у ручных редакторов
  его нет — `Boolean(undefined)` → `false`, как сейчас.

## Готово, когда

- [ ] `cd web && npm test` зелёный; новый тест помощников есть; ожидаемые значения таблицы дока не менялись (только сигнатура вызова).
- [ ] `grep -n "planSettingsDirty\|kpiGroupsDirty" web/src/main.js` не находит перечислений вне адаптеров, самих редакторов и их контролов;
  функции `hasProtectedDirtyChanges` / `protectedSavePending` / `hasUnsavedEditorWork` / клик по плавающей кнопке — по одной строке.
- [ ] `npm run build` зелёный; чек-лист браузерной панели выполнен по всем пяти редакторам + демо.
- [ ] AGENTS.md обновлён (пункт про плавающую кнопку).

## Не делать

- Не расщеплять `main.js` на фабрики видов (FE-1, второй этап S2-04): здесь только адаптеры внутри `main.js`.
- Не вводить класс `Editor`, события, подписки, `registerEditor()`-API: реестр — обычный объект.
- Не переписывать три ручных редактора и `manualEntryEditor.js` (форма уже общая, покрытие 100 %).
- Не трогать `createUnsavedChangesGuard` и `historyNavigationDecision`.
- Не менять поведение «вкладка ОПЗ доп. скрыта» (`HIDDEN_VIEWS`).
