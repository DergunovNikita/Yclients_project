# 35. Подключение общего набора страниц (page kit)

| Приоритет | Объём | Риск | Зависит от | Источник аудита |
|---|---|---|---|---|
| P3 | M | низкий | 32, 10 (п. 7) | WB-6 + WB-12 (+ FE-9: слияние слушателей `session-transition`) |

## Проблема

AGENTS.md («Общий функционал страниц») требует, чтобы каждая страница несла один и тот же набор: защиту несохранённого ввода, `withBusyButton`,
`renderAlert`/`showError`, переключатель темы. Набор есть, но страницы подключают его руками и по-разному.

1. **Триплет «несохранённая работа»** (`registerUnsavedWork` + флаг `sessionLeaving` по `portal:session-transition` + `beforeunload`) написан
   отдельно в `admin.js` (~1630-1658), `main.js` (:632-650 и :4257-4261), а `settings.js` (:282, редактор порядка филиалов) регистрирует только
   `registerUnsavedWork` и **вовсе не вешает `beforeunload`** — закрытие вкладки с несохранённой перестановкой филиалов молча теряет её.
   В `main.js` на `portal:session-transition` висят два отдельных слушателя (FE-9).
2. **Ошибки на публичных auth-страницах** пишутся руками: `errorEl.textContent = …; errorEl.hidden = false;` — восемь мест
   (`login.js:63-64`, `:97-98`; `register.js:33-34`; `reset-password.js:16-17`, `:39-40`; `verify-email.js:14-15`, `:26-27`;
   `forgot-password.js:28-29`). Это ровно тело `showError` из `formHelpers.js`, которое другие страницы уже используют.
3. **Занятые кнопки** на `onboarding.js` (:104-125 и :138-158) — вручную `disabled` + смена `textContent` + откат в `finally`, вместо
   `withBusyButton` (он ставит `disabled` и класс `is-loading`, от которого зависит курсор `progress`, см. AGENTS «Мобильная адаптация»).
   В `admin.js` (:1322, :1503, :1530) и `settings.js` часть кнопок строк тоже без `withBusyButton`.
4. **Одинаковый старт страницы**: `document.documentElement.lang = getLocale(); applyTranslations(); mountLanguageSwitcher(...)?.addEventListener('change', () => location.reload())`
   повторён в `admin.js:34-36`, `settings.js:17-19`, `onboarding.js:6-8` (у onboarding колбэк — `refreshState`, не `reload`). Публичные страницы
   уже используют `initPage({ titleKey })` (`i18n.js:150`), но он держит смену заголовка, а не перезагрузку.
5. **Нативный `confirm()`** в `settings.js:179` (выйти везде), `:243` (удалить креды), `admin.js:1529` (удалить креды) — единственные
   диалоги вне общего стиля.
6. **Разметка `<dialog class="unsaved-changes-dialog">`** лежит и в `index.html` (~:2779), и в `admin.html` (~:307). Они похожи, но **не побайтно**:
   в `admin.html` у кнопок дополнительные классы `btn btn--ghost` / `btn btn--primary`.

## Где

- `web/src/auth.js:48` (`registerUnsavedWork`), `web/src/unsavedChanges.js` (`askUnsavedLeave`, `createUnsavedChangesGuard`, `editorSaveDockState`).
- `web/src/admin.js` ~1630-1658 (`leaveGuard`, `credentialFormGuard`, триплет), `:1322`, `:1503`, `:1529-1530`.
- `web/src/main.js:632-650`, `:4257-4261` (триплет и два слушателя).
- `web/src/settings.js:179`, `:243`, `:282`.
- `web/src/onboarding.js:104-158`; `login.js`, `register.js`, `reset-password.js`, `verify-email.js`, `forgot-password.js`.
- `web/src/formHelpers.js` (`withBusyButton`, `showError`, `clearAlert`), `web/src/errorDetails.js` (`renderAlert`), `web/src/i18n.js:150` (`initPage`).
- `web/tests/init-page.test.mjs`, `web/tests/locale-parity.test.mjs`, `web/tests/unsaved-changes.test.mjs`.

## Что сделать

Каждый пункт — отдельный коммит; поведение не меняется, кроме явно названного.

1. **`guardUnsavedPage(hasUnsaved)`** в `unsavedChanges.js` (или `auth.js`, рядом с `registerUnsavedWork`): регистрирует провайдер, слушает
   `portal:session-transition` (выставляет `sessionLeaving = true`), вешает `beforeunload` (`preventDefault` + `returnValue`, только если
   `!sessionLeaving && hasUnsaved()`), возвращает `{ isLeaving, dispose }`. Семантика та же, что в `admin.js`/`main.js` сегодня: при смерти
   сессии переход не блокируется диалогом браузера. Подключить в `admin.js`, `main.js` и `settings.js` (`beforeunload` в `settings.js` уже добавлен задачей 10, п. 7 — здесь копия
   в `settings.js` заменяется общим хелпером; поведение не меняется).
2. **FE-9:** в `main.js` слить два слушателя `portal:session-transition` в один (вместе с п. 1: `sessionLeaving` читают и guard, и очистка таймеров);
   порядок действий внутри сохранить.
