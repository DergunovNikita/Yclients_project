// The Overview render: the cards, the scope blocks, the four charts and the two tables of one /dashboard/bundle payload.
// main.js owns the page (the period controls, the loading, the state this reads); this module owns the drawing and
// reaches the page only through `host`.
import { Chart } from 'chart.js';

import { apiKey } from './dashboardApi.js';
import { chartColor } from './chartTheme.js';
import { escapeHtml } from './html.js';
import { t } from './i18n.js';
import { idListParam, selectedValues } from './multiSelect.js';
import {
  administratorCards,
  appointmentsCards,
  cardsHtml,
  clientsCards,
  kpiCards,
  revenueCards,
  servicesCards,
  staffBranchCards,
  usesAdministratorSchedule,
  visitCards,
} from './overviewCards.js';
import { canOpenReportGroup } from './permissions.js';
import { formatDate, formatMoney, formatNumber, formatValue } from './reports/format.js';
import { reportSearchParams } from './reports/filters.js';
import { canPickLevel, levelReportParams } from './staffLevels.js';

/**
 * Build it where the page may already read the DOM: the OPZ chart's home (its parent in the Appointments section)
 * is read here, before the first render moves the panel anywhere.
 *
 * @param els        the overview elements of the page (cards, scope blocks, charts, tables, meta lines)
 * @param filterEls  the filter controls of the page; only `overview` is read (period, branch and staff selects)
 * @param host       currentUser() and overviewPreset() (getters: the page reassigns both), staffItems(filter) (the last
 *                   staff list a filter received)
 * @param chartKit   the page's shared chart registry (`createChartKit()`): the Plan/fact charts live in it too
 * @returns renderBundle (draws one payload), renderServicesTable and renderExtraServicesTable (also called with []
 *          before the first payload)
 */
