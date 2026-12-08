# 30. Инфраструктура web-тестов

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | S–M | низкий | — | WB-4, TS-11 |

## Проблема

В `web/tests` два способа загрузить модуль: обычный `import` с хуком `--import ./tests/json-modules.mjs` (большинство файлов) и
отдельный Vite-сервер на файл (`createServer(...).ssrLoadModule`). Второй нужен только потому, что три модуля импортируют `.css`
(`auth.js` → `reauth.css`, `idleSession.js` → `idleSession.css`, `customSelect.js` → `custom-select.css`), а `auth.js:25`
читает `import.meta.env.VITE_API_BASE` без `?.` (в голом Node `import.meta.env` — `undefined`, чтение свойства бросает).

Цена сегодня (проверено):
- **Покрытие слепо к самому критичному коду.** Модули, загруженные через `ssrLoadModule`, в таблице покрытия Node отсутствуют:
  в `web/` нет строк для `auth.js` (869 строк: сессии, CSRF, refresh, межвкладочные блокировки), `idleSession.js`, `dashboardApi.js`,
  `customSelect.js`. Эти модули тестами покрыты хорошо (48 тестов в `auth-runtime.test.mjs`), но это не видно и не контролируется.
- **Шесть мест создания сервера в четырёх файлах:** `auth-runtime.test.mjs:135` (`loadAuthModule`, вызывается ~30 раз — по
  серверу на тест) и `:147` (`loadCustomSelectModule`), `idle-session.test.mjs:23`, `dashboard-api.test.mjs:63`,
  `format.test.mjs:29`. Конфиг сервера один и тот же, скопирован.
- **Пять копий `MemoryStorage`** (`auth-runtime.test.mjs:8`, `dashboard-api.test.mjs:5`, `format.test.mjs:5`,
  `idle-session.test.mjs:8`, `editor-drafts.test.mjs:15`) с разным набором методов (в `idle-session` и `format` нет `removeItem` /
  `key` / `length`), плюс `stubLocaleStorage` в `stub-canvas.mjs:75` и одноразовые хранилища в `theme.test.mjs:63`,
  `table-sort.test.mjs:75`. Исправление семантики хранилища правится пять раз.
- **Устаревший комментарий** в `format.test.mjs:24-28`: «обычный node не загрузит `i18n.js`» — хук `json-modules.mjs` это уже решил;
  `format.js` (`reports/format.js`) импортирует только `dashboardRequestState.js` и `i18n.js` и не требует Vite вовсе.

Скорость — не причина: весь `npm test` ≈ 5 с, 558 тестов. Причина — невидимое покрытие и три копии конфигурации.

## Где

- `web/tests/json-modules.mjs` — `registerHooks({ resolve })`, только JSON-атрибут.
- `web/package.json` — `scripts.test` (с `--import`) и `scripts.test:auth` (**без** `--import`, его зовёт `scripts/preflight.sh:62`).
- `web/src/auth.js:25` — `import.meta.env.VITE_API_BASE` без `?.`; `web/src/dashboardApi.js:11,13` уже с `?.`.
- Другие читатели `import.meta.env`: `login.js:45,49,50`, `main.js:190` (все без `?.`; тесты их пока не грузят — станет важно в задаче 32/TS-12 для `login.js`).
- Модули с `import '….css'`, которые нужны тестам: `auth.js`, `idleSession.js`, `customSelect.js`. Остальные (`jumpNav`, `onboarding`, `admin`,
  `settings`, `main`, `reports/index`, страницы входа) тесты не грузят.
- `web/tests/helpers/` (`fake-dom.mjs`, `manual-editor-env.mjs`) — место для общего хелпера; `web/tests/stub-canvas.mjs:75`.
- `AGENTS.md`, раздел «Тема, цвета и мелкие удобства интерфейса (web/)», пункт «Стили темы подключены `<link>`…» (строка ~1662).

## Что сделать

