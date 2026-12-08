# 34. Жизненный цикл загрузки видов

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | M | средний | 31 | FE-4 (+ заметка FE-9) |

## Проблема

Цикл «начать запрос → показать загрузку → получить → отрисовать → снять индикатор → показать ошибку с повтором» написан руками
в шести местах: `loadPlanFact` (`web/src/main.js:3516`), `loadDashboard` (:3548), `loadPlanSettings` (:2430), `loadServiceManagement` (:2783),
`manualEntryEditor.load` (`manualEntryEditor.js:133`), `openReport` (`reports/index.js:~710`). Скелет везде один:

```
request = beginViewRequest(view) → clearError → setLoading(true) → syncStatus = loadSyncStatus()
try { payload = await fetch; if (!request.isCurrent()) return; render; markViewLoaded; clearError; await syncStatus }
catch (e) { if (isSupersededRequest(e) || !request.isCurrent()) return; showError(e.message, { retry }) }
finally { if (request.isCurrent()) { setLoading(false); request.finish() } }
```

`loadPlanFact` и `loadDashboard` совпадают **построчно** и различаются эндпоинтом, параметрами, функцией отрисовки и ключом вида.
Цена: любая правка инварианта (например, порядок «снять индикатор до `await syncStatus`») делается шесть раз, а ошибка в одном месте проявляется только
в браузере как «вечный индикатор» или чужой ответ, нарисованный поверх нового. Ни одна из копий в `main.js` тестами не покрыта (файл не грузится в Node).

Остальные четыре копии осознанно различаются (см. «Что НЕ сводить»), поэтому задача — **минимальный**: общая функция для двух идентичных загрузок.

## Где

- `loadPlanFact` (`main.js:3516`), `loadDashboard` (:3548) — цель.
- `beginViewRequest` (:824), `markViewLoaded` (:834), `setFilterLoading` (:3401), `loadSyncStatus` (:3406), `showError`/`clearError` (:805/:813), `isSupersededRequest` (импорт из `dashboardApi.js`).
- `stopLoaderWithRequest` (`loader.js:119`; тесты `tests/loader.test.mjs:373-388`) — «вытесненный запрос не гасит индикатор нового»; `createLatestRequestScope` (`dashboardRequestState.js:367`).
- Не сводятся: `loadPlanSettings` (:2430: возвращает булево, `restorePlanSettingsDraft` между отрисовкой и `markViewLoaded`, свой `setPlanSettingsLoading`), `loadServiceManagement`
  (:2783: `void loadSyncStatus()` без ожидания, `settleServiceManagementLoad`, предусловие `serviceManagementLoadAllowed`, параллельный `loadKpiGroups`), `manualEntryEditor.load`
  (вынесен в движок редакторов с 100 % покрытием, host-API), `openReport` (кэш отчётов, свои состояния).
- FE-9: два слушателя `portal:session-transition` в `main.js` — :647 (`sessionLeaving`, `scope.abort()`, `loader.stop()`, сброс `currentPlanFactPayload` и колонок План/факта) и :3874 (`cancelPeriodReloads`);
  ещё один — `reports/index.js:366` (`stepReload.cancel()`), `editorDrafts.js:280` (`bindDraftFlush`).
- Инвариант, который нельзя нарушить: AGENTS.md, «Анимация загрузки» — «успешная загрузка снимает индикатор в точке рендера — `markViewLoaded(view)` — **до** `await syncStatus`, иначе `finally` ждал бы `sync_status`;
  любое другое завершение идёт через `finish()`, который `beginViewRequest` оборачивает (`stopLoaderWithRequest`): гасит индикатор только у **текущего** запроса».

## Что сделать

Один коммит (после задачи 31, чтобы не конфликтовать с правками тех же областей `main.js`).

