import {
  ArcElement,
  BarController,
  BarElement,
  CategoryScale,
  Chart,
  DoughnutController,
  Legend,
  LinearScale,
  LineController,
  LineElement,
  PieController,
  PointElement,
  Tooltip,
} from 'chart.js';

import { barsRunSideways, sidewaysChartHeight, sidewaysLabelLines } from './barOrientation.js';
import { formatValue } from './format.js';
import {
  COMPARE_DASH,
  axisMax,
  axisValueFormat,
  chartEmptyState,
  chartRenderType,
  chartTooltipValue,
  mutedColor,
  shouldRenderChartDataLabels,
  shouldRenderReportDataLabel,
  tooltipSeriesLabel,
  withComparisonDatasets,
} from './chartSpec.js';
import { chartColor, onChartThemeChange, seriesColor } from '../chartTheme.js';
import { setChartEmptyState } from '../chartEmpty.js';
import { withOpenBuckets } from './openBuckets.js';
import { t } from '../i18n.js';
// Side-effect only: registers the global responsive tick/legend plugin (Chart.js dedupes
// the module, so main.js importing it too does not register it twice) — see that file for
// why it has to be a plugin rather than options set here.
import '../chartResponsive.js';

const DATA_LABEL_GAP = 6;
// Rough width of one glyph of the 11px data-label font.
const DATA_LABEL_GLYPH_PX = 6.5;

function dataLabelText(value, format) {
  return formatValue(value, format || 'number').replace(' ₽', '');
}

/** Room the values of sideways bars need to the right of the longest bar, or they are painted off the canvas. */
function sidewaysValueRoom(spec) {
  const longest = (spec.datasets || []).reduce((most, dataset) => (dataset.data || []).reduce(
    (width, value) => (shouldRenderReportDataLabel(value)
      ? Math.max(width, dataLabelText(Number(value), dataset.format).length)
      : width),
    most,
  ), 0);
  return Math.ceil(longest * DATA_LABEL_GLYPH_PX) + DATA_LABEL_GAP * 2;
}

/** Width the chart will be laid out in: the box around the canvas (an unstyled canvas reports its default 300). */
function chartBoxWidth(canvas) {
  return canvas.parentElement?.clientWidth || canvas.clientWidth || 0;
}

/** Sideways bars get a row per name, so their box grows past the stylesheet's height; anything else gives it back. */
function sizeChartBox(canvas, height) {
  const box = canvas.parentElement;
  if (!box?.style) return;
  box.style.height = '';
  if (height && height > box.clientHeight) box.style.height = `${height}px`;
}

const dataLabelsPlugin = {
  id: 'reportDataLabels',
  afterDatasetsDraw(chart) {
    const options = chart.options.plugins?.reportDataLabels;
    if (!options?.display) return;

    if (!shouldRenderChartDataLabels({
      type: chart.config.type,
      pointCount: chart.data.labels?.length || 0,
      datasetCount: (chart.data.datasets || [])
        .filter((_, index) => chart.isDatasetVisible(index)).length,
    })) return;

    const { ctx } = chart;
    ctx.save();
    ctx.font = '600 11px Inter, ui-sans-serif, system-ui, sans-serif';
    // A sideways bar ends on the right, so its value goes after the end, not above it. In a sideways stack the
    // next segment starts there, and the value would read as that segment's: it goes inside its own.
    const sideways = chart.options.indexAxis === 'y';
    const insideSegment = sideways && chart.options.scales?.x?.stacked === true;
    // The label colour is picked against the page; on a series fill it all but disappears. The surface colour is
    // the one each theme's series colours are picked to stand out from.
    ctx.fillStyle = chartColor(insideSegment ? 'surface' : 'chart-label');
    ctx.textAlign = sideways && !insideSegment ? 'left' : 'center';

    chart.data.datasets.forEach((dataset, datasetIndex) => {
      const meta = chart.getDatasetMeta(datasetIndex);
      if (meta.hidden || dataset.reportCompare) return;

      meta.data.forEach((element, index) => {
        const raw = dataset.data?.[index];
        if (!shouldRenderReportDataLabel(raw)) return;
        const numericValue = Number(raw);

        const position = element.tooltipPosition();
        const isArcChart = chart.config.type === 'doughnut' || chart.config.type === 'pie';
        const centred = isArcChart || sideways;
        const text = dataLabelText(numericValue, dataset.reportFormat);
        ctx.textBaseline = centred ? 'middle' : 'bottom';
        if (insideSegment) {
          const { x, base } = element.getProps(['x', 'base'], true);
          // A value wider than its segment would spill over the neighbours; the tooltip still has it.
          if (Math.abs(x - base) < ctx.measureText(text).width + DATA_LABEL_GAP) return;
          ctx.fillText(text, (x + base) / 2, position.y);
          return;
        }
        ctx.fillText(
          text,
          sideways ? position.x + DATA_LABEL_GAP : position.x,
          centred ? position.y : position.y - DATA_LABEL_GAP,
        );
      });
    });
    ctx.restore();
  },
};

