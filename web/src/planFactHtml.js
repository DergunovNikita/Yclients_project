// HTML builders of the Plan/fact table, its staff table and the plan board. Pure: a payload goes in, a string comes out.
//
// The fact-only picture (`keepFactRows` in planSnapshot.js) reads three attributes written here: `data-plan-row` on every
// row of `renderPlanGroupRows`, `data-plan-col` on the plan / fact / completion cells of `renderSelectedStaffPlanTable`,
// and `data-fact-title` on its heading. Rename them in both files, or the picture turns into the plan instead of the fact.
import { escapeHtml } from './html.js';
import { t } from './i18n.js';
import { formatMetricValue } from './overviewCards.js';
import { isScheduleAttributionDiagnostic } from './planSettings.js';
import { mergedStaffTable, spansBranches } from './planStaffTable.js';
import { formatNumber } from './reports/format.js';

const PLAN_ROW_TYPES = [
  ['plan', 'dash.plan'],
  ['fact', 'dash.fact'],
  ['remaining', 'dash.remaining'],
  ['completion_pct', 'dash.completionPct'],
];

// `cells` (code -> cell) lets a staff table leave a column empty for a row that does not
// carry it; without it every column reads the group's own metric of that code.
function renderPlanGroupRows(group, metrics, cells = null, { showBranch = false } = {}) {
  const cellsByCode = cells || new Map((group.metrics || []).map((cell) => [cell.code, cell]));
  return PLAN_ROW_TYPES
    .map(([field, labelKey], index) => `
      <tr data-plan-row="${field}">
        ${
          index === 0
            ? `<th class="branch-cell" rowspan="${PLAN_ROW_TYPES.length}">${escapeHtml(group.title)}${
              group.fired ? `<span class="branch-cell-sub">${escapeHtml(t('dash.staffFired'))}</span>` : ''
            }${
              showBranch && group.company_title
                ? `<span class="branch-cell-sub">${escapeHtml(group.company_title)}</span>`
                : ''
            }</th>`
            : ''
        }
        <td class="row-label">${t(labelKey)}</td>
        ${metrics
          .map((metric) => {
            const cell = cellsByCode.get(metric.code);
            if (cells && !cell) {
              return `<td class="number plan-cell-empty" data-metric="${escapeHtml(metric.code)}">—</td>`;
            }
            const format = field === 'completion_pct' ? 'percent' : metric.format;
            const statusClass = field === 'completion_pct'
              ? ` metric-status ${escapeHtml(cell?.status || 'no-plan')}`
              : '';
            return `<td class="number${statusClass}" data-metric="${escapeHtml(metric.code)}">${escapeHtml(formatMetricValue(cell?.[field], format))}</td>`;
          })
          .join('')}
      </tr>
    `)
    .join('');
}

function recordsMarkHtml() {
  return `<sup class="plan-mark" title="${escapeHtml(t('dash.scopeAdministratorRecordsHint'))}">*</sup>`;
}

function renderPlanTableShell(metrics, bodyHtml) {
  return `
    <div class="table-scroll">
      <table class="plan-table">
        <thead>
          <tr>
            <th>${t('dash.dimension')}</th>
            <th>${t('dash.metric')}</th>
            ${metrics.map((metric) => `<th class="number" data-metric="${escapeHtml(metric.code)}">${escapeHtml(metric.label)}</th>`).join('')}
          </tr>
        </thead>
        <tbody>${bodyHtml}</tbody>
      </table>
    </div>
  `;
}

export function renderPlanTable(groups, metrics) {
  return renderPlanTableShell(metrics, groups.map((group) => renderPlanGroupRows(group, metrics)).join(''));
}

function jumpAttrs(key, labelKey) {
  return `data-jump-target="${key}" data-jump-label="${escapeHtml(t(labelKey))}"`;
}

function planScopeHintHtml(scope) {
  const key = PLAN_SCOPE_HINT_KEYS[scope];
  return key ? `<p class="plan-section-hint">${escapeHtml(t(key))}</p>` : '';
}

export function renderPlanSection(title, groups, metrics, jump = null) {
  if (!groups.length || !metrics.length) return '';
  return `
    <section class="plan-section" ${jump ? jumpAttrs(...jump) : ''}>
      <div class="plan-section-title">
        <h3>${escapeHtml(title)}</h3>
      </div>
      ${renderPlanTable(groups, metrics)}
    </section>
  `;
}

export const PLAN_SCOPE_ORDER = ['personal', 'administrator_records'];

// What the administrator-only scope counts differs from "personal": say it under the title.
const PLAN_SCOPE_HINT_KEYS = {
  administrator_records: 'dash.scopeAdministratorRecordsHint',
};

