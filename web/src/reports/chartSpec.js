// The curated series colours are the `--chart-1` … `--chart-12` theme tokens (read by chartTheme.js); this
// module stays free of the DOM so Node tests can import it, and takes the palette as an argument.
export const SERIES_PALETTE_SIZE = 12;

// Past the palette there is nothing curated left to pick, so the hue simply keeps
// rotating. The palette is sized so year-over-year never gets there: it plots one
// series per year of history, which reaches twelve only in 2029.
const GENERATED_SATURATION = 62;
const GENERATED_LIGHTNESS = 38;
const GENERATED_LIGHTNESS_DARK = 62;

function seriesIndex(index) {
  return Number.isInteger(index) && index >= 0 ? index : 0;
}

function generatedHue(index) {
  return (index * 137) % 360;
}

/**
 * Colour of series `index`: the themed palette entry, then generated hues once it runs out.
 *
 * `palette` is the list of colours read from the theme tokens; without one (tests, no DOM) every colour is generated.
 */
export function chartSeriesColor(index, palette = [], dark = false) {
  const position = seriesIndex(index);
  if (position < palette.length && palette[position]) return palette[position];
  const lightness = dark ? GENERATED_LIGHTNESS_DARK : GENERATED_LIGHTNESS;
  return `hsl(${generatedHue(position)}, ${GENERATED_SATURATION}%, ${lightness}%)`;
}

/** The same colour, faded: how the comparison window is drawn next to the current one. */
export function mutedColor(color, alpha = 0.55) {
  if (color.startsWith('#')) return `${color}${Math.round(alpha * 255).toString(16).padStart(2, '0')}`;
  return color.replace(/^hsl\((.*)\)$/, `hsla($1, ${alpha})`);
}

export function shouldRenderReportDataLabel(raw) {
  return raw !== null && raw !== undefined && raw !== '' && Number.isFinite(Number(raw));
}

export function chartTooltipValue(parsed, indexAxis = 'x') {
  // Arc charts parse to a bare number.
  if (typeof parsed === 'number') return parsed;
  if (!parsed || typeof parsed !== 'object') return null;
  // On a category chart one axis carries the label index rather than the
  // measurement: vertical charts measure on y, horizontal bars on x. Reading the
  // wrong one reports the category position (2025 -> 8) as the value.
  if (indexAxis === 'y') return parsed.x;
  return parsed.y !== undefined ? parsed.y : parsed.x;
}

function hasDrawableSegment(data) {
  const values = data || [];
  return values.some((value, index) => (
    index > 0
    && shouldRenderReportDataLabel(value)
    && shouldRenderReportDataLabel(values[index - 1])
  ));
}

// Types charts.js actually registers. Chart.js no longer auto-registers everything (the
// bundle imports controllers explicitly), so a type outside this set throws
// `"x" is not a registered controller` in the browser — with no server-side signal, because
// the type is chosen in Python by report_payload.chart(). Falling back to 'bar' keeps a
// new backend chart type rendering something real instead of blanking the report; widen the
// set and the registration together when one is genuinely wanted.
const RENDERABLE_TYPES = new Set(['bar', 'line', 'doughnut', 'pie']);

/**
 * Chart type to actually render.
 *
 * A line needs two adjacent points to draw a segment. A period that collapses into a
 * single bucket, or a series whose months never touch, leaves bare markers that read as
 * a broken chart — those are shown as bars instead.
 */
export function chartRenderType(spec) {
  const requested = spec?.type || 'bar';
  const type = RENDERABLE_TYPES.has(requested) ? requested : 'bar';
  if (type !== 'line') return type;
  return (spec.datasets || []).some((dataset) => hasDrawableSegment(dataset.data))
    ? 'line'
    : 'bar';
}

// Labels collide along the axis once the points outrun the width, and on top of each
// other once the series stack up at the same point. The old guard watched only the
// first: it hid a month of daily values while still stacking 108 across nine years.
const MAX_LABELLED_POINTS = 31;
const MAX_LABELLED_VALUES = 62;

export function shouldRenderChartDataLabels({ type, pointCount = 0, datasetCount = 1 }) {
  if (type === 'doughnut' || type === 'pie') return true;
  const series = Math.max(datasetCount, 1);
  return pointCount <= MAX_LABELLED_POINTS && pointCount * series <= MAX_LABELLED_VALUES;
}

/**
 * Value format of the first series measuring on an axis.
 *
 * Never falls back across axes: the right-hand axis had no formatter at all, and the
 * money format of the series on the left is not the one its counts want.
 */