// Report specs render as bar, line, or doughnut (report_payload.py's chart() calls) — see
// main.js for the smaller bar/line-only registration its own hand-built charts need. Pie is
// registered alongside doughnut: the arc-chart branches throughout this file and chartSpec.js
// already treat the two as interchangeable, and ArcElement is shared by both.
Chart.register(
  BarController,
  LineController,
  DoughnutController,
  PieController,
  BarElement,
  LineElement,
  PointElement,
  ArcElement,
  CategoryScale,
  LinearScale,
  Legend,
  Tooltip,
);
Chart.register(dataLabelsPlugin);
Chart.defaults.animation = false;
Chart.defaults.font.family = 'Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';

function compareStyle(colorIndex) {
  const color = seriesColor(colorIndex);
  return {
    borderColor: mutedColor(color),
    backgroundColor: mutedColor(color, 0.3),
    borderDash: COMPARE_DASH,
    pointRadius: 2,
    pointStyle: 'rectRot',
    borderWidth: 1.5,
  };
}

const RUNNING_DASH = [3, 3];

// The bucket today falls in is still filling. Its bar is pale with an outline and the line reaches it dashed
// with a hollow point, so a low last value reads as "not over yet" and not as a fall.
function runningBucketStyle(type, color, running) {
  if (type === 'bar') {
    // The outline keeps the pale bar in its series' colour: next to a comparison bar, pale too, it is the framed one.
    return {
      backgroundColor: (ctx) => (ctx.dataIndex === running ? mutedColor(color, 0.45) : color),
      borderColor: color,
      borderWidth: (ctx) => (ctx.dataIndex === running ? 2 : 0),
      reportSolidColor: color,
    };
  }
  return {
    segment: { borderDash: (ctx) => (ctx.p1DataIndex === running ? RUNNING_DASH : undefined) },
    pointBackgroundColor: (ctx) => (ctx.dataIndex === running ? chartColor('surface') : color),
  };
}

// Chart.js takes the legend swatch of a bar series from its first bar. When the running bucket comes first (a
// window of one month, today alone) that bar is the pale one, and the series would sit in the legend looking
// like the comparison next to it.
function solidLegendLabels(chart) {
  return Chart.defaults.plugins.legend.labels.generateLabels(chart).map((item) => {
    const solid = chart.data.datasets[item.datasetIndex]?.reportSolidColor;
    return solid ? { ...item, fillStyle: solid } : item;
  });
}

export class ReportChartManager {
  constructor() {
    this.instances = new Map();
    // What each chart was last drawn from: a theme change redraws them with the new colours.
    this.sources = new Map();
    this.dataLabels = false;
    onChartThemeChange(() => this.redraw());
  }

