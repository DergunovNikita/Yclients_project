// A month picker in the page language. The native <input type="month"> draws its text in the browser's UI language
// (an English Chromium shows «November 2026» on a Russian page), cannot be styled, and desktop Safari / Firefox do
// not support it at all. The input stays in the DOM as the single source of truth — everything reads and writes its
// `.value` and listens for `change` — and a trigger button plus a popover become the visible control.
import { getLocale, t } from './i18n.js';
import { branchToday, monthValue } from './period.js';

const MONTH_PATTERN = /^(\d{4})-(\d{2})$/;

/** `'2026-11'` → `{ year: 2026, month: 11 }`; anything else (including '' and month 13) → `null`. */
export function parseMonthValue(value) {
  const match = MONTH_PATTERN.exec(String(value ?? ''));
  if (!match) return null;
  const month = Number(match[2]);
  return month >= 1 && month <= 12 ? { year: Number(match[1]), month } : null;
}

export function formatMonthValue(year, month) {
  return `${String(year).padStart(4, '0')}-${String(month).padStart(2, '0')}`;
}

// Months as one running number, so «next month» and «a year later» need no year-boundary code.
const ordinal = (value) => {
  const parsed = parseMonthValue(value);
  return parsed ? parsed.year * 12 + parsed.month - 1 : null;
};
const fromOrdinal = (index) => formatMonthValue(Math.floor(index / 12), (index % 12) + 1);

const capitalize = (text, locale) => (text ? text.charAt(0).toLocaleUpperCase(locale) + text.slice(1) : text);

/**
 * The twelve month names, capitalised and standalone («Ноябрь»): `{ month }` alone gives the nominative form, while
 * the `{ month, year }` combination would be genitive and carry «г.» in Russian.
 */
export function monthNames(locale = getLocale()) {
  const format = new Intl.DateTimeFormat(locale, { month: 'long', timeZone: 'UTC' });
  return Array.from({ length: 12 }, (_, index) => capitalize(format.format(Date.UTC(2026, index, 1)), locale));
}

/** «Ноябрь 2026» for `'2026-11'`; `''` when the value is empty or not a month. */
export function monthLabel(value, locale = getLocale()) {
  const parsed = parseMonthValue(value);
  return parsed ? `${monthNames(locale)[parsed.month - 1]} ${parsed.year}` : '';
}

/** Whether `value` lies inside the `min` / `max` attributes (either may be empty). */
export function isMonthAllowed(value, min = '', max = '') {
  const index = ordinal(value);
  if (index === null) return false;
  const lower = ordinal(min);
  const upper = ordinal(max);
  return (lower === null || index >= lower) && (upper === null || index <= upper);
}

/** Whether the year grid for `year + step` holds at least one allowed month. */
export function canShowYear(year, step, min = '', max = '') {
  const target = year + step;
  return isMonthAllowed(formatMonthValue(target, 1), min, max)
    || isMonthAllowed(formatMonthValue(target, 12), min, max)
    || [min, max].some((bound) => parseMonthValue(bound)?.year === target);
}

/** The year a popover opens on: the selected month's, else the branch's current one. */
export function initialYear(value, current) {
  return (parseMonthValue(value) || parseMonthValue(current))?.year ?? new Date().getFullYear();
}

/** The 3×4 grid of a year: one cell per month with its state. `current` is the branch-local month. */
export function monthGrid({ year, selected = '', current = '', min = '', max = '', locale = getLocale() }) {
  return monthNames(locale).map((label, index) => {
    const value = formatMonthValue(year, index + 1);
    return {
      value,
      month: index + 1,
      label,
      selected: value === selected,
      current: value === current,
      disabled: !isMonthAllowed(value, min, max),
    };
  });
}

const KEY_STEPS = {
  ArrowLeft: -1,
  ArrowRight: 1,
  ArrowUp: -3,
  ArrowDown: 3,
  PageUp: -12,
  PageDown: 12,
};

/**
 * Where a navigation key moves the focused month: arrows by one month / one row (3), PageUp / PageDown by a year, Home /
 * End to January / December of the focused year. `null` when the key is not a navigation key or the target month is
 * outside `min` / `max` (Home / End then fall back to the nearest allowed month of that year, if there is one).
 */
export function navigateMonth(value, key, { min = '', max = '' } = {}) {
  const current = parseMonthValue(value);
  if (!current) return null;
  let target;
  if (key === 'Home') target = formatMonthValue(current.year, 1);
  else if (key === 'End') target = formatMonthValue(current.year, 12);
  else if (key in KEY_STEPS) target = fromOrdinal(ordinal(value) + KEY_STEPS[key]);
  else return null;
  if (isMonthAllowed(target, min, max)) return target;
  if (key !== 'Home' && key !== 'End') return null;
  const months = Array.from({ length: 12 }, (_, index) => formatMonthValue(current.year, index + 1));
  const allowed = months.filter((month) => isMonthAllowed(month, min, max));
  if (!allowed.length) return null;
  return key === 'Home' ? allowed[0] : allowed[allowed.length - 1];
}

