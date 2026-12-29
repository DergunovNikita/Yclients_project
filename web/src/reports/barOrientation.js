// Which way the bars of a report chart run, and what sideways bars need from the page.
//
// A narrow canvas keeps tick labels flat and skips the ones that collide (chartResponsive.js). That is right for
// dates and wrong for names: a chart of twelve barbers was left with one name under twelve bars. Turned sideways,
// every bar keeps its name on its own row.
import { NARROW_CHART_WIDTH } from '../chartResponsive.js';

// Width of one glyph of the 12px tick font, rounded up (Cyrillic runs wider than Latin), and the gap Chart.js
// keeps between two ticks before it skips one.
const GLYPH_PX = 7;
const TICK_GAP_PX = 12;
// What the value axis takes from the row of labels under upright bars.
const VALUE_AXIS_PX = 48;
// «Пн», «10:00», «5»: marks of an ordered scale. Skipping every other one loses nothing, so such bars stay upright.
const SCALE_MARK_CHARS = 5;
// Share of the canvas the names beside sideways bars may take; the bars get the rest. Chart.js gives a side
// axis half of the width at most and clips what is longer, so the share stays under that.
const LABEL_SHARE = 0.42;
const MIN_LINE_CHARS = 8;
const LABEL_LINES = 2;
const LINE_PX = 15;
const BAR_PX = 14;
const ROW_GAP_PX = 10;
// Value axis, legend and paddings around the rows.
const CHROME_PX = 84;

/**
 * Whether the bars of `spec` run sideways on a canvas `width` CSS pixels wide.
 *
 * Only bars of named things on a narrow canvas whose names do not fit in one row. Periods, ordered scales
 * (weekdays, hours), two-axis charts and anything on a wide canvas stay upright.
 */
export function barsRunSideways(spec, type, width) {
  if (type !== 'bar' || !spec || spec.x_kind === 'time') return false;
  if (!(width > 0) || width >= NARROW_CHART_WIDTH) return false;
  if ((spec.datasets || []).some((dataset) => dataset.axis === 'y1')) return false;
  const labels = (spec.labels || []).map(String);
  if (labels.every((label) => label.length <= SCALE_MARK_CHARS)) return false;
  const row = labels.reduce((sum, label) => sum + label.length * GLYPH_PX + TICK_GAP_PX, 0);
  return row > width - VALUE_AXIS_PX;
}

/**
 * A name beside a sideways bar: one string, or two lines when it is longer than its column. `width` is what the
 * chart has for names and bars together.
 *
 * Chart.js sizes the label column by its longest label, so one long service title would leave the bars no room.
 * What does not fit in two lines ends with an ellipsis; the tooltip still carries the whole name.
 */
export function sidewaysLabelLines(label, width) {
  const text = String(label ?? '');
  const perLine = Math.max(MIN_LINE_CHARS, Math.floor((width * LABEL_SHARE) / GLYPH_PX));
  if (text.length <= perLine) return text;
  const lines = [''];
  text.split(/\s+/).forEach((word) => {
    const current = lines[lines.length - 1];
    const joined = current ? `${current} ${word}` : word;
    if (joined.length <= perLine || !current) lines[lines.length - 1] = joined;
    else lines.push(word);
  });
  const kept = lines.slice(0, LABEL_LINES);
  const cut = lines.length > LABEL_LINES;
  return kept.map((line, index) => {
    const last = index === kept.length - 1;
    if (line.length <= perLine && !(last && cut)) return line;
    return `${line.slice(0, perLine - 1).trimEnd()}…`;
  });
}

/** Height sideways bars need so that every row has room for its bars and a two-line name. */
export function sidewaysChartHeight(spec) {
  const rows = (spec?.labels || []).length;
  const bars = spec?.stacked === true ? 1 : Math.max((spec?.datasets || []).length, 1);
  const row = Math.max(LABEL_LINES * LINE_PX, bars * BAR_PX) + ROW_GAP_PX;
  return rows * row + CHROME_PX;
}