1. Новый чистый модуль `web/src/viewLoad.js` (без DOM, зависимости — аргументом):
   ```js
   export async function runViewLoad({ view, setLoading, fetch, render, retry }, host) {
     const request = host.beginViewRequest(view);
     host.clearError();
     setLoading(true);
     const syncStatus = host.loadSyncStatus();            // не бросает
     try {
       const payload = await fetch(request);
       if (!request.isCurrent()) return false;
       render(payload.data);
       host.markViewLoaded(view);                         // ДО await syncStatus — инвариант AGENTS.md
       host.clearError();
       await syncStatus;
       return true;
     } catch (error) {
       if (host.isSupersededRequest(error) || !request.isCurrent()) return false;
       host.showError(error.message, { retry });
       return false;
     } finally {
       if (request.isCurrent()) { setLoading(false); request.finish(); }
     }
   }
   ```
   `host` — `{ beginViewRequest, clearError, loadSyncStatus, markViewLoaded, showError, isSupersededRequest }`, собирается в `main.js` один раз из уже существующих функций.
2. `loadPlanFact` и `loadDashboard` становятся вызовом `runViewLoad` (по ~12 строк каждая): `fetch: (request) => fetchJson(path, params, { retry, signal: request.signal })`,
   `render`, `retry: () => loadX()`; `setLoading: (on) => setFilterLoading(filter, on)`. Побочные присваивания (`currentPlanFactPayload = payload.data; renderPlanColumnPicker()`)
   остаются в `render`-колбэке в прежнем порядке.
3. Остальные четыре копии **не трогать**. `manualEntryEditor.load` можно позже перевести на ту же функцию (у него уже host-API) — отдельным решением, не в этой задаче.
4. FE-9 (два слушателя `portal:session-transition`): **не делать здесь**. Слияние безопасно по порядку исполнения (оба обработчика независимы, событие приходит после выполнения тела модуля, так что
   `const overviewReload` не в «мёртвой зоне»), но слушатель :647 всё равно будет переписан в задаче 35 (общий `guardUnsavedPage` забирает `sessionLeaving`); тогда и слить —
   вызов `cancelPeriodReloads()` внутри того же обработчика. До тех пор — не трогать.

## Тесты (сначала)

Политика: поведение, не разметка и не текст. `tests/view-load.test.mjs` — на поддельных `host`, `request`, `fetch`; пишутся **до** переноса и проходят на новой функции (в `main.js` их запустить нельзя, поэтому
функция выносится в модуль первой, а тест фиксирует контракт, который `main.js` обязан соблюдать).
1. **Порядок успешного пути.** `loadSyncStatus` возвращает отложенный промис. Пока он не разрешён: `render` и `markViewLoaded` уже вызваны (порядок: fetch → render → markViewLoaded → clearError), а
   сама `runViewLoad` ещё не завершилась; после разрешения — завершилась с `true`, `setLoading(false)` и `request.finish()` вызваны ровно по разу. Это и есть инвариант «индикатор снимается до `await syncStatus`».
2. **Вытесненный ответ не рисуется.** `request.isCurrent()` стал `false` после `fetch`: `render`, `markViewLoaded`, `showError`, `setLoading(false)`, `finish` — **не** вызваны; результат `false`.
3. **Вытесненная ошибка молчит.** `fetch` бросает ошибку, `isSupersededRequest` → `true`: нет `showError`; при этом, если запрос не текущий, нет и `setLoading(false)`/`finish`.
4. **Ошибка текущего запроса:** `showError(message, { retry })` один раз; `retry` вызывает загрузку заново (счётчик вызовов); `setLoading(false)` и `finish` по разу; результат `false`.
5. **`finish` только у текущего:** запрос, перестав быть текущим во время `await syncStatus`, не вызывает `setLoading(false)` (контракт `stopLoaderWithRequest` уже в `loader.test.mjs`, не дублировать — здесь проверяется вызов `finish` через `request`).
6. Существующие `tests/loader.test.mjs`, `tests/manual-editors.test.mjs`, `tests/dashboard-request-state.test.mjs` остаются зелёными.

