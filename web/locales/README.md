# Frontend i18n

Runtime internationalization for the Vite frontend. Russian (`ru`) is the
**source of truth**; English (`en`) and Italian (`it`) are translations.

**Only Russian is shipped for now.** `i18n.js` imports `ru.json` alone, so the page is always in Russian
(a stored `app_locale` of `en`/`it` is ignored) and no language switcher is shown. `en.json` and `it.json`
are still kept in step with `ru.json` (`tests/locale-parity.test.mjs`); to switch them back on, import them
in `i18n.js` and add them to `messages` — the switcher reappears by itself once there are two locales.

## Files

- `ru.json`, `en.json`, `it.json` — translation dictionaries (nested JSON).
- `../src/i18n.js` — ES module: `t`, `applyTranslations`, `getLocale`/`setLocale`,
  `mountLanguageSwitcher`, and `intlLocale()` (the BCP 47 tag for `Intl` formatters).

The active locale is persisted in `localStorage` under `app_locale`.

## Key naming convention

- Dotted, stable keys grouped by page or scope: `login.title`, `login.aside.feature1`.
- Cross-page/shared strings live under `common.*` (e.g. `common.email`).
- The product name is **never hardcoded** — always `brand.name` (`brand.mark`
  for the logo glyph). The sign-in and registration pages print `brand.short` with
  `brand.full`, the full reading of the abbreviation, under it: "Platform" would
  otherwise stand twice. The app is not YClients-branded; the product name is
  **"SOAP Platform"**, the same one the e-mails are sent under.
- Keys are `camelCase`; nesting reflects UI structure, not deep hierarchies (keep it flat-ish).

## How markup opts in

- `data-i18n="key"` → sets the element's `textContent` from `t(key)`.
- `data-i18n-attr="attr:key,attr2:key2"` → sets attributes (e.g. `placeholder:login.emailPlaceholder`).

Call `applyTranslations(root=document)` once on load (and it re-runs automatically on
`setLocale`). Every page is `lang="ru"` and its inline text is Russian, the no-JS fallback (the `<title>`
tags are Russian: settings, admin and onboarding do not rewrite them); `ru.json` remains the source of
truth for the translation-key set.

## Adding a language

`en` and `it` are already in `INTL_LOCALE` (`i18n.js`); re-enabling them needs only importing the JSON into the `messages` map (the switcher then reappears).

1. Copy `ru.json` to `<code>.json` (e.g. `de.json`) and translate every value.
2. In `../src/i18n.js`: `import de from '../locales/de.json'` and add it to the
   `messages` map and to `INTL_LOCALE` (e.g. `de: 'de-DE'`).
3. Add a `language.<code>` label to **every** locale file so the switcher lists it.

## Adding/using keys

1. Add the key to `ru.json` first, then mirror it into `en.json` and `it.json`.
2. Reference it via `data-i18n` / `data-i18n-attr` in markup, or `t('key')` in JS.
3. Missing keys fall back to Russian (`DEFAULT_LOCALE` in `i18n.js`), then to the literal key string.

## Wired pages

All Vite entrypoints are wired to the runtime i18n module:

- dashboard/reports: `index.html` + `src/main.js`;
- auth: login, register, forgot/reset password and email verification;
- portal: onboarding, settings and admin.

Each page sets `<html lang>`, applies translations and mounts a language switcher
where the layout provides one (hidden while a single locale ships). New entrypoints should follow the same pattern and
must add every new key to all three dictionaries.
