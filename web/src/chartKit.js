// The live Chart.js instances of the dashboard page and the helpers that build, replace and redraw them. The Overview
// charts and the Plan/fact charts share one registry; main.js and overviewRenderer.js reach it through the kit.
import { setChartEmptyState } from './chartEmpty.js';
import { onChartThemeChange } from './chartTheme.js';
import { chartEmptyState } from './reports/chartSpec.js';

/**
 * Nothing touches the DOM at construction; `bind()` subscribes to the theme change (call it where the page used to).
 *
 * @returns charts (name -> live instance; `staffPlanGroups` is a list), chartRedraws (name -> how to draw that chart
 *          again from the data it was last drawn with), dropChartInstance, destroyChart, chartIsEmpty, bind
 */
export function createChartKit() {
  const charts = {
    revenue: null,
    appointments: null,
    opz: null,
    services: null,
    staffPlanGroups: [],
    goodsKpi: null,
  };

  // How to draw each live chart again from the data it was last drawn with: a theme change rebuilds them
  // (colours are resolved when a chart is built), and a chart in a hidden view is rebuilt too, so it is right when shown.
  const chartRedraws = new Map();

  function dropChartInstance(name) {
    if (charts[name]) {
      charts[name].destroy();
      charts[name] = null;
    }
  }

  function destroyChart(name) {
    chartRedraws.delete(name);
    dropChartInstance(name);
  }

  // True when there is nothing to draw: the note is shown instead and any previous chart is gone.
  function chartIsEmpty(name, canvas, labels, datasets) {
    const state = chartEmptyState(labels, datasets);
    setChartEmptyState(canvas, state);
    if (state) dropChartInstance(name);
    return Boolean(state);
  }

  function bind() {
    onChartThemeChange(() => [...chartRedraws.values()].forEach((redraw) => redraw()));
  }

  return { charts, chartRedraws, dropChartInstance, destroyChart, chartIsEmpty, bind };
}