  clear() {
    this.instances.forEach((chart) => chart.destroy());
    this.instances.clear();
    this.sources.clear();
  }

  redraw() {
    [...this.sources.values()].forEach(({ canvas, baseSpec, comparisonChart, comparisonName }) => {
      if (canvas.isConnected) this.render(canvas, baseSpec, comparisonChart, comparisonName);
    });
  }

  setDataLabels(enabled) {
    this.dataLabels = enabled;
    this.instances.forEach((chart) => {
      // Written to the plain options object optionsFor() built, never through
      // chart.options. That one is Chart.js's resolved *view* of the options, and
      // reading a branch of it hands back a proxy — so the guard line this replaces,
      // `chart.options.plugins = chart.options.plugins || {}`, stored a proxy back into
      // the config, and the write right after it then bounced between two proxy set
      // traps until the stack blew. Every click of the toggle threw, on every 4.x.
      // update() re-reads the config, so the resolved view is not needed here at all.
      const labels = chart.config.options.plugins.reportDataLabels;
      labels.display = enabled;
      // Only sideways charts carry `room`: their values sit to the right of the bars and need the space.
      if (labels.room) chart.config.options.layout.padding.right = enabled ? labels.room : 0;
      chart.update();
    });
  }

  // `comparisonName` is what the legend puts after a comparison series: the dates of its period. The bare word
  // «сравнение» left the reader to find out elsewhere which period the pale series stands for.
  render(canvas, baseSpec, comparisonChart = null, comparisonName = '') {
    if (!canvas || !baseSpec) return;
    this.draw(canvas, baseSpec, comparisonChart, comparisonName, chartBoxWidth(canvas));
  }

  // `width` decides which way category bars run (barOrientation.js). A resize that crosses the line redraws the
  // chart with the width Chart.js measured, so the decision and the layout never disagree about it.
  draw(canvas, baseSpec, comparisonChart, comparisonName, width) {
    const previous = this.instances.get(baseSpec.id);
    if (previous) {
      previous.destroy();
      this.instances.delete(baseSpec.id);
    }
    this.sources.set(baseSpec.id, { canvas, baseSpec, comparisonChart, comparisonName });

    // The type follows the current window alone: a comparison series must not turn bars into a line.
    // Buckets that have not begun go blank before the type is chosen: a line needs two real points.
    const current = withOpenBuckets(baseSpec);
    const type = chartRenderType(current);
    const spec = withComparisonDatasets(current, comparisonChart, comparisonName || t('reports.compareSuffix'));
    const emptyState = chartEmptyState(spec.labels, spec.datasets);
    setChartEmptyState(canvas, emptyState);
    if (emptyState) return;
    const isArc = type === 'doughnut' || type === 'pie';
    const sideways = barsRunSideways(spec, type, width);
    sizeChartBox(canvas, sideways ? sidewaysChartHeight(spec) : 0);
    const onResize = (resized, size) => {
      if (barsRunSideways(spec, type, size.width) === sideways) return;
      // A chart cannot be torn down from inside its own resize: the turn waits until the handler has returned.
      queueMicrotask(() => {
        if (this.instances.get(spec.id) !== resized) return;
        this.draw(canvas, baseSpec, comparisonChart, comparisonName, size.width);
      });
    };
    const running = isArc ? -1 : spec.open?.running ?? -1;
    const chart = new Chart(canvas, {
      type,
      data: {
        labels: spec.labels || [],
        datasets: (spec.datasets || []).map((dataset, index) => ({
          label: dataset.label,
          data: dataset.data || [],
          // Arc charts colour each segment individually; other charts colour per series.
          borderColor: isArc ? chartColor('surface') : seriesColor(dataset.colorIndex ?? index),
          backgroundColor: isArc
            ? (dataset.data || []).map((_, i) => seriesColor(i))
            : seriesColor(dataset.colorIndex ?? index),
          ...(dataset.compare ? compareStyle(dataset.colorIndex) : {}),
          borderWidth: isArc ? 2 : undefined,
          tension: 0.28,
          // Never filled: stacked areas hid the series drawn under them, and an area
          // needs a translucent colour this code does not derive. The backend agrees —
          // every spec that mentions fill sets it to false.
          fill: false,
          borderRadius: type === 'bar' ? 4 : 0,
          yAxisID: dataset.axis || 'y',
          reportFormat: dataset.format || 'number',
          reportCompare: dataset.compare === true,
          // Last: the outline of the running bar must not be reset by the `borderWidth` above.
          ...(running >= 0 && !dataset.compare
            ? runningBucketStyle(type, seriesColor(dataset.colorIndex ?? index), running)
            : {}),
        })),
      },
      options: this.optionsFor(spec, type, { sideways, onResize, runningBar: running >= 0 && type === 'bar' }),
    });
    this.instances.set(spec.id, chart);
  }

