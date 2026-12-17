// The Plan/fact view: load, the table / board switch, the column picker, the charts and the snapshot button. The page is
// reached only through `host`; the layout measuring of the tables is planTableLayout.js.
import { Chart } from 'chart.js';
import { setChartEmptyState } from './chartEmpty.js';
import { chartColor } from './chartTheme.js';
import { escapeHtml } from './html.js';
import { t } from './i18n.js';
import { formatMetricValue } from './overviewCards.js';
import { planBoard } from './planBoard.js';
import {
  PLAN_SCOPE_ORDER,
  planScopeLabel,
  renderMergedStaffSection,
  renderPlanBoardSection,
  renderPlanDiagnostics,
  renderPlanSection,
  renderPlanTable,
  renderSelectedStaffPlanTable,
  renderStaffWithoutRowsNote,
} from './planFactHtml.js';
import {
  filterPlanFactForDisplay,
  hideMoneyPlanMetrics,
  normalizeHiddenPlanMetricCodes,
  setPlanMetricHidden,
} from './planMetricVisibility.js';
import { keepFactRows } from './planSnapshot.js';
import { createPlanTableLayout } from './planTableLayout.js';
// formatDate pins a date-only string to local midnight so it does not render a day early west of UTC.
import { formatDate, formatNumber } from './reports/format.js';
import { chartEmptyState } from './reports/chartSpec.js';
import { openTableSnapshot } from './tableSnapshot.js';
import { runViewLoad } from './viewLoad.js';

// Plan/fact metrics live on different scales (money vs counts vs %), so each
// scale gets its own chart to stay readable.
const PLAN_SCALE_GROUPS = [
  // Money metrics differ in magnitude between themselves (revenue vs avg check),
  // so each gets its own chart, laid out in a single row.
  { format: 'money', labelKey: 'dash.scaleMoney', color: 'chart-1', perMetric: true },
  { format: 'number', labelKey: 'dash.scaleCount', color: 'chart-2' },
  { format: 'percent', labelKey: 'dash.scalePercent', color: 'chart-3' },
];

// "table" (plan/fact rows) or "board" (plan values only, one column per person); remembered per viewer.
const PLAN_VIEW_KEY = 'portal-plan-fact-view/v1';
const PLAN_VIEW_MODES = ['table', 'board'];

/**
 * Construction reads the remembered view mode from localStorage and creates the table layout observers; it touches no
 * page element and calls nothing on `host`. `bind()` attaches the listeners and syncs the buttons and the picker.
 *
 * @param host fetchJson, filterParams, setFilterLoading, and viewLoadHost() (the shared `runViewLoad` host, read on use)
 * @returns load (the payload request, resolves like `runViewLoad`), bind, resetForSession (the page is being torn down)
 */