export function axisValueFormat(spec, axisId = 'y') {
  const datasets = spec?.datasets || [];
  const onAxis = datasets.find((dataset) => (dataset.axis || 'y') === axisId);
  return onAxis?.format || 'number';
}

function datasetsOnAxis(spec, axisId) {
  return (spec?.datasets || []).filter((dataset) => (dataset.axis || 'y') === axisId);
}

// Rounded shares of one column may add up to a hair over 100 (33.3 + 33.3 + 33.4 = 100.0,
// 33.4 + 33.4 + 33.3 = 100.1); that is rounding, not a value the axis should make room for.
const STACKED_ROUNDING_TOLERANCE = 1;

/**
 * Fixed upper bound of a stacked axis whose every series is a share, or undefined to auto-scale.
 *
 * Only a stack of shares is pinned: its columns are parts of one whole, so the axis ending at
 * 100 is what makes them comparable. A plain percent chart (ОПЗ %, growth) keeps auto-scaling —
 * pinning it would flatten a series that lives between 5 and 30 — and a column that passes the
 * ceiling unpins the axis rather than clip the very bar the reader came to see.
 */
export function axisMax(spec, axisId = 'y') {
  if (spec?.stacked !== true) return undefined;
  const onAxis = datasetsOnAxis(spec, axisId);
  if (!onAxis.length || !onAxis.every((dataset) => dataset.format === 'percent')) return undefined;
  const columnCount = Math.max(...onAxis.map((dataset) => (dataset.data || []).length));
  for (let index = 0; index < columnCount; index += 1) {
    const column = onAxis
      .map((dataset) => dataset.data?.[index])
      .filter((value) => shouldRenderReportDataLabel(value))
      .map(Number);
    const height = column.filter((value) => value > 0).reduce((sum, value) => sum + value, 0);
    if (height > 100 + STACKED_ROUNDING_TOLERANCE) return undefined;
  }
  return 100;
}

/**
 * Name shown in front of a tooltip value.
 *
 * An arc chart has one dataset and one segment per label, so the dataset's name would be
 * the same on every segment ("Доля: 40%") and say nothing about which one is hovered.
 */
export function tooltipSeriesLabel(spec, type, { datasetIndex = 0, dataIndex = 0 } = {}) {
  const dataset = spec?.datasets?.[datasetIndex] || {};
  if (type === 'doughnut' || type === 'pie') return spec?.labels?.[dataIndex] ?? dataset.label;
  return dataset.label;
}

export const COMPARE_DASH = [6, 4];

/**
 * Adds the comparison window's series to a chart spec, one dashed series per current series.
 *
 * Time charts align by position (the windows have different dates), category charts by label.
 * Arcs and stacks are left alone: a second ring or a second stack would not read as a comparison.
 * Added series carry `compare: true` and the `colorIndex` of the series they shadow.
 */
export function withComparisonDatasets(spec, comparisonChart, compareLabel = '') {
  if (!spec || !comparisonChart || spec.stacked === true) return spec;
  if (spec.type === 'doughnut' || spec.type === 'pie') return spec;
  const previous = comparisonChart.datasets || [];
  if (!previous.length) return spec;
  const labels = spec.labels || [];
  const byTime = spec.x_kind === 'time';
  const previousLabels = comparisonChart.labels || [];
  const labelIndex = new Map(previousLabels.map((label, index) => [String(label), index]));
  const align = (data) => labels.map((label, index) => {
    const source = byTime ? index : labelIndex.get(String(label));
    const value = source === undefined ? null : data?.[source];
    return value === undefined ? null : value;
  });
  const shadows = (spec.datasets || []).flatMap((dataset, index) => {
    const match = previous.find((item) => item.label === dataset.label) || (
      previous.length === (spec.datasets || []).length ? previous[index] : null
    );
    if (!match) return [];
    return [{
      ...dataset,
      label: `${dataset.label} (${compareLabel})`,
      data: align(match.data),
      compare: true,
      colorIndex: index,
    }];
  });
  return shadows.length ? { ...spec, datasets: [...spec.datasets, ...shadows] } : spec;
}

function isChartNumber(value) {
  return value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value));
}

/**
 * Why a chart has nothing to draw, or null when it has something.
 *
 * 'noData': no labels or no numeric value at all; 'allZero': numbers exist but every one is 0.
 * Comparison series count like any other: a zero current window next to a real previous one is a chart worth drawing.
 */
export function chartEmptyState(labels, datasets) {
  if (!(labels || []).length) return 'noData';
  const values = (datasets || []).flatMap((dataset) => dataset?.data || []).filter(isChartNumber);
  if (!values.length) return 'noData';
  return values.every((value) => Number(value) === 0) ? 'allZero' : null;
}
