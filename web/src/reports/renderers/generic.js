import { cellDelta, pairedRows } from '../comparison.js';
import {
  bucketLabel,
  deltaClass,
  deltaDigits,
  formatDate,
  formatDeltaPct,
  formatSignedValue,
  formatValue,
  periodRange,
} from '../format.js';
import { escapeHtml } from '../../html.js';
import { openBuckets } from '../openBuckets.js';
import { intlLocale, t } from '../../i18n.js';
import { sourceLabel } from '../registry.js';
import { rankingRowsForMetric, tableHasRows, tableShading } from '../ranking.js';
import { mountSortHeaders } from '../../tableSort.js';

// A shorter table is read at a glance.
const SEARCH_MIN_ROWS = 8;
const NUMERIC_FORMATS = new Set(['money', 'number', 'decimal', 'percent']);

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
    <div class="reports-note reports-note--info">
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
          ${chart.note ? `<p class="reports-chart-note">${escapeHtml(chart.note)}</p>` : ''}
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

function numberClass(column) {
  return column.format !== 'text' && column.format !== 'date' ? 'number' : '';
}

// Each row keeps its comparison row and its place in the server's answer, so filtering and sorting move them together:
// pairs are made on the server order (time tables are paired by position) and never re-made afterwards.
function rowPairs(rows, table, comparisonTable) {
  return pairedRows(table, rows, comparisonTable).map((pair, index) => ({ ...pair, index }));
}