  optionsFor(spec, type, { sideways = false, onResize, runningBar = false } = {}) {
    const axisTicks = (axisId) => ({
      callback: (value) => formatValue(value, axisValueFormat(spec, axisId)).replace(' ₽', ''),
    });
    const scales = {};
    if (type !== 'doughnut' && type !== 'pie') {
      const stacked = spec.stacked === true;
      // Sideways bars measure along x and name their rows on y; the series still call their value axis 'y'.
      const valueAxis = sideways ? 'x' : 'y';
      const nameAxis = sideways ? 'y' : 'x';
      if (stacked) scales[nameAxis] = { stacked };
      if (sideways) {
        scales[nameAxis] = {
          ...scales[nameAxis],
          ticks: {
            autoSkip: false,
            // Read at draw time: the canvas may have been resized, and values switched on take room on the right.
            callback(value) {
              const valueRoom = this.chart.config.options.layout?.padding?.right || 0;
              return sidewaysLabelLines(this.getLabelForValue(value), this.chart.width - valueRoom);
            },
          },
        };
      }
      scales[valueAxis] = {
        beginAtZero: true,
        ticks: axisTicks('y'),
      };
      if (stacked) scales[valueAxis].stacked = true;
      const yMax = axisMax(spec, 'y');
      if (yMax !== undefined) scales[valueAxis].max = yMax;
      if ((spec.datasets || []).some((dataset) => dataset.axis === 'y1')) {
        scales.y1 = {
          beginAtZero: true,
          position: 'right',
          grid: { drawOnChartArea: false },
          ticks: axisTicks('y1'),
        };
      }
    }
    // A sideways stack writes its values inside the segments, so it needs no room after the bars.
    const valueRoom = sideways && spec.stacked !== true ? sidewaysValueRoom(spec) : 0;
    return {
      responsive: true,
      maintainAspectRatio: false,
      ...(sideways ? { indexAxis: 'y', layout: { padding: { right: this.dataLabels ? valueRoom : 0 } } } : {}),
      ...(onResize ? { onResize } : {}),
      interaction: { mode: 'index', intersect: false, axis: sideways ? 'y' : 'x' },
      scales,
      plugins: {
        legend: { position: 'bottom', ...(runningBar ? { labels: { generateLabels: solidLegendLabels } } : {}) },
        reportDataLabels: { display: this.dataLabels, ...(valueRoom ? { room: valueRoom } : {}) },
        tooltip: {
          callbacks: {
            label: (ctx) => {
              const dataset = spec.datasets?.[ctx.datasetIndex] || {};
              const value = chartTooltipValue(ctx.parsed, ctx.chart?.options?.indexAxis);
              const format = dataset.format || axisValueFormat(spec, dataset.axis || 'y');
              const name = tooltipSeriesLabel(spec, type, ctx);
              return ` ${name}: ${formatValue(value, format)}`;
            },
          },
        },
      },
    };
  }
}
