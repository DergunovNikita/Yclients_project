import { Chart } from 'chart.js';

import { chartSeriesColor, SERIES_PALETTE_SIZE } from './reports/chartSpec.js';
import { cssColor, currentTheme } from './theme.js';

// Chart.js cannot read CSS variables, so every colour is resolved from the theme tokens when a chart is built.
// Charts are not repainted in place on a theme change: each owner rebuilds its charts from the data it last drew
// (see onChartThemeChange), which keeps the colour rules in one place — the builders — and leaves nothing stale.

// '' without a DOM (Node tests): Chart.js then falls back to its own defaults and the palette to generated hues.
export function chartColor(token) {
  return typeof document === 'undefined' ? '' : cssColor(token);
}

export function seriesColor(index) {
  const palette = Array.from({ length: SERIES_PALETTE_SIZE }, (_, i) => chartColor(`chart-${i + 1}`));
  return chartSeriesColor(index, palette, typeof document !== 'undefined' && currentTheme() === 'dark');
}

function applyChartDefaults() {
  // A canvas does not inherit the page's typeface; without a stylesheet (tests) Chart.js keeps its own.
  Chart.defaults.font.family = cssColor('font-sans') || Chart.defaults.font.family;
  Chart.defaults.color = chartColor('chart-text');
  Chart.defaults.borderColor = chartColor('chart-grid');
}

/**
 * Runs `rebuild` after a theme change. This module registers its own listener first (at import), so the Chart.js
 * defaults are already switched when the owners' listeners run.
 */
export function onChartThemeChange(rebuild) {
  if (typeof document !== 'undefined') document.addEventListener('portal:theme-change', rebuild);
}

if (typeof document !== 'undefined') {
  applyChartDefaults();
  document.addEventListener('portal:theme-change', applyChartDefaults);
}