function renderTableRows(pairs, columns, table, barMetric = null) {
  const shading = tableShading(table, pairs.map((pair) => pair.row), columns, barMetric);
  return pairs.map(({ row, previous, compared }, rowIndex) => `
    <tr>
      ${columns.map((column, position) => {
    const { className, style } = shadingAttrs(shading(rowIndex, column.key));
    // The first column of a time table holds bucket keys, not text to print as it is.
    const text = table.x_kind === 'time' && position === 0
      ? bucketLabel(row[column.key], table.granularity)
      : formatValue(row[column.key], column.format);
    return `
        <td class="${numberClass(column)}${className}"${style}>
          ${escapeHtml(text)}${compared && column.key !== table.row_key ? renderCellDelta(cellDelta(column, row, previous)) : ''}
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

// Periods are told apart by their place, not their labels, so a time table has no text to look for.
function isSearchable(table) {
  if (table.x_kind === 'time' || !(table.columns || []).some((column) => column.format === 'text')) return false;
  const lists = [table.rows, ...Object.values(table.ranking?.rows_by_metric || {})];
  return lists.some((rows) => (rows || []).length >= SEARCH_MIN_ROWS);
}

function renderSearch(table) {
  if (!isSearchable(table)) return '';
  const label = escapeHtml(t('reports.tableSearch'));
  return `<input type="search" class="reports-table-search" data-report-search placeholder="${label}" aria-label="${label}" autocomplete="off">`;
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
            ${renderSearch(table)}
            <span data-ranking-count>${rowsCountText(rows.length)}</span>
            ${(rows.length || ranking) ? `<button type="button" class="secondary snapshot-btn" data-report-snapshot${rows.length ? '' : ' hidden'}>${t('snapshot.button')}</button>` : ''}
          </div>
        </div>
        ${(rows.length || ranking) ? `
          <div class="reports-table-scroll"${rows.length ? '' : ' hidden'}>
            <table class="reports-table${table.wrap_headers ? ' reports-table--wrap-headers' : ''}">
              <thead>
                <tr>
                  ${columns.map((column) => `<th class="${numberClass(column)}"${ranking ? '' : ` data-sort="${escapeHtml(column.key)}"`}>${escapeHtml(column.label)}</th>`).join('')}
                </tr>
              </thead>
              <tbody>
                ${renderTableRows(rowPairs(rows, table, comparisonTableFor(comparison, table)), columns, table, ranking?.default_metric)}
              </tbody>
            </table>
          </div>
          <div class="empty compact" data-search-empty hidden>${t('reports.searchNoMatches')}</div>
          ${ranking ? `<div class="empty compact" data-ranking-empty${rows.length ? ' hidden' : ''}>${t('reports.noRowsForPeriod')}</div>` : ''}
        ` : `<div class="empty compact">${t('reports.noRowsForPeriod')}</div>`}
      </section>
    `;
  }).join('');
}

// What a header click compares, per column. The period column of a time table goes by position: its labels
// («Август», «Июль») do not sort chronologically as text.
function sortColumns(table) {
  return Object.fromEntries((table.columns || []).map((column, position) => {
    if (table.x_kind === 'time' && position === 0) return [column.key, { value: (pair) => pair.index }];
    if (!NUMERIC_FORMATS.has(column.format)) return [column.key, { value: (pair) => pair.row[column.key] }];
    const value = (pair) => {
      const raw = pair.row[column.key];
      return raw === null || raw === undefined || raw === '' ? null : Number(raw);
    };
    return [column.key, { firstDir: 'desc', value }];
  }));
}

function searchText(value) {
  return String(value ?? '').toLowerCase().replaceAll('ё', 'е');
}

// Sorting, search and the ranking switch of one table all redraw its body; the head, with the search field, stays.
function wireTable(panel, table, comparisonTable, reportId, typedQuery) {
  const body = panel.querySelector('tbody');
  if (!body) return;
  const columns = table.columns || [];
  const textColumns = columns.filter((column) => column.format === 'text');
  const search = panel.querySelector('[data-report-search]');
  if (search && typedQuery) search.value = typedQuery;
  const select = panel.querySelector('[data-ranking-table]');
  let rows = table.rows || [];
  let metric = table.ranking?.default_metric;
  const sorter = table.ranking ? null : mountSortHeaders(panel.querySelector('table'), {
    storageKey: `portal-table-sort/v1/reports/${reportId}/${table.id}`,
    columns: sortColumns(table),
    collator: new Intl.Collator(intlLocale(), { numeric: true, sensitivity: 'base' }),
    tie: (pair) => pair.index,
    resettable: true,
    onChange: () => draw(),
  });

  function draw() {
    const query = searchText(search?.value.trim());
    let pairs = rowPairs(rows, table, comparisonTable);
    if (query) {
      pairs = pairs.filter(({ row }) => textColumns.some((column) => searchText(row[column.key]).includes(query)));
    }
    if (sorter) pairs = sorter.apply(pairs);
    body.innerHTML = renderTableRows(pairs, columns, table, metric);
    panel.querySelector('.reports-table-scroll').hidden = pairs.length === 0;
    panel.querySelector('[data-search-empty]').hidden = !(rows.length && !pairs.length);
    const empty = panel.querySelector('[data-ranking-empty]');
    if (empty) empty.hidden = rows.length > 0;
    panel.querySelector('[data-ranking-count]').textContent = query
      ? t('reports.rowsCountFiltered', {
        shown: pairs.length.toLocaleString(intlLocale()),
        total: rows.length.toLocaleString(intlLocale()),
      })
      : rowsCountText(rows.length);
    const snapshot = panel.querySelector('[data-report-snapshot]');
    if (snapshot) snapshot.hidden = pairs.length === 0;
  }

  search?.addEventListener('input', draw);
  select?.addEventListener('change', () => {
    metric = select.value;
    rows = rankingRowsForMetric(table, metric);
    draw();
  });
  // A remembered sort and a search carried over from the previous drawing apply to the freshly drawn table.
  if (sorter?.current() || search?.value) draw();
}

function wireTables(container, tables, comparison, reportId, typed) {
  const byId = new Map(tables.map((table) => [String(table.id), table]));
  container.querySelectorAll('[data-report-table]').forEach((panel) => {
    const tableId = panel.dataset.reportTable;
    const table = byId.get(tableId);
    if (!table) return;
    wireTable(panel, table, comparisonTableFor(comparison, table), reportId, typed.queries.get(tableId));
    if (typed.focused?.tableId !== tableId) return;
    const search = panel.querySelector('[data-report-search]');
    // The reader may have scrolled down the rows with the caret still in the field: the page must not jump back.
    search?.focus({ preventScroll: true });
    search?.setSelectionRange(typed.focused.caret, typed.focused.caret);
  });
}

// The same report is drawn again when a fresh answer replaces the cached copy or the period moves a step: what the
// reader typed into a search field, and the caret if they are still typing, must outlive that. Another report starts empty.
const renderedReports = new WeakMap();

function typedSearches(container, reportId) {
  const typed = { queries: new Map(), focused: null };
  if (!reportId || renderedReports.get(container) !== reportId) return typed;
  container.querySelectorAll('[data-report-table]').forEach((panel) => {
    const search = panel.querySelector('[data-report-search]');
    if (!search) return;
    typed.queries.set(panel.dataset.reportTable, search.value);
    if (search === search.ownerDocument.activeElement) {
      typed.focused = { tableId: panel.dataset.reportTable, caret: search.selectionStart ?? search.value.length };
    }
  });
  return typed;
}

function renderComparisonWarning(comparison) {
  if (!comparison?.source_status || comparison.source_status === 'ready') return '';
  return `<div class="reports-note reports-note--warning"><span>${escapeHtml(t('reports.compareSourcePartial'))}</span></div>`;
}

// A branch that opened or left inside the two periods moves the network total by itself.
function renderUnevenBranches(comparison) {
  const uneven = comparison?.uneven_branches || [];
  if (!uneven.length) return '';
  const branches = uneven.map(({ title, data_from: from, data_to: to }) => {
    if (from && to) {
      return t('reports.compareUnevenRange', { title, from: formatDate(from), to: formatDate(to) });
    }
    if (from) return t('reports.compareUnevenFrom', { title, date: formatDate(from) });
    return to ? t('reports.compareUnevenTo', { title, date: formatDate(to) }) : title;
  }).join('; ');
  return `<div class="reports-note reports-note--warning"><span>${escapeHtml(t('reports.compareUneven', { branches }))}</span></div>`;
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
    <section class="reports-panel reports-panel--wide" data-jump-target="report-comparison" data-jump-label="${escapeHtml(t('reports.comparison'))}">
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

const OPEN_BUCKET_NOTES = { day: 'reports.openDay', week: 'reports.openWeek', month: 'reports.openMonth' };

/**
 * A chart as the page draws it. A time chart gets its bucket keys named, the buckets that are not over yet
 * marked (`open`) and a caption naming the one still running; any other chart passes as it is.
 */
function shownChart(chart, period) {
  if (chart.x_kind !== 'time') return chart;
  const granularity = period?.granularity;
  const keys = chart.labels || [];
  const open = openBuckets(keys, period);
  const noteKey = open && open.running >= 0 ? OPEN_BUCKET_NOTES[granularity] : null;
  // The week caption says «с <дата>» itself; the axis label («нед. с …») inside it would say «неделя» twice.
  const runningLabel = () => (granularity === 'week'
    ? formatDate(keys[open.running])
    : bucketLabel(keys[open.running], granularity));
  const openNote = noteKey ? t(noteKey, { label: runningLabel() }) : '';
  return {
    ...chart,
    labels: keys.map((label) => bucketLabel(label, granularity, 'short')),
    open,
    note: [chart.note, openNote].filter(Boolean).join(' '),
  };
}

export function renderReportData(container, data, chartManager) {
  chartManager.clear();
  if (!data) {
    renderedReports.delete(container);
    container.innerHTML = `<div class="empty compact">${t('reports.noReportData')}</div>`;
    return;
  }
  const typed = typedSearches(container, data.report_id);
  renderedReports.set(container, data.report_id);
  // The bucket size of the page says how to read the bucket keys of its time tables and time charts.
  const granularity = data.period?.granularity;
  const tables = (data.tables || []).map((table) => (table.x_kind === 'time' ? { ...table, granularity } : table));
  const charts = (data.charts || []).map((chart) => shownChart(chart, data.period));
  container.innerHTML = `
    ${renderCalculationScope(data.calculation_scope)}
    ${renderNotes(data.notes || [], data.missing_sources || [])}
    ${renderComparisonWarning(data.comparison)}
    ${renderUnevenBranches(data.comparison)}
    ${renderCards(data.cards || [])}
    ${renderComparison(data)}
    ${renderCharts(charts)}
    ${renderTables(tables, data.comparison)}
  `;
  wireTables(container, tables, data.comparison, data.report_id, typed);
  const comparisonName = periodRange(data.comparison?.period);
  charts.forEach((chart) => {
    const comparisonChart = (data.comparison?.charts || []).find((item) => item.id === chart.id);
    const canvas = container.querySelector(`[data-report-chart="${chart.id}"]`);
    chartManager.render(canvas, chart, comparisonChart, comparisonName);
  });
}