Порядок коммитов: 1 → 2 → 3 → 4 (каждый зелёный отдельно).

1. **Общий `MemoryStorage`.** `web/tests/helpers/memory-storage.mjs` с одним классом (полный набор: `getItem`, `setItem`,
   `removeItem`, `key`, `length`). Заменить пять копий импортом. `stubLocaleStorage` и ad hoc-хранилища в `theme`/`table-sort`
   не трогать: они намеренно уже́ (первое — заглушка «ничего не сохранено», остальные — под конкретную проверку).
2. **Хук `.css`.** В `json-modules.mjs` добавить `load`:
   ```js
   registerHooks({
     resolve: /* как сейчас */,
     load(url, context, nextLoad) {
       if (url.endsWith('.css')) return { format: 'module', source: 'export default {};', shortCircuit: true };
       return nextLoad(url, context);
     },
   });
   ```
   Обновить шапку-комментарий файла (теперь он про JSON **и** CSS).
3. **`import.meta.env?.`.** `auth.js:25` → `import.meta.env?.VITE_API_BASE || ''`; то же в `login.js:45,49,50` и `main.js:190`
   (Vite при сборке заменяет `import.meta.env.X` статически, `?.` вариант он тоже подставляет — проверить `npm run build`
   и grep по `dist/assets/*.js` на отсутствие `import.meta.env`).
4. **Перевести тесты на обычный `import`.**
   - `format.test.mjs`, `idle-session.test.mjs`: `await import('../src/…')`, убрать `createServer` и `server.close()`.
   - `auth-runtime.test.mjs`: `loadAuthModule` → `await import(\`../src/auth.js?v=${++loadCounter}\`)` (свежий экземпляр на тест,
     как сейчас даёт новый сервер); `loadCustomSelectModule` → обычный `import`. `{ auth, server }` → `{ auth }`, убрать
     все `t.after(() => server.close())` (~30) и `Promise.all([...server.close()])` в межвкладочных тестах (:760, :791, :841…).
   - `dashboard-api.test.mjs` **оставить на Vite**: он задаёт `define: { 'import.meta.env.VITE_API_BASE': 'http://127.0.0.1:9999' }`,
     и три проверки (:101, :305-306) опираются на этот адрес (fallback `127.0.0.1` → `localhost` в `dashboardApi.js:27-28`). Это
     единственное оправданное исключение; оставить в файле комментарий «Vite нужен ради `define`». Его `MemoryStorage` заменить общим.
   - `package.json`: `test:auth` → `node --import ./tests/json-modules.mjs --test --test-timeout=20000 tests/auth-runtime.test.mjs`
     (иначе после шага 4 `npm run test:auth` — а его зовёт `preflight.sh` — упадёт на `.css`).
5. **Правило в AGENTS.md.** Сейчас: «в модуле, который грузят тесты, CSS не импортируется». После хука это неверно. Решение:
   **правило снимается** для тестового пути (хук отдаёт пустой модуль), остаётся только факт про `theme.css`: он по-прежнему
   подключён `<link>` в `<head>` (первая отрисовка без вспышки и `theme-init.js`), причина «Node не читает css» уходит. Заменить
   предложение «Общее правило: …» на «Тесты читают `.css` через хук `tests/json-modules.mjs` (пустой модуль); стили `theme.css` подключены
   `<link>` ради первой отрисовки». Правило про точки входа (`reportTables.css` ← `reports/index.js`, `periodStep.css` ← `main.js`) не нужно, убрать.

## Тесты (сначала)

Новых тестов нет — это перенос инфраструктуры. Страховка — существующие 558:
1. До правки: `cd web && npm test 2>&1 | tail -15` — записать число тестов/pass/fail; `npm run test:auth` — тоже.
2. После каждого коммита: те же числа. **Число тестов не должно измениться** (ни потерянных, ни дублей).
3. Охват: `cd web && node --import ./tests/json-modules.mjs --experimental-test-coverage --test "tests/*.test.mjs" 2>&1 | grep -E "auth.js|idleSession.js|customSelect.js"` —
   после шага 4 эти строки должны **появиться** (раньше их не было). Это и есть цель задачи.
