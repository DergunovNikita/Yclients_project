// Calendar-day helpers. Every value here stays on the calendar day the user sees:
// toISOString() would move the window a day back for any timezone ahead of UTC.
import { BRANCH_TIME_ZONE } from './timestamps.js';

export function inputDateValue(date) {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

export function formatMonthValue(year, month) {
  return `${String(year).padStart(4, '0')}-${String(month).padStart(2, '0')}`;
}

export function monthValue(date) {
  return formatMonthValue(date.getFullYear(), date.getMonth() + 1);
}

/**
 * The branch's calendar day as a local-midnight Date, so every helper here can keep reading it
 * with the plain getters.
 *
 * "Today" is the branch's day, like everywhere else in the product: the viewer's own clock puts
 * a visitor in another timezone a day off around midnight. Read it per use; a tab left open
 * across midnight must not keep offering yesterday.
 */
export function branchToday(now = new Date()) {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat('en-CA', {
      timeZone: BRANCH_TIME_ZONE,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).formatToParts(now).map((part) => [part.type, part.value]),
  );
  return new Date(Number(parts.year), Number(parts.month) - 1, Number(parts.day));
}

export function defaultReportDates(today = branchToday()) {
  return {
    start: inputDateValue(new Date(today.getFullYear(), today.getMonth(), 1)),
    end: inputDateValue(today),
  };
}

/** Window an Overview preset button stands for, as local-midnight Dates; an unknown preset is the one day. */
export function overviewPresetRange(preset, today = branchToday()) {
  const end = today;
  const start = new Date(end);
  if (preset === 'week') {
    const day = start.getDay() || 7;
    start.setDate(start.getDate() - day + 1);
  } else if (preset === 'month') {
    start.setDate(1);
  } else if (preset === 'quarter') {
    start.setMonth(Math.floor(start.getMonth() / 3) * 3, 1);
  } else if (preset === 'year') {
    start.setMonth(0, 1);
  }
  return { start, end };
}

/** The `YYYY-MM` before `month` (the month before today when it is empty). */
export function previousMonthValue(month, today = branchToday()) {
  const [year, monthNumber] = String(month || monthValue(today)).split('-').map(Number);
  return monthValue(new Date(year, monthNumber - 2, 1));
}

/**
 * Window a picked month stands for: its 1st through its last day.
 *
 * A month still running ends at today instead: the days ahead hold no facts, so asking
 * for them would put a part-month of data against a whole month of plan, and every
 * average would be divided by days that never happened.
 */
export function monthRange(value, today = branchToday()) {
  const match = /^(\d{4})-(\d{2})$/.exec(String(value ?? ''));
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  if (month < 1 || month > 12) return null;
  const running = today.getFullYear() === year && today.getMonth() === month - 1;
  return {
    start: inputDateValue(new Date(year, month - 1, 1)),
    end: inputDateValue(running ? today : new Date(year, month, 0)),
  };
}

/** The window a dashboard filter holds: typed dates, a single day, or a picked month ('' bounds while it is half typed). */
export function filterPeriod(filter, today = branchToday()) {
  if (filter.start && filter.end) return { start: filter.start.value, end: filter.end.value };
  if (filter.day) return { start: filter.day.value, end: filter.day.value };
  return monthRange(filter.month?.value, today) || { start: '', end: '' };
}

/**
 * The month a window was picked as, or '' for any other window.
 *
 * Only ever used to show the picker back what it asked for. Which preset a window
 * carries is never guessed from its dates — see previous_period() on the backend and
 * the note on nextComparePeriod: a hand-typed window keeps the day-stepped baseline its
 * compare field shows, and inferring a month here would render one delta beside a
 * compare window describing another.
 */
export function monthOfRange(startValue, endValue, today = branchToday()) {
  const match = /^(\d{4})-(\d{2})-01$/.exec(String(startValue ?? ''));
  if (!match) return '';
  const month = `${match[1]}-${match[2]}`;
  const range = monthRange(month, today);
  return range && range.end === endValue ? month : '';
}

/**
 * Whether the compare inputs may follow a new period.
 *
 * They follow while they still hold the window that was filled in for them. A window
 * the user typed, cleared, or brought along in a link is theirs: `ours: false` settles
 * it outright, and an unrecognised window settles it for the caller to remember.
 */
export function shouldAdoptComparePeriod({ compareStart, compareEnd, autoPeriod, ours = true }) {
  if (!ours) return false;
  if (!autoPeriod) return !compareStart && !compareEnd;
  return compareStart === autoPeriod.start && compareEnd === autoPeriod.end;
}

/**
 * Compare-window state a freshly loaded link starts from.
 *
 * A window equal to the default for that period is one an earlier filter change wrote
 * into the URL, so it keeps following the period. Anything else is the sender's own
 * choice — a year-over-year window typed by hand must survive reload and back/forward.
 */
export function comparePeriodOnLoad({ start, end, compareStart, compareEnd }) {
  if (!compareStart || !compareEnd) return { autoPeriod: null, ours: true };
  const fallback = defaultComparePeriod(start, end);
  const isDefault = Boolean(fallback)
    && fallback.start === compareStart
    && fallback.end === compareEnd;
  return isDefault
    ? { autoPeriod: { start: compareStart, end: compareEnd }, ours: true }
    : { autoPeriod: null, ours: false };
}

/**
 * Compare-window state after the period changed, and the window to show.
 *
 * A null window means leave the inputs as they are.
 */
export function nextComparePeriod(state, { start, end, compareStart, compareEnd }) {
  const candidate = defaultComparePeriod(start, end);
  if (!candidate) return { ...state, window: null };
  if (!shouldAdoptComparePeriod({
    compareStart,
    compareEnd,
    autoPeriod: state.autoPeriod,
    ours: state.ours,
  })) {
    return { autoPeriod: state.autoPeriod, ours: false, window: null };
  }
  return { autoPeriod: candidate, ours: true, window: candidate };
}

/** Window of the same length immediately before the given period. */
export function defaultComparePeriod(startValue, endValue) {
  if (!startValue || !endValue) return null;
  const start = new Date(`${startValue}T00:00:00`);
  const end = new Date(`${endValue}T00:00:00`);
  if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime()) || end < start) return null;
  const span = Math.round((end - start) / 86400000);
  const compareEnd = new Date(start);
  compareEnd.setDate(compareEnd.getDate() - 1);
  const compareStart = new Date(compareEnd);
  compareStart.setDate(compareStart.getDate() - span);
  return { start: inputDateValue(compareStart), end: inputDateValue(compareEnd) };
}

