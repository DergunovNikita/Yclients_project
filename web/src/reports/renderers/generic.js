import { cellDelta, pairedRows } from '../comparison.js';
import {
  deltaClass,
  deltaDigits,
  formatDate,
  formatDeltaPct,
  formatSignedValue,
  formatValue,
} from '../format.js';
import { escapeHtml } from '../../html.js';
import { intlLocale, t } from '../../i18n.js';
import { sourceLabel } from '../registry.js';
import { rankingRowsForMetric, tableHasRows, tableShading } from '../ranking.js';

function renderCards(cards = []) {
  if (!cards.length) return '';
  return `
    <div class="reports-metrics" data-jump-target="report-metrics" data-jump-label="${escapeHtml(t('reports.jumpMetrics'))}">
      ${cards.map((card) => `
        <article class="reports-metric">
          <div class="reports-metric__label">${escapeHtml(card.label)}</div>
          <div class="reports-metric__value">${escapeHtml(formatValue(card.value, card.format))}</div>
        </article>
      `).join('')}
    </div>
  `;
}

function renderNotes(notes = [], missingSources = []) {
  const notesHtml = notes.map((note) => `
    <div class="reports-note reports-note--${escapeHtml(note.kind || 'info')}">
      <strong>${escapeHtml(note.title || t('reports.note'))}</strong>
      <span>${escapeHtml(note.text || '')}</span>
    </div>
  `).join('');
  // One line for the whole report: a partial report may carry no notes, or several.
  const sourcesHtml = missingSources.length
    ? `<div class="reports-note reports-note--missing"><span>${t('reports.missingSources')}: ${missingSources.map(sourceLabel).map(escapeHtml).join(', ')}</span></div>`
    : '';
  return notesHtml + sourcesHtml;
}

function renderCalculationScope(scope) {
  if (scope?.kind !== 'staff' || scope.mode !== 'personal') return '';
  const staffName = scope.staff_name || t('dash.staffFallbackLower');
  const branch = scope.company_title
    ? t('reports.personalScopeBranch', { branch: scope.company_title })
    : '';
  return `
    <div class="reports-note reports-note--info reports-calculation-scope">
      <strong>${escapeHtml(t('reports.personalScopeTitle', { name: staffName }))}</strong>
      <span>${escapeHtml(t('reports.personalScopeDescription'))}${branch ? ` ${escapeHtml(branch)}` : ''}</span>
    </div>
  `;
}

function renderCharts(charts = []) {
  if (!charts.length) return '';
  return `
    <div class="reports-chart-grid" data-jump-target="report-charts" data-jump-label="${escapeHtml(t('reports.jumpCharts'))}">
      ${charts.map((chart) => `
        <section class="reports-panel${chart.wide === true ? ' reports-panel--span' : ''}">
          <div class="reports-panel__head">
            <h3>${escapeHtml(chart.title || t('reports.chart'))}</h3>
          </div>
          <div class="reports-chart-box">
            <canvas data-report-chart="${escapeHtml(chart.id)}"></canvas>
          </div>
        </section>
      `).join('')}
    </div>
  `;
}

function rowsCountText(count) {
  return t('reports.rowsCount', { count: count.toLocaleString(intlLocale()) });
}

function renderCellDelta(delta) {
  if (!delta) return '';
  const text = delta.format === 'percent'
    ? formatSignedValue(delta.value, 'percent')
    : formatDeltaPct(delta.value);
  return `<small class="reports-cell-delta delta ${deltaClass(delta.value, 1, delta.lowerIsBetter)}" title="${escapeHtml(t('reports.deltaVsCompare'))}">${escapeHtml(text)}</small>`;
}

function shadingAttrs(shade) {
  if (shade.heat !== undefined) return { className: ' reports-heat', style: ` style="--heat-level:${shade.heat}"` };
  if (shade.bar !== undefined) return { className: ' reports-bar', style: ` style="--bar-level:${shade.bar}"` };
  return { className: '', style: '' };
}