4. `npm run scan:auth-tokens` и `npm run build` + `npm run scan:auth-build` — зелёные.

## Подводные камни

- **Свежий экземпляр — только у самого `auth.js`.** Новый Vite-сервер давал свежие копии **всех** модулей графа (`i18n`, `idleSession`,
  `editorDrafts`, `formHelpers`). `?v=n` пересоздаёт лишь `auth.js`; его зависимости общие на процесс. Состояние в них: `i18n.js`
  `cachedLocale` (`:10`, кэш локали читается один раз — тесты везде ставят `navigator.language = 'en-US'`, расхождения нет, но
  проверить), `idleSession.js` (фабрика `createIdleMonitor` — состояние на экземпляре, не на модуле: безопасно). `storage.js`
  читает глобалы на вызове — безопасно (комментарий в файле это обещает). Если какой-то тест зависит от свежего `i18n` — не лечить
  сервером, а сбросить явно.
- **Межвкладочные тесты** (`auth-runtime.test.mjs:758-880`) загружают **два** `auth.js` одновременно с общими глобалами
  (`reuseGlobals: true`). С `?v=n` у них будут разные номера — работает; проверить эти тесты первыми.
- `loadedAuthModules` (`:85`) чистит предыдущие копии вызовом `clearLocalSession()`, чтобы старый idle-монитор не разлогинил новый
  тест; логика остаётся, ничего не менять.
- **`define` в Node не работает**: ни один модуль, кроме `dashboardApi.js`/`auth.js`, базу API не читает; после шага 4 в
  `auth-runtime` `apiBase === ''` (раньше тоже — там `define` не задавался). Проверить, что тесты не ждут абсолютных URL.
- `registerHooks` — синхронные хуки Node; `load` для `.css` должен вернуть `shortCircuit: true`, иначе Node попытается прочитать файл
  как текст и бросит `ERR_UNKNOWN_FILE_EXTENSION`.
- **CI.** `deploy-vm.yml:82` зовёт `npm test` (глоб `tests/*.test.mjs` не менять), `:86` `npm run scan:auth-tokens` — оба не зависят
  от способа загрузки. `vite` остаётся devDependency ради сборки и `dashboard-api.test.mjs`.
- `tests/*.test.mjs` глоб не захватывает `tests/helpers/*.mjs` — новый хелпер тестом не станет (имя без `.test.`).
- Не путать с правилом владельца о тестах: хелпер хранилища — инфраструктура, а не проверка текста интерфейса.

## Готово, когда

- [ ] `cd web && npm test` — то же число тестов, всё зелёное; `npm run test:auth` зелёный.
- [ ] `grep -rn "createServer" web/tests` находит только `dashboard-api.test.mjs`.
- [ ] `grep -rn "class MemoryStorage" web/tests` находит только `helpers/memory-storage.mjs`.
- [ ] Таблица покрытия показывает `auth.js`, `idleSession.js`, `customSelect.js`.
- [ ] `grep -rn "import.meta.env\.[A-Z]" web/src` — пусто (везде `?.`); `npm run build` и `npm run scan:auth-build` зелёные.
- [ ] Строка AGENTS.md про «CSS не импортируется» обновлена.

## Не делать

- Не писать общий DOM-стаб и не подключать jsdom (политика: узкие фейки; `fake-dom.mjs` не трогать).
- Не переводить `dashboard-api.test.mjs` на обычный `import`, пересочиняя `apiBase` через глобали: это правка продакшн-кода ради теста.
- Не лезть в содержимое тестов `auth-runtime` (дробление файла — вне задачи, WB-9 уходит во второй этап).
- Не добавлять в хук трансформацию `import.meta.env` и обработку других расширений (`.svg`, `.png`): они не нужны.