const MIN_PERIOD_DAY = '2000-01-01';
const MAX_PERIOD_DAY = '2099-12-31';

function parseDay(value) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(String(value ?? ''))) return null;
  const date = new Date(`${value}T00:00:00`);
  if (Number.isNaN(date.getTime()) || inputDateValue(date) !== value) return null;
  return date;
}

function addDays(date, days) {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate() + days);
}

function withinSupportedDays(start, end) {
  return start >= MIN_PERIOD_DAY && end <= MAX_PERIOD_DAY;
}

/** Whether `value` is a real calendar day (`YYYY-MM-DD`) inside the range the server serves. */
export function isSupportedDay(value) {
  return parseDay(value) !== null && withinSupportedDays(value, value);
}

/** Compare modes whose window is the period moved a year back; they ride in the report link as `compare_mode`. */
export const YEAR_COMPARE_MODES = ['year', 'year_weekday'];

function yearBack(date) {
  const lastDay = new Date(date.getFullYear() - 1, date.getMonth() + 1, 0).getDate();
  return new Date(date.getFullYear() - 1, date.getMonth(), Math.min(date.getDate(), lastDay));
}

/**
 * The comparison window a year before the period, or null when there is none.
 *
 * `year` keeps the calendar dates, and a period of whole months (from a 1st to a last day) ends on the last day of that
 * month a year earlier: February 2025 is measured against all 29 days of February 2024. Any other period keeps both its
 * dates (29 February falls back to the 28th). `year_weekday` steps exactly 52 weeks, so weekdays line up. A window that would overlap the period
 * or leave the supported calendar is no window.
 */
export function yearAgoComparePeriod(startValue, endValue, mode) {
  const from = parseDay(startValue);
  const to = parseDay(endValue);
  if (!YEAR_COMPARE_MODES.includes(mode) || !from || !to || to < from) return null;
  if (!withinSupportedDays(startValue, endValue)) return null;
  let first;
  let last;
  if (mode === 'year_weekday') {
    first = addDays(from, -364);
    last = addDays(to, -364);
  } else {
    first = yearBack(from);
    const wholeMonths = from.getDate() === 1 && addDays(to, 1).getDate() === 1;
    last = wholeMonths ? new Date(to.getFullYear() - 1, to.getMonth() + 1, 0) : yearBack(to);
  }
  const shifted = { start: inputDateValue(first), end: inputDateValue(last) };
  if (shifted.end >= startValue || !withinSupportedDays(shifted.start, shifted.end)) return null;
  return shifted;
}

/**
 * The window one step before (-1) or after (+1) the given one, or null when there is none.
 *
 * The unit is the preset: today moves a day, week a Monday–Sunday week, month / quarter / year a
 * whole calendar unit; no preset (or an unknown one) moves the window by its own length.
 * A unit that is still running ends at today, and no step starts after today or leaves the
 * supported calendar. The caller keeps the preset: the comparison baseline follows it, so it is
 * never inferred from the new dates.
 */