function renderTableRows(rows, columns, table, comparisonTable, barMetric = null) {
  const shading = tableShading(table, rows, columns, barMetric);
  return pairedRows(table, rows, comparisonTable).map(({ row, previous, compared }, rowIndex) => `
    <tr>
      ${columns.map((column) => {
    const { className, style } = shadingAttrs(shading(rowIndex, column.key));
    return `
        <td class="${column.format !== 'text' && column.format !== 'date' ? 'number' : ''}${className}"${style}>
          ${escapeHtml(formatValue(row[column.key], column.format))}${compared && column.key !== table.row_key ? renderCellDelta(cellDelta(column, row, previous)) : ''}
        </td>
      `;
  }).join('')}
    </tr>
  `).join('');
}

function comparisonTableFor(comparison, table) {
  return (comparison?.tables || []).find((item) => item.id === table.id);
}

// A table flagged `hide_when_empty` goes away with no rows, ranking data in any metric included.
export function isTableShown(table) {
  return !(table.hide_when_empty && !tableHasRows(table));
}

function renderTables(tables = [], comparison = null) {
  return tables.map((table) => {
    if (!isTableShown(table)) return '';
    const rows = table.rows || [];
    const columns = table.columns || [];
    const ranking = table.ranking;
    const rankingControl = ranking ? `
      <label class="reports-ranking-control">
        <span>${t('reports.rankingBy')}</span>
        <select data-ranking-table="${escapeHtml(table.id)}">
          ${(ranking.options || []).map((option) => `
            <option value="${escapeHtml(option.key)}"${option.key === ranking.default_metric ? ' selected' : ''}>
              ${escapeHtml(option.label)}
            </option>
          `).join('')}
        </select>
      </label>
    ` : '';
    return `
      <section class="reports-panel reports-panel--wide" data-report-table="${escapeHtml(table.id)}" data-jump-target="report-table-${escapeHtml(table.id)}" data-jump-label="${escapeHtml(table.title || t('reports.table'))}">
        <div class="reports-panel__head">
          <h3>${escapeHtml(table.title || t('reports.table'))}</h3>
          <div class="reports-panel__actions">
            ${rankingControl}
            <span data-ranking-count>${rowsCountText(rows.length)}</span>
            ${(rows.length || ranking) ? `<button type="button" class="secondary snapshot-btn" data-report-snapshot${rows.length ? '' : ' hidden'}>${t('snapshot.button')}</button>` : ''}
          </div>
        </div>
        ${(rows.length || ranking) ? `
          <div class="reports-table-scroll"${rows.length ? '' : ' hidden'}>
            <table class="reports-table${table.wrap_headers ? ' reports-table--wrap-headers' : ''}">
              <thead>
                <tr>
                  ${columns.map((column) => `<th class="${column.format !== 'text' && column.format !== 'date' ? 'number' : ''}">${escapeHtml(column.label)}</th>`).join('')}
                </tr>
              </thead>
              <tbody>
                ${renderTableRows(rows, columns, table, comparisonTableFor(comparison, table), ranking?.default_metric)}
              </tbody>
            </table>
          </div>
          ${ranking ? `<div class="empty compact" data-ranking-empty${rows.length ? ' hidden' : ''}>${t('reports.noRowsForPeriod')}</div>` : ''}
        ` : `<div class="empty compact">${t('reports.noRowsForPeriod')}</div>`}
      </section>
    `;
  }).join('');
}

function wireRankingTables(container, tables = [], comparison = null) {
  const byId = new Map(tables.map((table) => [String(table.id), table]));
  container.querySelectorAll('[data-ranking-table]').forEach((select) => {
    select.addEventListener('change', () => {
      const table = byId.get(select.dataset.rankingTable);
      const panel = [...container.querySelectorAll('[data-report-table]')]
        .find((item) => item.dataset.reportTable === select.dataset.rankingTable);
      if (!table || !panel) return;
      const rows = rankingRowsForMetric(table, select.value);
      const scroll = panel.querySelector('.reports-table-scroll');
      const body = panel.querySelector('tbody');
      const empty = panel.querySelector('[data-ranking-empty]');
      const count = panel.querySelector('[data-ranking-count]');
      const snapshot = panel.querySelector('[data-report-snapshot]');
      if (body) body.innerHTML = renderTableRows(rows, table.columns || [], table, comparisonTableFor(comparison, table), select.value);
      if (scroll) scroll.hidden = rows.length === 0;
      if (empty) empty.hidden = rows.length > 0;
      if (count) count.textContent = rowsCountText(rows.length);
      if (snapshot) snapshot.hidden = rows.length === 0;
    });
  });
}