3. **Auth-страницы → `showError` / `clearAlert`** из `formHelpers.js` (поведение побайтно то же). Переход на `renderAlert` (кнопка «i» с деталями
   запроса) — **решение владельца**, не делать без него: он меняет вид публичных страниц.
4. **`onboarding.js` → `withBusyButton`** для двух форм; подпись «…Loading» оставить явной (`textContent` до и после), `is-loading` добавится
   автоматически. Сверить, что `withBusyButton` не ломает возврат подписи в `finally`.
5. **Кнопки строк `admin.js` (:1322, :1503, :1530) и `settings.js`** — `withBusyButton`, только там, где обработчик асинхронный и кнопка сегодня может быть нажата дважды.
6. **`initPage` для закрытых страниц:** расширить `initPage({ titleKey, onLocaleChange })` или добавить `initAppPage({ onLocaleChange })`, чтобы
   `admin.js`, `settings.js`, `onboarding.js` не повторяли три строки. Значение по умолчанию `onLocaleChange` — `() => location.reload()`.
7. **Три `confirm()`:** это подтверждения **разрушающих действий**, не вопрос «выйти без сохранения», поэтому `askUnsavedLeave` им не подходит.
   Либо оставить (нативный `confirm` — осознанный минимум), либо ввести общий `askConfirm({ title, text, confirmLabel })` на том же `<dialog>`.
   Предложение: **оставить, пока владелец не попросит**; записать это решение в AGENTS одной строкой.
8. **Разметка диалога несохранённого:** не дублировать в двух HTML, а строить из JS (`ensureUnsavedDialog()` в `unsavedChanges.js`) —
   только если п. 7 решит вводить общий диалог. Иначе оставить две копии и пометить комментарием в обеих.
9. **Паритет плейсхолдеров локалей:** в `locale-parity.test.mjs` добавить проверку, что множество `{placeholder}` каждого ключа одинаково в ru/en/it
   (данные, не текст интерфейса). На сегодня расхождений нет, тест лишь фиксирует это.
10. **AGENTS.md:** обновить «Общий функционал страниц» (триплет — `guardUnsavedPage`, auth-страницы на `showError`) и «Несохранённый ввод».

## Тесты (сначала)

Правило владельца: тестов на CSS, разметку и тексты интерфейса нет.

- `guardUnsavedPage` на фейковом `window` (EventTarget с `addEventListener`/`dispatchEvent`): (a) `beforeunload` отменяется при `hasUnsaved() === true`;
  (b) не отменяется при `false`; (c) после `portal:session-transition` не отменяется даже при `true`; (d) `dispose` снимает слушателей и провайдера;
  (e) провайдер видит `registerUnsavedWork`-реестр (`hasUnsavedWork` внутри `auth.js` — через публичное поведение, не внутренности).
- `initPage` с `onLocaleChange`: переключатель вызывает переданный колбэк; без него — `location.reload` (фейковый `location`).
- Паритет плейсхолдеров (п. 9).
- Браузерная панель (не браузер владельца): `/settings.html` — перестановка филиалов, затем закрытие/перезагрузка вкладки показывает диалог;
  `/admin.html` и дашборд — без изменений; onboarding — кнопка шага занята и возвращается при ошибке; auth-страницы — ошибка показывается.

## Подводные камни

- `sessionLeaving` должен выставляться **до** любой реакции `beforeunload` при переходе из-за смерти сессии; порядок слушателей в `main.js` при слиянии
  не менять.
- `settings.js` не импортирует `unsavedChanges.js` сегодня; CSS-импорт в таком модуле теперь безопасен для Node-тестов (хук `web/tests/json-modules.mjs` отдаёт пустой модуль; см. задачу 30).
- `withBusyButton` меняет класс `is-loading`: у кнопок с собственной подписью-загрузкой проверить, что нет двойного индикатора.
- Не склеивать диалоги: у `admin.html` другие классы кнопок.
- Задача зависит от 32: `adminPage.js` и вынесенные чистые функции не должны конфликтовать по правкам `admin.js`.

## Готово, когда

- Триплет написан один раз; `settings.js` предупреждает о закрытии вкладки с несохранённым порядком филиалов.
- В `main.js` один слушатель `portal:session-transition`.
- На auth-страницах нет ручных `errorEl.textContent`/`hidden`; `onboarding.js` использует `withBusyButton`.
- Три копии старта страницы заменены общим вызовом.
- Тесты `guardUnsavedPage`, `initPage` и паритета плейсхолдеров зелёные; `npm test` и сборка проходят.
- AGENTS.md обновлён; решение по `confirm()` записано.

## Не делать

- Не переводить auth-страницы на `renderAlert` без решения владельца.
- Не заменять `confirm()` в этой задаче, если владелец не выбрал общий диалог.
- Не добавлять на `settings.html` быстрый переход и загрузчик (YAGNI: одна панель на вкладку, данные малы).
- Не писать тестов на разметку диалога, CSS и тексты.
- Не трогать продакшн; любые шаги там — только после явной команды владельца.