**Проверка в браузерной панели** (встроенный браузер, демо-тенант; не браузер владельца), до и после правки, сравнивая поведение:
- первая загрузка Обзора и План/факта: индикатор «первый» (барберский столбик с подписью) виден при медленной загрузке; при повторной (смена периода) — «обновление» (тусклое содержимое + полоса);
- быстрые шаги периода ‹ › / клавиши ←/→ подряд: рисуется только последний ответ, индикатор не залипает и не гаснет раньше последнего;
- переключение вкладок Обзор ↔ План/факт во время загрузки: индикатор нового вида не гасится завершением старого;
- ошибка: остановить локальный API (`uvicorn`) → баннер с «Повторить»; после запуска API нажать — данные загрузились, баннер исчез, индикатор снят;
- в консоли: нет необработанных промисов и ошибок.

## Подводные камни

- **Порядок `markViewLoaded` → `await syncStatus`** — документированный инвариант (AGENTS.md «Анимация загрузки»): `markViewLoaded` вызывать сразу после `render`, ни в коем случае не после ожидания; тест №1 это закрепляет.
- **`finally`-остановка** идёт через `request.finish()` обёртки `beginViewRequest` (`stopLoaderWithRequest`), а не через прямой `viewLoaders[view].stop()`; новая функция не должна звать `stop` сама.
- `request.signal` обязан доходить до `fetchJson` (отмена вытесненного запроса; `setActiveView` отменяет все области, кроме `branches`/`syncStatus`).
- **`retry` передаётся в два места**: в `fetchJson({ retry })` (повтор при сбое авторизации/таймауте самим слоем запросов) и в `showError`. В нынешних копиях оба — `() => loadX()`; не слить в один параметр, если слой запросов ждёт иную сигнатуру.
- `loadPlanFact` пишет `currentPlanFactPayload`, зовёт `renderPlanColumnPicker()` и `renderCurrentPlanFact()` **до** `markViewLoaded` — оставить в `render`-колбэке в том же порядке.
- Вид без `setFilterLoading` (`planSettings`) и вид с `void loadSyncStatus()` не подгоняются под функцию добавлением флагов — именно поэтому они вне задачи.
- `host.loadSyncStatus()` внутри себя использует область `viewRequestScopes.syncStatus` и не бросает; не оборачивать его в `try`.
- `main.js` не грузится в Node: `viewLoad.js` не должен импортировать `main.js`, `dashboardApi.js` (тянет `auth.js`) — всё приходит через `host`.
- AGENTS.md: имена `loadDashboard`/`loadPlanFact` в разделе про загрузчик (`beginViewRequest`, `markViewLoaded`, `stopLoaderWithRequest`) не меняются; добавить строку «загрузка Обзора и План/факта идёт через `runViewLoad` (`viewLoad.js`)» в «Анимация загрузки».

## Готово, когда

- [ ] `cd web && npm test` зелёный; `tests/view-load.test.mjs` покрывает пять сценариев; `npm run build` зелёный.
- [ ] `loadPlanFact` и `loadDashboard` по ≤ 15 строк, без `try/catch/finally`; в `main.js` нет других копий этого скелета для двух видов.
- [ ] Чек-лист браузерной панели выполнен (первая загрузка, обновление, быстрые шаги, смена вкладки, ошибка + «Повторить»).
- [ ] AGENTS.md дополнен строкой про `runViewLoad`.

## Не делать

- Не сводить `loadPlanSettings`, `loadServiceManagement`, `openReport` и `manualEntryEditor.load` в общую функцию «с флагами»: у них разный порядок побочных эффектов и результатов.
- Не писать общий «менеджер загрузок», класс, подписки, `async`-декоратор с повторами: одна функция и один объект `host`.
- Не менять поведение сообщений об ошибках, повторов и таймаутов (`dashboardApi.js`).
- Не объединять слушатели `portal:session-transition` в этой задаче (см. шаг 4 — это задача 35).
- Не переводить `kpiGroupsLoadSequence` (FE-10) на область запросов заодно — другая область и другое правило отмены (`setActiveView` отменяет области видов).