export function shiftPeriod({ start, end, preset = '' }, step, today = branchToday()) {
  if (step !== -1 && step !== 1) return null;
  const from = parseDay(start);
  const to = parseDay(end);
  if (!from || !to || to < from || start < MIN_PERIOD_DAY || end > MAX_PERIOD_DAY) return null;
  const todayValue = inputDateValue(today);
  const clampToToday = (value) => (value > todayValue ? todayValue : value);

  let next;
  if (preset === 'today') {
    const target = step < 0 ? addDays(from, -1) : addDays(to, 1);
    next = { start: inputDateValue(target), end: inputDateValue(target) };
  } else if (preset === 'week') {
    const monday = addDays(from, 1 - (from.getDay() || 7) + 7 * step);
    next = { start: inputDateValue(monday), end: clampToToday(inputDateValue(addDays(monday, 6))) };
  } else if (preset === 'month' || preset === 'quarter' || preset === 'year') {
    const months = { month: 1, quarter: 3, year: 12 }[preset];
    const baseMonth = { month: from.getMonth(), quarter: Math.floor(from.getMonth() / 3) * 3, year: 0 }[preset];
    const first = new Date(from.getFullYear(), baseMonth + step * months, 1);
    const last = new Date(first.getFullYear(), first.getMonth() + months, 0);
    next = { start: inputDateValue(first), end: clampToToday(inputDateValue(last)) };
  } else {
    const length = Math.round((to - from) / 86400000) + 1;
    if (step < 0) {
      next = { start: inputDateValue(addDays(from, -length)), end: inputDateValue(addDays(from, -1)) };
    } else {
      const first = addDays(to, 1);
      next = { start: inputDateValue(first), end: clampToToday(inputDateValue(addDays(first, length - 1))) };
    }
  }
  if (next.start > todayValue || next.end < next.start || !withinSupportedDays(next.start, next.end)) return null;
  return next;
}

let labelIdCounter = 0;

/**
 * Put a ‹ › pair right after a period input. The input moves into a flex row, so the grid of the
 * toolbar around it keeps its column count. Buttons carry data-period-step (-1 / +1) for the
 * keyboard shortcut; the caller owns what a step does and which of them are enabled.
 */
export function mountPeriodStep(input, { prevLabel, nextLabel, onStep }) {
  // Inside a <label> the buttons would become part of the input's accessible name: name it by the label's own text.
  const labelText = input.closest('label')?.querySelector(':scope > span');
  if (labelText && !input.hasAttribute('aria-labelledby')) {
    if (!labelText.id) labelText.id = `period-step-label-${labelIdCounter += 1}`;
    input.setAttribute('aria-labelledby', labelText.id);
  }
  const row = document.createElement('span');
  row.className = 'period-step';
  input.before(row);
  row.append(input);
  const make = (step, text, label) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'period-step__button';
    button.dataset.periodStep = String(step);
    button.textContent = text;
    button.title = label;
    button.setAttribute('aria-label', label);
    button.addEventListener('click', () => onStep(step));
    return button;
  };
  const prev = make(-1, '‹', `${prevLabel} (←)`);
  const next = make(1, '›', `${nextLabel} (→)`);
  row.append(prev, next);
  return { prev, next };
}

/** The unit a period step moves by: the preset, else a calendar month while the month picker holds one, else ''. */
export function stepUnit(preset, monthPickerValue) {
  return preset || (monthPickerValue ? 'month' : '');
}

/**
 * One trailing timer: `schedule()` restarts the wait, `fn` runs once after `delay` ms without another call,
 * `cancel()` drops a pending run. Used so fast clicks or key taps on ‹ › cost a single reload (a held key steps once: auto-repeat is ignored).
 */
export function createTrailingTimer(fn, delay = 350) {
  let timer = null;
  return {
    schedule() {
      clearTimeout(timer);
      timer = setTimeout(() => {
        timer = null;
        fn();
      }, delay);
    },
    cancel() {
      clearTimeout(timer);
      timer = null;
    },
  };
}

// The view containers whose ‹ › buttons ←/→ press; any other view has no period to step.
export const PERIOD_STEP_SCOPES = {
  overview: '#overview-view',
  plan: '#plan-view',
  reports: '#reports-viewer.visible',
};

/**
 * Which way a keydown steps the period (-1, +1), or null when the key is not a step.
 * `state` is what the page measured about where the key landed: in a field (`inEditable`), in the
 * month picker, under an open dialog or modal, with the column menu open, or inside a box the browser
 * scrolls sideways on ←/→; any of them keeps the arrows for itself.
 */
export function periodStepForKey(event, state) {
  if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return null;
  if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return null;
  if (event.defaultPrevented || event.isComposing || event.repeat) return null;
  if (state.inEditable || state.inMonthPicker || state.modalOpen || state.columnMenuOpen || state.inScroller) return null;
  return event.key === 'ArrowLeft' ? -1 : 1;
}

/**
 * Whether `node` or an ancestor scrolls horizontally right now (overflow-x auto/scroll and content wider than the box).
 * ←/→ belong to such a box: the browser scrolls it even when focus is on the body after a click inside it.
 * `styleOf` is injectable so the check runs without a DOM.
 */
export function insideHorizontalScroller(node, styleOf = (el) => getComputedStyle(el)) {
  for (let el = node; el && el.nodeType === 1; el = el.parentElement) {
    const overflowX = styleOf(el).overflowX;
    if ((overflowX === 'auto' || overflowX === 'scroll') && el.scrollWidth > el.clientWidth + 1) return true;
  }
  return false;
}