export function createPlanFactView({ els, filterEls, host, chartKit }) {
  const { charts, chartRedraws, dropChartInstance, destroyChart } = chartKit;
  const tableLayout = createPlanTableLayout({ els });

  let currentPlanFactPayload = null;
  // Scope line of the rendered plan/fact view; the fact-only snapshot captions itself with it.
  let planScopeText = '';
  let hiddenPlanMetricCodes = new Set();
  let planViewMode = readPlanViewMode();

  function planMetricOptions() {
    return currentPlanFactPayload?.metrics || [];
  }

  function setPlanColumnPickerOpen(open, { restoreFocus = false } = {}) {
    if (!els.planColumnMenu || !els.planColumnToggle) return;
    const nextOpen = Boolean(open && !els.planColumnToggle.disabled);
    els.planColumnMenu.hidden = !nextOpen;
    els.planColumnToggle.setAttribute('aria-expanded', String(nextOpen));
    if (!nextOpen && restoreFocus) els.planColumnToggle.focus();
  }

  function updatePlanColumnPickerState() {
    const metrics = planMetricOptions();
    hiddenPlanMetricCodes = normalizeHiddenPlanMetricCodes(metrics, hiddenPlanMetricCodes);
    const hiddenCount = hiddenPlanMetricCodes.size;
    const visibleCount = metrics.length - hiddenCount;

    els.planColumnToggle.disabled = metrics.length === 0;
    // The same hidden set is a set of columns in the table and of rows on the plan board.
    const boardMode = planViewMode === 'board';
    els.planColumnLabel.textContent = t(boardMode ? 'dash.rows' : 'dash.columns');
    els.planColumnToggle.setAttribute(
      'aria-label',
      t(boardMode ? 'dash.rowsButtonAria' : 'dash.columnsButtonAria', { count: hiddenCount }),
    );
    els.planColumnCount.textContent = t('dash.columnsHiddenCount', { count: hiddenCount });
    els.planColumnCount.hidden = hiddenCount === 0;

    els.planColumnList.querySelectorAll('[data-plan-metric-code]').forEach((input) => {
      const hidden = hiddenPlanMetricCodes.has(input.dataset.planMetricCode);
      input.checked = !hidden;
      input.disabled = !hidden && visibleCount <= 1;
    });

    const hideMoneyResult = hideMoneyPlanMetrics(metrics, hiddenPlanMetricCodes);
    els.planColumnsHideMoney.disabled = hideMoneyResult.size === hiddenPlanMetricCodes.size
      && [...hideMoneyResult].every((code) => hiddenPlanMetricCodes.has(code));
    els.planColumnsShowAll.disabled = hiddenCount === 0;
    if (!metrics.length) setPlanColumnPickerOpen(false);
  }

  function renderPlanColumnPicker() {
    const metrics = planMetricOptions();
    hiddenPlanMetricCodes = normalizeHiddenPlanMetricCodes(metrics, hiddenPlanMetricCodes);
    els.planColumnList.innerHTML = metrics
      .map((metric) => `
        <label class="plan-column-option">
          <input
            type="checkbox"
            data-plan-metric-code="${escapeHtml(metric.code)}"
            ${hiddenPlanMetricCodes.has(metric.code) ? '' : 'checked'}
          />
          <span>${escapeHtml(metric.label)}</span>
        </label>
      `)
      .join('');
    updatePlanColumnPickerState();
  }

  function renderCurrentPlanFact() {
    renderPlanFact(filterPlanFactForDisplay(currentPlanFactPayload, hiddenPlanMetricCodes));
  }

  function applyPlanMetricVisibility(nextHiddenCodes) {
    hiddenPlanMetricCodes = nextHiddenCodes;
    renderCurrentPlanFact();
    updatePlanColumnPickerState();
  }

  function chartValue(value) {
    return Number(value || 0);
  }

  function buildStaffPlanChart(canvas, metrics, factToken) {
    const format = metrics[0]?.format || 'number';
    const labels = metrics.map((metric) => metric.label);
    const planData = metrics.map((metric) => chartValue(metric.plan));
    const factData = metrics.map((metric) => chartValue(metric.fact));
    const emptyState = chartEmptyState(labels, [{ data: planData }, { data: factData }]);
    setChartEmptyState(canvas, emptyState);
    if (emptyState) return null;
    return new Chart(canvas, {
      type: 'bar',
      data: {
        labels,
        datasets: [
          {
            label: t('dash.plan'),
            data: planData,
            backgroundColor: chartColor('chart-plan'),
            borderRadius: 4,
          },
          {
            label: t('dash.fact'),
            data: factData,
            backgroundColor: chartColor(factToken),
            borderRadius: 4,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        scales: { y: { beginAtZero: true, ticks: { callback: (value) => formatMetricValue(value, format) } } },
        plugins: {
          tooltip: {
            callbacks: { label: (ctx) => ` ${ctx.dataset.label}: ${formatMetricValue(ctx.parsed.y, format)}` },
          },
        },
      },
    });
  }

  function buildGoodsKpiChart(canvas, goodsKpis) {
    const labels = goodsKpis.map((metric) => metric.label);
    const planData = goodsKpis.map((metric) => chartValue(metric.plan));
    const factData = goodsKpis.map((metric) => chartValue(metric.fact));
    const emptyState = chartEmptyState(labels, [{ data: planData }, { data: factData }]);
    setChartEmptyState(canvas, emptyState);
    if (emptyState) return null;
    return new Chart(canvas, {
      type: 'bar',
      data: {
        labels,
        datasets: [
          {
            label: t('dash.plan'),
            data: planData,
            backgroundColor: chartColor('chart-plan'),
            borderRadius: 4,
          },
          {
            label: t('dash.fact'),
            data: factData,
            backgroundColor: chartColor('chart-3'),
            borderRadius: 4,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        scales: { y: { beginAtZero: true } },
        plugins: {
          tooltip: {
            callbacks: {
              label: (ctx) => ` ${ctx.dataset.label}: ${formatMetricValue(ctx.parsed.y, goodsKpis[ctx.dataIndex]?.format)}`,
              afterBody: (items) => {
                const item = goodsKpis[items[0]?.dataIndex];
                return item ? [t('dash.completionTooltip', { value: formatMetricValue(item.completion_pct, 'percent') })] : [];
              },
            },
          },
        },
      },
    });
  }

  // Draws the plan/fact charts into the canvases renderPlanInsights has already put on the page.
  function drawPlanCharts(staffPlanScaleGroups, goodsKpis) {
    charts.staffPlanGroups.forEach((chart) => chart.destroy());
    charts.staffPlanGroups = [];
    dropChartInstance('goodsKpi');

    staffPlanScaleGroups.forEach((group) => {
      const canvas = document.getElementById(group.canvasId);
      if (!canvas) return;
      const chart = buildStaffPlanChart(canvas, group.metrics, group.color);
      if (chart) charts.staffPlanGroups.push(chart);
    });

    const goodsCanvas = document.getElementById('goods-kpi-chart');
    if (goodsCanvas && goodsKpis.length) charts.goodsKpi = buildGoodsKpiChart(goodsCanvas, goodsKpis);
  }

  function renderPlanInsights(planFact) {
    charts.staffPlanGroups.forEach((chart) => chart.destroy());
    charts.staffPlanGroups = [];
    destroyChart('goodsKpi');
    chartRedraws.delete('planCharts');
    if (!els.planInsights) return;

    // The goods KPI is a branch figure: next to the rows of one level or of chosen people it would describe other people.
    const goodsKpis = planFact?.level_filter || planFact?.staff_filter ? [] : planFact?.goods_kpi_execution || [];
    const selectedStaffPlan = planFact?.selected_staff_plan;
    const panels = [];

    const hasSelectedStaffCharts = Boolean(selectedStaffPlan?.metrics?.length);
    const staffPlanScaleGroups = [];
    if (hasSelectedStaffCharts) {
      const visibleMetrics = selectedStaffPlan.metrics.filter(
        (metric) => (metric.plan !== null && metric.plan !== undefined) || chartValue(metric.fact) !== 0,
      );
      const title = t('dash.planVsFactTitle', { name: selectedStaffPlan.title || t('dash.staffFallbackLower') });
      const meta = escapeHtml(selectedStaffPlan.category_label || '');
      PLAN_SCOPE_ORDER.forEach((scope) => {
        const scopeMetrics = visibleMetrics.filter(
          (metric) => (metric.calculation_scope || 'personal') === scope,
        );
        PLAN_SCALE_GROUPS.forEach((scale) => {
          const groupMetrics = scopeMetrics.filter(
            (metric) => (metric.format || 'number') === scale.format,
          );
          if (!groupMetrics.length) return;
          const heading = escapeHtml(`${title} · ${planScopeLabel(scope)} · ${t(scale.labelKey)}`);
          if (scale.perMetric) {
            const cells = groupMetrics
              .map((metric, index) => {
                const canvasId = `selected-staff-plan-${scope}-${scale.format}-${index}`;
                staffPlanScaleGroups.push({ canvasId, metrics: [metric], color: scale.color });
                return `<div class="chart-box short"><canvas id="${canvasId}"></canvas></div>`;
              })
              .join('');
            panels.push(`
              <div class="panel wide">
                <div class="panel-title"><h2>${heading}</h2><span class="meta">${meta}</span></div>
                <div class="plan-scale-row">${cells}</div>
              </div>
            `);
          } else {
            const canvasId = `selected-staff-plan-${scope}-${scale.format}`;
            staffPlanScaleGroups.push({ canvasId, metrics: groupMetrics, color: scale.color });
            panels.push(`
              <div class="panel wide">
                <div class="panel-title"><h2>${heading}</h2><span class="meta">${meta}</span></div>
                <div class="chart-box short"><canvas id="${canvasId}"></canvas></div>
              </div>
            `);
          }
        });
      });
    }

    // The goods KPI chart repeats the count chart's KPI-group metrics,
    // so only show it in the network/branch view, never for a selected employee.
    if (goodsKpis.length && !selectedStaffPlan) {
      panels.push(`
        <div class="panel wide">
          <div class="panel-title">
            <h2>${t('dash.goodsKpiCompletion')}</h2>
            <span class="meta">${goodsKpis.length} KPI</span>
          </div>
          <div class="chart-box short"><canvas id="goods-kpi-chart"></canvas></div>
        </div>
      `);
    }

    els.planInsights.innerHTML = panels.join('');

    chartRedraws.set('planCharts', () => drawPlanCharts(staffPlanScaleGroups, goodsKpis));
    drawPlanCharts(staffPlanScaleGroups, goodsKpis);
  }

  function readPlanViewMode() {
    try {
      const stored = localStorage.getItem(PLAN_VIEW_KEY);
      return PLAN_VIEW_MODES.includes(stored) ? stored : 'table';
    } catch {
      return 'table';
    }
  }

  function syncPlanViewButtons() {
    els.planViewButtons.forEach((button) => {
      button.setAttribute('aria-pressed', String(button.dataset.planView === planViewMode));
    });
    // The board shows plans only: no "План / факт" heading over it (the pressed "Планы" button names the view).
    els.planFactTitle.hidden = planViewMode === 'board';
  }

  function setPlanViewMode(mode) {
    if (!PLAN_VIEW_MODES.includes(mode) || mode === planViewMode) return;
    planViewMode = mode;
    try {
      localStorage.setItem(PLAN_VIEW_KEY, mode);
    } catch {
      // The choice just is not remembered.
    }
    syncPlanViewButtons();
    updatePlanColumnPickerState();
    if (currentPlanFactPayload) renderCurrentPlanFact();
  }

  function renderPlanBoard(planFact) {
    const { sections } = planBoard(planFact);
    if (!sections.length) return `<div class="empty">${t('dash.noPlanForPeriod')}</div>`;
    const isBranchView = planFact.view_scope === 'staff';
    return sections.map((boardSection) => renderPlanBoardSection(boardSection, isBranchView)).join('');
  }

  // Nothing to take a picture of until a table is on screen (empty period, nothing rendered yet).
  function syncPlanSnapshotButton() {
    els.planSnapshot.hidden = !els.planFactTable.querySelector('table');
  }

  function openPlanSnapshot() {
    // The heading is hidden over the board (the pressed "Планы" button names the view), but the picture has no buttons.
    const heading = els.planFactTitle.textContent.trim();
    const board = planViewMode === 'board';
    // The table's picture is the fact alone, for the period on screen; the board stays as it is.
    const period = currentPlanFactPayload?.period;
    const factPeriod = period?.start && period?.end
      ? (period.start === period.end ? formatDate(period.start) : `${formatDate(period.start)} – ${formatDate(period.end)}`)
      : '';
    const title = board ? `${heading} · ${t('dash.planViewBoard')}` : t('dash.fact');
    const meta = board ? els.planMeta.textContent.trim() : [planScopeText, factPeriod].filter(Boolean).join(' · ');
    openTableSnapshot({
      nodes: [els.planFactTable],
      title,
      meta,
      fileParts: [title, meta],
      trigger: els.planSnapshot,
      prepare: board ? undefined : keepFactRows,
    });
  }

  function renderPlanFact(planFact) {
    const groups = planFact?.groups || [];
    const metrics = planFact?.metrics || [];
    // The board is plan-only: the fact-based diagnostics belong to the table.
    const diagnosticsHtml = planViewMode === 'board' ? '' : renderPlanDiagnostics(planFact?.diagnostics || []);
    const withoutRowsHtml = renderStaffWithoutRowsNote(planFact?.staff_without_rows);
    if (!groups.length && !planFact?.parent_group) {
      renderPlanInsights(null);
      els.planFactTable.innerHTML = `${diagnosticsHtml}<div class="empty">${t('dash.noPlanForPeriod')}</div>${withoutRowsHtml}`;
      els.planMeta.textContent = '';
      syncPlanSnapshotButton();
      return;
    }
    // The charts compare plan with fact; the board is plan-only.
    renderPlanInsights(planViewMode === 'board' ? null : planFact);

    const metricSets = planFact?.metric_sets || {};
    if (planViewMode === 'board') {
      els.planFactTable.innerHTML = renderPlanBoard(planFact) + withoutRowsHtml;
    } else if (planFact?.view_scope === 'staff') {
      const sections = [];
      if (planFact.selected_staff_plan) {
        sections.push(renderSelectedStaffPlanTable(planFact.selected_staff_plan));
      } else {
        if (planFact.parent_group) {
          const branchTitle = planFact.branch?.title || planFact.parent_group.title || t('dash.branch');
          sections.push(renderPlanSection(
            branchTitle,
            [planFact.parent_group],
            metricSets.branch || metrics,
            ['plan-branch', 'dash.jumpBranch'],
          ));
        }
        sections.push(renderMergedStaffSection(groups, metricSets, metrics));
      }

      els.planFactTable.innerHTML = diagnosticsHtml + (
        sections.join('') || `<div class="empty">${t('dash.noStaffForBranch')}</div>`
      ) + withoutRowsHtml;
    } else {
      els.planFactTable.innerHTML = diagnosticsHtml + renderPlanTable(groups, metrics);
    }

    const planPeriod = planFact?.plan_period;
    const planPeriodText = planPeriod ? t('dash.planPeriodMeta', { start: planPeriod.start, end: planPeriod.end }) : '';
    const selectedStaff = planFact?.selected_staff;
    const staffGroup = planFact?.staff_filter;
    const staffText = staffGroup
      ? t('dash.staffGroupScope', { count: formatNumber(staffGroup.staff_count) })
      : selectedStaff?.name || t('dash.staffPlural');
    const scopeText = planFact?.view_scope === 'staff'
      ? `${planFact.branch?.title || (planFact.level_filter || staffGroup ? t('dash.allBranches') : t('dash.branch'))} · ${staffText}`
      : t('dash.networkAndBranches');
    planScopeText = scopeText;
    els.planMeta.textContent = t('dash.planMeta', { scope: scopeText, count: groups.length, period: planPeriodText });
    tableLayout.syncStickyOffsets();
    syncPlanSnapshotButton();
  }

  // The scope (branches, people, levels) rides along on this request and the Overview bundle only.
  function loadPlanFact() {
    const filter = filterEls.plan;
    const retry = () => loadPlanFact();
    return runViewLoad({
      view: 'plan',
      setLoading: (on) => host.setFilterLoading(filter, on),
      fetch: ({ signal }) => host.fetchJson('/dashboard/widget/plan_fact', host.filterParams(filter), { retry, signal }),
      render: (data) => {
        currentPlanFactPayload = data;
        renderPlanColumnPicker();
        renderCurrentPlanFact();
      },
      retry,
    }, host.viewLoadHost());
  }

  function resetForSession() {
    currentPlanFactPayload = null;
    hiddenPlanMetricCodes = new Set();
    setPlanColumnPickerOpen(false);
    renderPlanColumnPicker();
  }


  function bind() {
    els.planViewButtons.forEach((button) => {
      button.addEventListener('click', () => setPlanViewMode(button.dataset.planView));
    });
    els.planSnapshot.addEventListener('click', openPlanSnapshot);
    syncPlanViewButtons();
    updatePlanColumnPickerState();
    els.planColumnToggle.addEventListener('click', () => {
      setPlanColumnPickerOpen(els.planColumnMenu.hidden);
    });
    els.planColumnList.addEventListener('change', (event) => {
      const input = event.target.closest('[data-plan-metric-code]');
      if (!input) return;
      applyPlanMetricVisibility(
        setPlanMetricHidden(
          planMetricOptions(),
          hiddenPlanMetricCodes,
          input.dataset.planMetricCode,
          !input.checked,
        ),
      );
    });
    els.planColumnsHideMoney.addEventListener('click', () => {
      applyPlanMetricVisibility(hideMoneyPlanMetrics(planMetricOptions(), hiddenPlanMetricCodes));
    });
    els.planColumnsShowAll.addEventListener('click', () => {
      applyPlanMetricVisibility(new Set());
    });
    document.addEventListener('click', (event) => {
      if (!els.planColumnPicker.contains(event.target)) setPlanColumnPickerOpen(false);
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && !els.planColumnMenu.hidden) {
        setPlanColumnPickerOpen(false, { restoreFocus: true });
      }
    });
  }

  return { load: loadPlanFact, bind, resetForSession };
}