export function planScopeLabel(scope) {
  const labels = {
    personal: t('dash.scopePersonal'),
    administrator_records: t('dash.scopeAdministratorRecords'),
  };
  return labels[scope] || labels.personal;
}

const STAFF_BLOCK_LABEL_KEYS = {
  barber: 'dash.barbers',
  administrator: 'dash.administrators',
  unknown: 'dash.staffUncategorized',
  network: 'dash.planBoardBranches',
};

const STAFF_BLOCK_JUMPS = {
  barber: ['plan-barbers', 'dash.jumpBarbers'],
  administrator: ['plan-admins', 'dash.jumpAdmins'],
};

// Barbers and administrators share one table (sub-header rows tell them apart). The administrators' records-credited
// cells (visits, OPZ, extra services) sit in the same columns; the starred sub-header and the footnote say they are credited differently.
export function renderMergedStaffSection(groups, metricSets, metrics) {
  const { columns, blocks } = mergedStaffTable({ groups, metrics, metricSets });
  if (!blocks.length || !columns.length) return '';
  const showBranch = spansBranches(groups);
  const staffCount = blocks.reduce((total, block) => total + block.groups.length, 0);
  const body = blocks
    .map((block) => {
      const jump = STAFF_BLOCK_JUMPS[block.category];
      const label = t(STAFF_BLOCK_LABEL_KEYS[block.category]);
      const mark = block.hasRecordsCells ? recordsMarkHtml() : '';
      return `
        <tr class="plan-subheader">
          <th colspan="${columns.length + 2}" ${jump ? jumpAttrs(...jump) : ''}>
            <span class="plan-subheader-label">${escapeHtml(label)}${mark} · ${escapeHtml(t('dash.staffCount', { count: block.groups.length }))}</span>
          </th>
        </tr>
        ${block.groups.map((row) => renderPlanGroupRows(row.group, columns, row.cells, { showBranch })).join('')}
      `;
    })
    .join('');
  const footnote = blocks.some((block) => block.hasRecordsCells)
    ? `<p class="plan-footnote">* ${escapeHtml(t('dash.scopeAdministratorRecordsHint'))}</p>`
    : '';
  return `
    <section class="plan-section">
      <div class="plan-section-title">
        <h3>${escapeHtml(t('dash.staffTitle'))}</h3>
        <span class="meta">${escapeHtml(t('dash.staffCount', { count: staffCount }))}</span>
      </div>
      ${renderPlanTableShell(columns, body)}
      ${footnote}
    </section>
  `;
}