/** The same month number in another year, moved into `min` / `max` when it falls outside them. */
export function shiftYearFocus(value, step, { min = '', max = '' } = {}) {
  const parsed = parseMonthValue(value);
  if (!parsed) return null;
  const moved = formatMonthValue(parsed.year + step, parsed.month);
  if (isMonthAllowed(moved, min, max)) return moved;
  const lower = ordinal(min);
  const upper = ordinal(max);
  const index = ordinal(moved);
  if (lower !== null && index < lower) return fromOrdinal(lower);
  if (upper !== null && index > upper) return fromOrdinal(upper);
  return null;
}

// ---------------------------------------------------------------------------------------------------------------------
// DOM

const NATIVE_VALUE = typeof HTMLInputElement === 'undefined'
  ? null
  : Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
const CALENDAR_ICON = '<svg class="month-picker__icon" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" '
  + 'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
  + '<rect x="3.5" y="5" width="17" height="15.5" rx="2.5"/><path d="M8 3v4M16 3v4M3.5 10h17"/></svg>';

let counter = 0;
let openPicker = null;

/** Whether a node sits inside a month picker: global keyboard shortcuts must leave its keys alone. */
export function insideMonthPicker(node) {
  return node instanceof Element && Boolean(node.closest('.month-picker'));
}

/**
 * Replace the visible part of an `input[type=month]` with a trigger and a popover. Idempotent. The input keeps
 * working as before: a pick sets its value and fires `input` and `change` once; direct `.value` writes by the
 * page code repaint the trigger.
 */