function periodRange(period) {
  return period ? `${formatDate(period.start)} – ${formatDate(period.end)}` : '';
}

function renderComparisonWarning(comparison) {
  if (!comparison?.source_status || comparison.source_status === 'ready') return '';
  return `<div class="reports-note reports-note--warning"><span>${escapeHtml(t('reports.compareSourcePartial'))}</span></div>`;
}

function renderComparison(data) {
  const comparison = data.comparison;
  const rows = comparison?.rows || [];
  if (!rows.length && !comparison?.cards?.length) return '';
  const bodyRows = rows.length
    ? rows
    : (comparison.cards || []).map((card) => ({
        label: card.label,
        format: card.format,
        current: null,
        compare: card.value,
        delta: null,
        delta_pct: null,
      }));
  return `
    <section class="reports-panel reports-panel--wide reports-compare" data-jump-target="report-comparison" data-jump-label="${escapeHtml(t('reports.comparison'))}">
      <div class="reports-panel__head">
        <h3>${t('reports.comparison')}</h3>
      </div>
      <div class="reports-table-scroll">
        <table class="reports-table">
          <thead>
            <tr>
              <th>${t('reports.metric')}</th>
              <th class="number">${t('reports.currentPeriod')}<small class="reports-th-period">${escapeHtml(periodRange(data.period))}</small></th>
              <th class="number">${t('reports.comparePeriod')}<small class="reports-th-period">${escapeHtml(periodRange(comparison.period))}</small></th>
              <th class="number">Δ</th>
              <th class="number">Δ%</th>
            </tr>
          </thead>
          <tbody>
            ${bodyRows.map((row) => {
    // A change of a share is already in points; a percent of it would read as a second metric.
    const deltaPct = row.format === 'percent' ? null : row.delta_pct;
    return `
              <tr>
                <td>${escapeHtml(row.label || '')}</td>
                <td class="number">${escapeHtml(formatValue(row.current, row.format))}</td>
                <td class="number">${escapeHtml(formatValue(row.compare, row.format))}</td>
                <td class="number"><span class="delta ${deltaClass(row.delta, deltaDigits(row.format), row.lower_is_better)}">${escapeHtml(formatSignedValue(row.delta, row.format))}</span></td>
                <td class="number"><span class="delta ${deltaClass(deltaPct, 1, row.lower_is_better)}">${escapeHtml(formatDeltaPct(deltaPct))}</span></td>
              </tr>`;
  }).join('')}
          </tbody>
        </table>
      </div>
    </section>
  `;
}

export function renderReportData(container, data, chartManager) {
  chartManager.clear();
  if (!data) {
    container.innerHTML = `<div class="empty compact">${t('reports.noReportData')}</div>`;
    return;
  }
  container.innerHTML = `
    ${renderCalculationScope(data.calculation_scope)}
    ${renderNotes(data.notes || [], data.missing_sources || [])}
    ${renderComparisonWarning(data.comparison)}
    ${renderCards(data.cards || [])}
    ${renderComparison(data)}
    ${renderCharts(data.charts || [])}
    ${renderTables(data.tables || [], data.comparison)}
  `;
  wireRankingTables(container, data.tables || [], data.comparison);
  (data.charts || []).forEach((chart) => {
    const comparisonChart = (data.comparison?.charts || []).find((item) => item.id === chart.id);
    chartManager.render(container.querySelector(`[data-report-chart="${chart.id}"]`), chart, comparisonChart);
  });
}
