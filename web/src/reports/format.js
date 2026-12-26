import { reportFilterVisibility } from './filters.js';
import { intlLocale, t } from '../i18n.js';

export function formatMoney(value) {
  if (value === null || value === undefined || value === '') return '—';
  return `${Math.round(Number(value || 0)).toLocaleString(intlLocale())} ₽`;
}

// Kopecks matter where a person types the amount in; formatMoney's whole roubles suit totals.
export function formatMoneyExact(value) {
  if (value === null || value === undefined || value === '') return '—';
  return `${Number(value || 0).toLocaleString(intlLocale(), { minimumFractionDigits: 0, maximumFractionDigits: 2 })} ₽`;
}

export function formatNumber(value) {
  if (value === null || value === undefined || value === '') return '—';
  return Number(value || 0).toLocaleString(intlLocale());
}

export function formatDecimal(value) {
  if (value === null || value === undefined || value === '') return '—';
  return Number(value || 0).toLocaleString(intlLocale(), { maximumFractionDigits: 2 });
}

export function formatPercent(value) {
  if (value === null || value === undefined || value === '') return '—';
  return `${Number(value || 0).toLocaleString(intlLocale(), { maximumFractionDigits: 1 })}%`;
}

export function formatDate(value) {
  if (!value) return '—';
  const text = String(value);
  const match = text.match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (!match) return text;
  return new Intl.DateTimeFormat(intlLocale()).format(new Date(`${match[1]}-${match[2]}-${match[3]}T00:00:00`));
}

export function formatValue(value, format = 'text') {
  if (format === 'money') return formatMoney(value);
  if (format === 'number') return formatNumber(value);
  if (format === 'decimal') return formatDecimal(value);
  if (format === 'percent') return formatPercent(value);
  if (format === 'date') return formatDate(value);
  return value === null || value === undefined || value === '' ? '—' : String(value);
}

// Digits each metric format shows for a change. A change that rounds to zero must read as plain "0",
// neither "-0" (negative zero survives toLocaleString) nor "+0", and must carry no up/down colour.
const DELTA_DIGITS = { money: 0, number: 3, decimal: 2, percent: 1 };

function roundedTo(value, digits) {
  return Number(Number(value).toFixed(digits)) + 0;
}

export function deltaDigits(format) {
  return DELTA_DIGITS[format] ?? DELTA_DIGITS.number;
}

/**
 * CSS tone of a change; with `digits` the change is judged as displayed, so a rounded-away change has none.
 * `lowerIsBetter` swaps the tones for metrics where an increase is bad (no-shows, churn).
 */
export function deltaClass(value, digits = null, lowerIsBetter = false) {
  if (value === null || value === undefined) return '';
  const shown = digits === null ? value : roundedTo(value, digits);
  if (shown === 0) return '';
  return (shown > 0) !== lowerIsBetter ? 'up' : 'down';
}

function signed(value, digits) {
  return roundedTo(value, digits) > 0 ? '+' : '';
}

/** Percentage change as a sentence for an Overview card ("+5% к прошлому периоду"). */
export function formatPct(value) {
  if (value === null || value === undefined) return t('dash.noBase');
  const shown = roundedTo(value, 3);
  return t('dash.changeVsPrevious', { value: `${signed(shown, 3)}${shown.toLocaleString(intlLocale())}%` });
}

/** Percentage change on its own, for table cells; a missing base is a dash, not a made-up number. */
export function formatDeltaPct(value) {
  if (value === null || value === undefined) return '—';
  const shown = roundedTo(value, 1);
  return `${signed(shown, 1)}${shown.toLocaleString(intlLocale(), { maximumFractionDigits: 1 })}%`;
}

/** Signed difference in the metric's own unit; a difference of two shares is in percentage points. */
export function formatSignedValue(value, format = 'number') {
  if (value === null || value === undefined || value === '') return '—';
  const digits = deltaDigits(format);
  const shown = roundedTo(value, digits);
  const unit = format === 'percent'
    ? `${shown.toLocaleString(intlLocale(), { maximumFractionDigits: 1 })} ${t('reports.percentagePoints')}`
    : formatValue(shown, format);
  return `${signed(shown, digits)}${unit}`;
}

const GRANULARITY_KEYS = new Set(['day', 'week', 'month']);

const BUCKET_START = /^\d{4}-\d{2}-\d{2}$/;

/**
 * A period bucket as a reader names it. The server keys a bucket by its first day whatever its size, so the bare
 * key reads as one day even when it stands for a week or a month. Anything that is not such a key passes through.
 */
export function bucketLabel(key, granularity, monthStyle = 'long') {
  const text = String(key ?? '');
  if (!BUCKET_START.test(text)) return text;
  if (granularity === 'week') return t('reports.weekFrom', { date: formatDate(text) });
  if (granularity !== 'month') return formatDate(text);
  const parts = new Intl.DateTimeFormat(intlLocale(), { month: 'long', year: 'numeric', timeZone: 'UTC' })
    .formatToParts(new Date(`${text}T00:00:00Z`));
  const part = (type) => parts.find((item) => item.type === type)?.value || '';
  // Three letters, as the reports that name their months on the server do («сен 2026»).
  const month = monthStyle === 'short' ? part('month').slice(0, 3) : part('month');
  return `${month} ${part('year')}`;
}

/** A period as the page spells it everywhere: the subtitle, the comparison table, a chart legend. */
export function periodRange(period) {
  return period ? `${formatDate(period.start)} – ${formatDate(period.end)}` : '';
}

/**
 * Subtitle of an open report: its period, the bucket size when the report offers that choice, and the period it is
 * compared with. Deltas in tables and a table's snapshot have no other line that says what they are measured against.
 */
export function periodSubtitle(data, meta) {
  const period = data?.period;
  if (!period) return '';
  const parts = [periodRange(period)];
  if (reportFilterVisibility(meta?.filters).granularity && GRANULARITY_KEYS.has(period.granularity)) {
    parts.push(t(`dash.${period.granularity}`));
  }
  const compared = periodRange(data.comparison?.period);
  if (compared) parts.push(t('reports.comparedWith', { range: compared }));
  return parts.join(' · ');
}