export function mountMonthPicker(input) {
  if (!input || input.dataset.monthPicker === 'mounted') return null;
  input.dataset.monthPicker = 'mounted';

  const labelText = input.closest('label')?.querySelector(':scope > span');
  if (labelText && !labelText.id) labelText.id = `month-picker-label-${counter += 1}`;
  const id = `month-picker-${counter += 1}`;

  const root = document.createElement('span');
  root.className = 'month-picker';
  const trigger = document.createElement('button');
  trigger.type = 'button';
  trigger.className = 'month-picker__trigger';
  trigger.id = `${id}-trigger`;
  trigger.setAttribute('aria-haspopup', 'dialog');
  trigger.setAttribute('aria-expanded', 'false');
  trigger.setAttribute('aria-controls', `${id}-menu`);
  trigger.innerHTML = `<span class="month-picker__value" id="${id}-value"></span>${CALENDAR_ICON}`;
  const valueEl = trigger.firstElementChild;
  if (labelText) trigger.setAttribute('aria-labelledby', `${labelText.id} ${valueEl.id}`);

  const menu = document.createElement('div');
  menu.className = 'month-picker__menu';
  menu.id = `${id}-menu`;
  menu.setAttribute('role', 'dialog');
  menu.hidden = true;
  // A click on the popover's own padding would otherwise reach the surrounding <label> and be forwarded to the input.
  menu.addEventListener('click', (event) => event.preventDefault());
  root.append(trigger, menu);

  input.classList.add('month-picker__native');
  input.tabIndex = -1;
  input.setAttribute('aria-hidden', 'true');
  input.after(root);
  // A click on the label text focuses its input; send that focus to the visible control.
  input.addEventListener('focus', () => trigger.focus());

  const readValue = () => NATIVE_VALUE.get.call(input);
  const bounds = () => ({ min: input.min || '', max: input.max || '' });
  let viewYear = initialYear(readValue(), monthValue(branchToday()));
  let focusValue = '';

  function render() {
    const value = readValue();
    const label = monthLabel(value);
    valueEl.textContent = label || t('dash.monthPickerPlaceholder');
    trigger.classList.toggle('is-empty', !label);
    trigger.disabled = input.disabled;
    if (input.title) trigger.title = input.title;
    else trigger.removeAttribute('title');
  }

  // Page code assigns `input.value` directly in about a dozen places and the property fires no event, so the
  // instance's own `value` wraps the native accessor and repaints the trigger after every write.
  Object.defineProperty(input, 'value', {
    configurable: true,
    enumerable: true,
    get() {
      return NATIVE_VALUE.get.call(this);
    },
    set(next) {
      NATIVE_VALUE.set.call(this, next);
      render();
      if (!menu.hidden) paint();
    },
  });
  new MutationObserver(render).observe(input, { attributes: true, attributeFilter: ['disabled', 'title'] });

  function paint({ focus = false, focusStep = 0 } = {}) {
    const selected = parseMonthValue(readValue()) ? readValue() : '';
    const limits = bounds();
    const cells = monthGrid({ year: viewYear, selected, current: monthValue(branchToday()), ...limits });
    if (!focusValue || parseMonthValue(focusValue)?.year !== viewYear) {
      focusValue = (cells.find((cell) => cell.selected && !cell.disabled)
        || cells.find((cell) => cell.current && !cell.disabled)
        || cells.find((cell) => !cell.disabled))?.value || '';
    }
    menu.setAttribute('aria-label', labelText?.textContent?.trim() || t('dash.month'));
    menu.replaceChildren();
    const head = document.createElement('div');
    head.className = 'month-picker__head';
    const yearButton = (step, text, label) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'month-picker__year-step';
      button.textContent = text;
      button.title = label;
      button.setAttribute('aria-label', label);
      button.disabled = !canShowYear(viewYear, step, limits.min, limits.max);
      button.dataset.step = String(step);
      button.addEventListener('click', () => {
        viewYear += step;
        focusValue = shiftYearFocus(focusValue || formatMonthValue(viewYear - step, 1), step, limits) || '';
        paint({ focusStep: step });
      });
      return button;
    };
    const yearLabel = document.createElement('span');
    yearLabel.className = 'month-picker__year';
    yearLabel.setAttribute('aria-live', 'polite');
    yearLabel.textContent = String(viewYear);
    head.append(
      yearButton(-1, '‹', t('dash.monthPickerPrevYear')),
      yearLabel,
      yearButton(1, '›', t('dash.monthPickerNextYear')),
    );
    const grid = document.createElement('div');
    grid.className = 'month-picker__grid';
    grid.setAttribute('role', 'group');
    grid.setAttribute('aria-label', String(viewYear));
    cells.forEach((cell) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'month-picker__month';
      button.dataset.month = cell.value;
      button.textContent = cell.label;
      button.disabled = cell.disabled;
      button.tabIndex = cell.value === focusValue ? 0 : -1;
      button.setAttribute('aria-pressed', String(cell.selected));
      if (cell.selected) button.classList.add('is-selected');
      if (cell.current) {
        button.classList.add('is-current');
        button.setAttribute('aria-current', 'date');
      }
      button.addEventListener('click', () => choose(cell.value));
      grid.append(button);
    });
    menu.append(head, grid);
    if (focus) grid.querySelector('[tabindex="0"]')?.focus();
    // The step button was just rebuilt; without this a keyboard user's focus falls to <body>, outside the popover.
    if (focusStep) {
      const again = head.querySelector(`[data-step="${focusStep}"]:not(:disabled)`);
      (again || grid.querySelector('[tabindex="0"]'))?.focus();
    }
  }

  function choose(value) {
    const changed = value !== readValue();
    if (changed) {
      NATIVE_VALUE.set.call(input, value);
      render();
    }
    close({ restoreFocus: true });
    if (!changed) return;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function onDocumentPointerDown(event) {
    if (!root.contains(event.target)) close();
  }

  function open() {
    if (!menu.hidden || trigger.disabled) return;
    openPicker?.close();
    viewYear = initialYear(readValue(), monthValue(branchToday()));
    focusValue = '';
    menu.hidden = false;
    trigger.setAttribute('aria-expanded', 'true');
    root.dataset.open = 'true';
    paint({ focus: true });
    document.addEventListener('pointerdown', onDocumentPointerDown, true);
    openPicker = { close };
  }

  function close({ restoreFocus = false } = {}) {
    if (menu.hidden) return;
    menu.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
    delete root.dataset.open;
    document.removeEventListener('pointerdown', onDocumentPointerDown, true);
    if (openPicker?.close === close) openPicker = null;
    if (restoreFocus) trigger.focus();
  }

  trigger.addEventListener('click', () => (menu.hidden ? open() : close()));
  trigger.addEventListener('keydown', (event) => {
    if (event.key !== 'ArrowDown' || event.altKey || event.ctrlKey || event.metaKey) return;
    event.preventDefault();
    open();
  });

  menu.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      close({ restoreFocus: true });
      return;
    }
    if (event.key === 'Tab') {
      // Tab walks the year buttons and the focused month; leaving either end closes the popover. Focus goes back to
      // the trigger first, so Tab continues from the field instead of from a vanished popover.
      const stops = [...menu.querySelectorAll('button')].filter((button) => !button.disabled && button.tabIndex >= 0);
      if (!stops.length || event.target === stops[event.shiftKey ? 0 : stops.length - 1]) close({ restoreFocus: true });
      return;
    }
    const cell = event.target.closest?.('.month-picker__month');
    if (!cell || event.ctrlKey || event.metaKey || event.altKey) return;
    // Enter and Space are the button's own click.
    const target = navigateMonth(cell.dataset.month, event.key, bounds());
    if (!KEY_STEPS[event.key] && event.key !== 'Home' && event.key !== 'End') return;
    event.preventDefault();
    if (!target) return;
    focusValue = target;
    viewYear = parseMonthValue(target).year;
    paint({ focus: true });
  });

  render();
  return { root, trigger, open, close };
}
