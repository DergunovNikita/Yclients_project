import { t } from './i18n.js';

/**
 * Shows the "no data" note over a chart's box instead of an empty axis frame (or clears it).
 *
 * The canvas keeps its size (`visibility`, not `display`) so the box does not collapse and the chart can be redrawn into it.
 */
export function setChartEmptyState(canvas, state) {
  const box = canvas?.parentElement;
  if (!box) return;
  let note = box.querySelector(':scope > .chart-empty');
  if (!state) {
    note?.remove();
    canvas.style.visibility = '';
    return;
  }
  canvas.style.visibility = 'hidden';
  if (!note) {
    note = document.createElement('div');
    note.className = 'chart-empty';
    box.append(note);
  }
  note.textContent = t(state === 'noData' ? 'common.chartNoData' : 'common.chartAllZero');
}