export function renderSelectedStaffPlanTable(staffPlan) {
  if (!staffPlan?.metrics?.length) return '';
  const title = t('dash.staffPlanTitle', {
    name: staffPlan.title || t('dash.staffFallbackLower'),
  });
  const factTitle = t('dash.staffFactTitle', {
    name: staffPlan.title || t('dash.staffFallbackLower'),
  });
  return PLAN_SCOPE_ORDER.map((scope) => {
    const metrics = staffPlan.metrics.filter(
      (metric) => (metric.calculation_scope || 'personal') === scope,
    );
    if (!metrics.length) return '';
    return `
      <section class="plan-section">
        <div class="plan-section-title">
          <h3 data-fact-title="${escapeHtml(`${factTitle} · ${planScopeLabel(scope)}`)}">${escapeHtml(`${title} · ${planScopeLabel(scope)}`)}</h3>
          <span class="meta">${escapeHtml([staffPlan.category_label, staffPlan.fired ? t('dash.staffFired') : ''].filter(Boolean).join(' · '))}</span>
        </div>
        ${planScopeHintHtml(scope)}
        <div class="table-scroll staff-plan-scroll">
          <table>
            <thead>
              <tr>
                <th>KPI</th>
                <th class="number" data-plan-col="plan">${t('dash.plan')}</th>
                <th class="number" data-plan-col="fact">${t('dash.fact')}</th>
                <th class="number" data-plan-col="completion_pct">${t('dash.completionPct')}</th>
              </tr>
            </thead>
            <tbody>
              ${metrics.map((metric) => `
                <tr>
                  <td>${escapeHtml(metric.label)}</td>
                  <td class="number" data-plan-col="plan">${escapeHtml(formatMetricValue(metric.plan, metric.format))}</td>
                  <td class="number" data-plan-col="fact">${escapeHtml(formatMetricValue(metric.fact, metric.format))}</td>
                  <td class="number metric-status ${escapeHtml(metric.status || 'no-plan')}" data-plan-col="completion_pct">
                    ${escapeHtml(formatMetricValue(metric.completion_pct, 'percent'))}
                  </td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        </div>
      </section>
    `;
  }).join('');
}

export function renderPlanDiagnostics(diagnostics) {
  if (!diagnostics?.length) return '';
  return `
    <div class="plan-diagnostics">
      ${diagnostics
        .map((item) => {
          const scheduleCoverage = isScheduleAttributionDiagnostic(item.code);
          const details = scheduleCoverage
            ? [
                t('dash.diagnosticRequiredPeriod', {
                  start: item.required_start,
                  end: item.required_end,
                }),
                item.covered_start && item.covered_end
                  ? t('dash.diagnosticCoveredPeriod', {
                      start: item.covered_start,
                      end: item.covered_end,
                    })
                  : t('dash.diagnosticNoCoverage'),
              ]
            : [
                t('dash.diagnosticBarbers', { count: formatNumber(item.barber_clients_fact) }),
                t('dash.diagnosticAdmins', { count: formatNumber(item.administrator_clients_fact) }),
              ];
          let message = item.message || t('dash.dataCheck');
          if (item.code === 'staff_schedule_coverage') {
            message = t('dash.scheduleCoverageWarning', { branch: item.company_title || '' });
          } else if (item.code === 'appointment_timestamp_coverage') {
            message = t('dash.timestampCoverageWarning', { branch: item.company_title || '' });
          } else if (item.code === 'admin_barber_clients_mismatch') message = t('dash.adminBarberClientsMismatch');
          return `
            <div class="diagnostic warning">
              <strong>${escapeHtml(message)}</strong>
              <span>${escapeHtml(details.join(' · '))}</span>
            </div>
          `;
        })
        .join('')}
    </div>
  `;
}

function formatPlanRule(rule) {
  return t('dash.planBoardRuleValue', { pct: formatMetricValue(rule, 'percent') });
}

export function renderPlanBoardSection(boardSection, isBranchView) {
  const title = t(STAFF_BLOCK_LABEL_KEYS[boardSection.key]);
  const columnTitle = (column) => (column.isTotal && isBranchView ? t('dash.planBoardTotal') : column.title);
  const columnHeadHtml = (column) => `${escapeHtml(columnTitle(column))}${
    column.fired ? `<span class="branch-cell-sub">${escapeHtml(t('dash.staffFired'))}</span>` : ''
  }${
    column.branch ? `<span class="branch-cell-sub">${escapeHtml(column.branch)}</span>` : ''
  }`;
  const cellClass = (column, extra = '') => `number${column.isTotal ? ' plan-board-total' : ''}${extra}`;
  const rows = boardSection.rows
    .map((row) => `
      <tr>
        <th class="board-metric" scope="row">${escapeHtml(row.metric.label)}</th>
        ${boardSection.showRule
          ? `<td class="plan-board-rule">${row.rule === null ? '' : escapeHtml(formatPlanRule(row.rule))}</td>`
          : ''}
        ${row.values
          .map((value, index) => {
            const column = boardSection.columns[index];
            if (value === null) return `<td class="${cellClass(column, ' plan-cell-empty')}">—</td>`;
            const mark = row.weighted[index]
              ? `<sup class="plan-mark" title="${escapeHtml(t('dash.planBoardWeightedNote'))}">*</sup>`
              : '';
            return `<td class="${cellClass(column)}">${escapeHtml(formatMetricValue(value, row.metric.format))}${mark}</td>`;
          })
          .join('')}
      </tr>
    `)
    .join('');
  return `
    <section class="plan-section" data-jump-target="plan-board-${boardSection.key}" data-jump-label="${escapeHtml(title)}">
      <div class="plan-section-title">
        <h3>${escapeHtml(title)}</h3>
      </div>
      <div class="table-scroll">
        <table class="plan-table plan-board">
          <thead>
            <tr>
              <th>${t('dash.planBoardMetric')}</th>
              ${boardSection.showRule ? `<th>${t('dash.planBoardRule')}</th>` : ''}
              ${boardSection.columns
                .map((column) => `<th class="${cellClass(column)}">${columnHeadHtml(column)}</th>`)
                .join('')}
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
      ${boardSection.hasWeighted ? `<p class="plan-footnote">${escapeHtml(t('dash.planBoardWeightedNote'))}</p>` : ''}
    </section>
  `;
}

// Chosen people with no plan and no visits in the period have no row; name them instead of dropping them silently.
export function renderStaffWithoutRowsNote(people) {
  if (!people?.length) return '';
  const names = people
    .map((person) => {
      const name = person.name || `#${person.staff_id}`;
      return person.fired ? `${name} · ${t('dash.staffFired')}` : name;
    })
    .join(', ');
  return `<p class="plan-footnote">${escapeHtml(t('dash.staffWithoutRows', { names }))}</p>`;
}