export function createOverviewRenderer({ els, filterEls, host, chartKit }) {
  const { charts, chartRedraws, destroyChart, chartIsEmpty } = chartKit;

  function setOverviewSectionHidden(section, hidden) {
    document.querySelectorAll(`[data-overview-section="${section}"]`).forEach((node) => {
      node.hidden = hidden;
    });
  }

  function applyFinancialVisibility(summary) {
    const financialsHidden = Boolean(summary?.financials_hidden);
    // An administrator's sections by master contradict his own block: he is rarely the master of a visit.
    const administrator = usesAdministratorSchedule(summary);
    setOverviewSectionHidden('revenue', financialsHidden || administrator);
    // Without the revenue metric the section keeps its count cards (services and goods sold); the panels below them
    // are all money (charts and tables of revenue), so they go, and a section left with no card goes entirely.
    setOverviewSectionHidden('services', administrator || (financialsHidden && !servicesCards(summary).cards.length));
    els.servicesDetails.hidden = financialsHidden;
    setOverviewSectionHidden('appointments', administrator);
    setOverviewSectionHidden('clients', administrator);
    els.kpi.hidden = administrator;
  }

  // `levelFilter` is the summary's `level_filter`: under it only a report that can filter by role gets a link, and
  // it carries the role. Null means no link at all.
  function overviewReportUrl(reportId, levelFilter) {
    const levelParams = levelReportParams(reportId, levelFilter);
    if (!levelParams) return null;
    const filter = filterEls.overview;
    const params = reportSearchParams({
      ...levelParams,
      start_date: filter.start.value,
      end_date: filter.end.value,
      company_ids: idListParam(selectedValues(filter.branch)),
      staff_ids: idListParam(selectedValues(filter.staff)),
      granularity: 'month',
      // The report recomputes the same new/repeat deltas, so it has to measure against the
      // same baseline as the card that links to it.
      period_preset: host.overviewPreset(),
    });
    return `/reports/${encodeURIComponent(reportId)}?${params.toString()}`;
  }

  function renderCards(target, cards) {
    target.innerHTML = cardsHtml(cards);
  }

  function renderKpi(summary) {
    renderCards(els.kpi, kpiCards(summary));
  }

  // Where the OPZ chart lives when the Appointments section is not shown (an administrator selected).
  const opzChartHome = els.opzChartPanel.parentElement;

  // A role filter names its group where a chosen person would be named; the server never combines it with a person.
  function renderGroupScope(title, description) {
    els.staffPersonalScope.hidden = false;
    els.staffPersonalScope.removeAttribute('data-jump-target');
    els.staffAdminMetrics.hidden = true;
    els.staffAdminOpz.hidden = true;
    opzChartHome.appendChild(els.opzChartPanel);
    els.staffPersonalTitle.textContent = title;
    els.staffPersonalDescription.textContent = description;
  }

  function renderLevelScope(levelFilter) {
    renderGroupScope(
      t('dash.levelScope', {
        title: (levelFilter.titles || []).join(', ') || t('dash.level'),
        count: formatNumber(levelFilter.staff_count ?? 0),
      }),
      // An administrator has almost no visits as a master, so the numbers say little about them: point to Plan/fact.
      t(levelFilter.includes_administrators ? 'dash.levelScopeAdministratorsDescription' : 'dash.levelScopeDescription'),
    );
  }

  // Several chosen people are one group, as a role is: the title counts them, the server's echo says how many it found.
  function renderStaffGroupScope(staffFilter, chosenCount) {
    renderGroupScope(
      t('dash.staffGroupScope', { count: formatNumber(staffFilter?.staff_count ?? chosenCount) }),
      t('dash.staffGroupScopeDescription'),
    );
  }

  // A personal account on an administrator row is clamped to it without choosing it: the server answers in administrator mode and
  // the page names them from the one row their list holds. `null` for everyone else (a chosen person comes from the select).
  function personalAdministratorName(summary) {
    if (canPickLevel(host.currentUser()) || !usesAdministratorSchedule(summary)) return null;
    const rows = host.staffItems(filterEls.overview) || [];
    return rows.length === 1 ? rows[0].name : t('dash.worker');
  }

  function renderStaffPersonalScope(summary) {
    const selectedOptions = Array.from(filterEls.overview.staff.selectedOptions);
    // A group the server clamps a personal role to (its own rows in several branches) is not a choice: no «chosen» title.
    if (selectedOptions.length > 1) {
      renderStaffGroupScope(summary.staff_filter, selectedOptions.length);
      return;
    }
    const selectedOption = selectedOptions[0];
    const ownName = selectedOption ? null : personalAdministratorName(summary);
    const hasSelectedStaff = Boolean(selectedOption) || ownName !== null;
    if (!hasSelectedStaff && summary.level_filter) {
      renderLevelScope(summary.level_filter);
      return;
    }
    const administrator = hasSelectedStaff && usesAdministratorSchedule(summary);
    els.staffPersonalScope.hidden = !hasSelectedStaff;
    // The block gets a jump-nav entry only when it holds cards; for a barber it is a heading over the sections below.
    if (administrator) els.staffPersonalScope.setAttribute('data-jump-target', 'overview-personal');
    else els.staffPersonalScope.removeAttribute('data-jump-target');
    els.staffAdminMetrics.hidden = !administrator;
    els.staffAdminOpz.hidden = !administrator;
    (administrator ? els.staffAdminOpz : opzChartHome).appendChild(els.opzChartPanel);
    if (!hasSelectedStaff) return;
    const name = selectedOption?.dataset.name || ownName || t('dash.worker');
    els.staffPersonalTitle.textContent = t(administrator ? 'dash.administratorMetricsTitle' : 'dash.personalMetricsTitle', {
      name,
    });
    els.staffPersonalDescription.textContent = t(
      administrator ? 'dash.administratorMetricsDescription' : 'dash.personalMetricsDescription',
    );
    if (!administrator) return;
    const { cards, columnCount } = administratorCards(summary);
    els.staffAdminMetrics.style.setProperty('--metric-columns', String(columnCount));
    renderCards(els.staffAdminMetrics, cards);
  }

  function renderStaffBranchMetrics(summary) {
    const isBranchScope = usesAdministratorSchedule(summary);
    const detailsParent = isBranchScope && !summary.financials_hidden
      ? els.staffBranchDetails
      : els.servicesSection;
    if (els.servicesDetails.parentElement !== detailsParent) {
      detailsParent.appendChild(els.servicesDetails);
    }
    els.staffBranchScope.hidden = !isBranchScope;
    // The branch's extras during his shifts would contradict the ones credited to him in his personal block.
    els.extraServicesTable.closest('.panel').hidden = isBranchScope;
    if (!isBranchScope) {
      renderCards(els.staffBranchMetrics, []);
      return;
    }

    const selectedStaff = filterEls.overview.staff.selectedOptions[0]?.dataset.name
      || personalAdministratorName(summary)
      || t('dash.worker');
    els.staffBranchTitle.textContent = t('dash.branchShiftMetricsTitle', { name: selectedStaff });
    renderCards(els.staffBranchMetrics, staffBranchCards(summary));
  }

  function renderRevenueMetrics(summary) {
    renderCards(els.revenueMetrics, revenueCards(summary));
  }

  function renderServicesMetrics(summary) {
    const { cards, columnCount } = servicesCards(summary);
    els.servicesMetrics.style.setProperty('--metric-columns', String(columnCount));
    renderCards(els.servicesMetrics, cards);
  }

  function renderVisitMetrics(summary) {
    const cards = visitCards(summary);
    els.visitMetrics.style.setProperty('--metric-columns', String(Math.max(4, cards.length)));
    renderCards(els.visitMetrics, cards);
  }

  function renderClientsMetrics(summary) {
    // The cards link to a clients report; a role the owner shut that group for gets the cards without the dead link.
    const linkOpens = canOpenReportGroup(host.currentUser(), Boolean(apiKey) && !host.currentUser(), 'clients');
    renderCards(
      els.clientsMetrics,
      clientsCards(summary, (reportId) => (linkOpens ? overviewReportUrl(reportId, summary.level_filter) : null)),
    );
  }

  function renderAppointmentsMetrics(summary) {
    const { cards, notice } = appointmentsCards(summary);
    renderCards(els.appointmentsMetrics, cards);
    els.appointmentsWarning.textContent = notice;
    els.appointmentsWarning.classList.toggle('visible', Boolean(notice));
  }

  function renderRevenueChart(daily) {
    destroyChart('revenue');
    chartRedraws.set('revenue', () => renderRevenueChart(daily));
    if (chartIsEmpty('revenue', els.revenueChart, daily.map((item) => item.date), [{ data: daily.map((item) => item.revenue) }])) return;
    charts.revenue = new Chart(els.revenueChart, {
      type: 'line',
      data: {
        labels: daily.map((item) => item.date),
        datasets: [
          {
            label: t('dash.revenue'),
            data: daily.map((item) => item.revenue),
            borderColor: chartColor('chart-1'),
            backgroundColor: chartColor('chart-fill'),
            fill: true,
            tension: 0.28,
            pointRadius: 2,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        scales: {
          y: {
            beginAtZero: true,
            ticks: { callback: (value) => formatMoney(value).replace(' ₽', '') },
          },
        },
        plugins: {
          tooltip: {
            callbacks: { label: (ctx) => ` ${formatMoney(ctx.parsed.y)}` },
          },
        },
      },
    });
  }

  function renderAppointmentsChart(daily) {
    destroyChart('appointments');
    chartRedraws.set('appointments', () => renderAppointmentsChart(daily));
    if (chartIsEmpty('appointments', els.appointmentsChart, daily.map((item) => item.date), [{ data: daily.map((item) => item.appointments) }])) return;
    charts.appointments = new Chart(els.appointmentsChart, {
      type: 'bar',
      data: {
        labels: daily.map((item) => item.date),
        datasets: [
          {
            label: t('dash.appointments'),
            data: daily.map((item) => item.appointments),
            backgroundColor: chartColor('chart-2'),
            borderRadius: 4,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        scales: { y: { beginAtZero: true } },
      },
    });
  }

  function renderOpzChart(daily) {
    destroyChart('opz');
    chartRedraws.set('opz', () => renderOpzChart(daily));
    if (chartIsEmpty('opz', els.opzChart, daily.map((item) => item.date), [
      { data: daily.map((item) => item.opz_qty || 0) },
      { data: daily.map((item) => item.opz_pct || 0) },
    ])) return;
    charts.opz = new Chart(els.opzChart, {
      type: 'bar',
      data: {
        labels: daily.map((item) => item.date),
        datasets: [
          {
            label: t('dash.cardOpzQty'),
            data: daily.map((item) => item.opz_qty || 0),
            backgroundColor: chartColor('chart-opz-bar'),
            borderRadius: 4,
            yAxisID: 'y',
          },
          {
            type: 'line',
            label: t('dash.completedVisitShare'),
            data: daily.map((item) => item.opz_pct || 0),
            borderColor: chartColor('chart-opz-line'),
            backgroundColor: chartColor('chart-opz-line'),
            tension: 0.25,
            pointRadius: 2,
            yAxisID: 'y1',
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          tooltip: {
            callbacks: {
              // The share is a percent with one decimal ("33,3%"), the count a whole number.
              label: (ctx) => ` ${ctx.dataset.label}: ${formatValue(ctx.parsed.y, ctx.dataset.yAxisID === 'y1' ? 'percent' : 'number')}`,
            },
          },
        },
        scales: {
          y: { beginAtZero: true, title: { display: true, text: t('dash.opzShort') } },
          y1: {
            beginAtZero: true,
            position: 'right',
            grid: { drawOnChartArea: false },
            ticks: { callback: (value) => `${formatNumber(value)}%` },
            title: { display: true, text: '%' },
          },
        },
      },
    });
  }

  function renderServicesChart(services) {
    destroyChart('services');
    chartRedraws.set('services', () => renderServicesChart(services));
    if (chartIsEmpty(
      'services',
      els.servicesChart,
      services.map((item) => item.title || item.service_id),
      [{ data: services.map((item) => item.revenue) }],
    )) return;
    charts.services = new Chart(els.servicesChart, {
      type: 'bar',
      data: {
        labels: services.map((item) => item.title || t('dash.serviceFallback', { id: item.service_id || '' })),
        datasets: [
          {
            label: t('dash.revenue'),
            data: services.map((item) => item.revenue),
            backgroundColor: chartColor('chart-3'),
            borderRadius: 4,
          },
        ],
      },
      options: {
        indexAxis: 'y',
        responsive: true,
        maintainAspectRatio: false,
        scales: {
          x: {
            beginAtZero: true,
            ticks: { callback: (value) => formatMoney(value).replace(' ₽', '') },
          },
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: { label: (ctx) => ` ${formatMoney(ctx.parsed.x)}` },
          },
        },
      },
    });
  }

  function renderServicesTable(services) {
    if (!services.length) {
      els.servicesTable.innerHTML = `<div class="empty">${escapeHtml(t('dash.noServicesForPeriod'))}</div>`;
      return;
    }

    els.servicesTable.innerHTML = `
      <table>
        <thead>
          <tr>
            <th>${escapeHtml(t('dash.service'))}</th>
            <th class="number">${escapeHtml(t('dash.sold'))}</th>
            <th class="number">${escapeHtml(t('dash.revenue'))}</th>
          </tr>
        </thead>
        <tbody>
          ${services
            .map(
              (item) => `
                <tr>
                  <td>${escapeHtml(item.title || t('dash.serviceFallback', { id: item.service_id || '' }))}</td>
                  <td class="number">${formatNumber(item.sold)}</td>
                  <td class="number">${formatMoney(item.revenue)}</td>
                </tr>
              `,
            )
            .join('')}
        </tbody>
      </table>
    `;
  }

  function renderExtraServicesTable(services) {
    if (!services.length) {
      els.extraServicesTable.innerHTML = `<div class="empty">${escapeHtml(t('dash.noExtraServicesForPeriod'))}</div>`;
      return;
    }

    els.extraServicesTable.innerHTML = `
      <div class="table-box-scroll extra-services-scroll">
      <table>
        <thead>
          <tr>
            <th>${escapeHtml(t('dash.extraService'))}</th>
            <th class="number">${escapeHtml(t('dash.doneCount'))}</th>
            <th class="number">${escapeHtml(t('dash.branchesCount'))}</th>
            <th class="number">${escapeHtml(t('dash.revenue'))}</th>
          </tr>
        </thead>
        <tbody>
          ${services
            .map(
              (item) => `
                <tr>
                  <td>${escapeHtml(item.title || t('dash.serviceFallback', { id: item.service_id || '' }))}</td>
                  <td class="number">${formatNumber(item.sold)}</td>
                  <td class="number">${formatNumber(item.branch_count)}</td>
                  <td class="number">${formatMoney(item.revenue)}</td>
                </tr>
              `,
            )
            .join('')}
        </tbody>
      </table>
      </div>
    `;
  }

  // Which window the deltas are measured against depends on the preset, and the same dates
  // picked two ways can land on two different baselines — so show it rather than let the
  // reader guess.
  function renderCompareNote(summary) {
    const note = els.compareNote;
    if (!note) return;
    const previous = summary?.previous_period;
    note.hidden = !previous;
    note.textContent = previous
      ? t('dash.overviewCompareNote', {
        start: formatDate(previous.start),
        end: formatDate(previous.end),
      })
      : '';
  }

  function renderBundle(bundle) {
    const {
      summary,
      revenue_daily: daily = [],
      top_services: services = [],
      extra_services: extraServices = [],
    } = bundle;
    applyFinancialVisibility(summary);
    renderCompareNote(summary);
    renderStaffPersonalScope(summary);
    renderKpi(summary);
    renderStaffBranchMetrics(summary);
    renderVisitMetrics(summary);
    renderClientsMetrics(summary);
    if (summary.financials_hidden) {
      renderRevenueMetrics({});
      renderServicesMetrics(summary);
      destroyChart('revenue');
      destroyChart('services');
      renderServicesTable([]);
      renderExtraServicesTable([]);
    } else {
      renderRevenueMetrics(summary);
      renderServicesMetrics(summary);
      renderRevenueChart(daily);
      renderServicesChart(services.slice(0, 8));
      renderServicesTable(services);
      renderExtraServicesTable(extraServices);
    }
    renderAppointmentsMetrics(summary);
    renderAppointmentsChart(daily);
    renderOpzChart(daily);

    els.periodLabel.textContent = t('dash.subhead');
    els.revenueMeta.textContent = summary.financials_hidden ? '' : t('dash.daysCount', { count: daily.length });
    const appointmentsBreakdown = summary.appointments_breakdown || {};
    els.appointmentsMeta.textContent = appointmentsBreakdown.source_status === 'ready' || appointmentsBreakdown.source_status === 'local'
      ? t('dash.appointmentsCount', { count: formatNumber(appointmentsBreakdown.total) })
      : t('dash.noExactData');
    els.servicesMeta.textContent = t('dash.servicesCount', { count: services.length });
    const revenue = summary.revenue || {};
    els.extraServicesMeta.textContent = summary.financials_hidden
      ? ''
      : t('dash.doneMeta', { count: formatNumber(revenue.extra_service_count) });
    els.tableMeta.textContent = summary.financials_hidden
      ? ''
      : t('dash.totalMoneyMeta', { value: formatMoney(revenue.total) });
  }

  return { renderBundle, renderServicesTable, renderExtraServicesTable };
}
