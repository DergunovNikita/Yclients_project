import assert from 'node:assert/strict';
import test from 'node:test';

// The cards are built in Russian: pin the locale before anything loads.
globalThis.localStorage = { getItem: () => 'ru' };

const { SUMMARIES } = await import('./fixtures/overview-summaries.mjs');
const cards = await import('../src/overviewCards.js');
const { t } = await import('../src/i18n.js');

const label = (name) => t(`dash.card${name}`);
const reportUrl = (id) => `/reports/${id}?stub`;

test('metricCard picks label and hint by name and a delta by what it is given', () => {
  const withChange = cards.metricCard('TotalRevenue', { value: '1 ₽', change: 5 });
  assert.equal(withChange.label, label('TotalRevenue'));
  assert.equal(withChange.deltaValue, 5);
  assert.match(withChange.delta, /\+5%/);

  const withNote = cards.metricCard('GoodsRevenueShare', { value: '3%', note: 'of total' });
  assert.equal(withNote.delta, 'of total');
  assert.equal(withNote.deltaValue, null);

  const bare = cards.metricCard('BranchShiftClients', { value: '7' });
  assert.equal('delta' in bare, false);
  assert.equal('present' in bare, false);

  const linked = cards.metricCard('NewClients', { value: '1', change: null, href: '/r', action: 'Open' });
  assert.equal(linked.href, '/r');
  assert.equal(linked.action, 'Open');
  assert.equal('delta' in linked, false);
});

test('a missing percent is "was 0" for a non-zero value, nothing for a zero one, and a real percent stays a percent', () => {
  const delta = (options) => cards.metricCard('TotalRevenue', { value: 'x', ...options });

  assert.equal(delta({ change: null, current: 150 }).delta, t('dash.changeFromZero'));
  assert.equal(delta({ change: null, current: 150 }).deltaValue, null);
  assert.equal('delta' in delta({ change: null, current: 0 }), false);
  assert.equal('delta' in delta({ change: null, current: null }), false);
  assert.equal('delta' in delta({ change: undefined, current: undefined }), false);
  assert.match(delta({ change: 12.5, current: 150 }).delta, /\+12,5%/);
  assert.match(delta({ change: 0, current: 150 }).delta, /^0%/);

  // A summary that carries the previous value tells a zero base from an unknown one.
  assert.equal(delta({ change: null, current: 4, previous: 0 }).delta, t('dash.changeFromZero'));
  assert.equal('delta' in delta({ change: null, current: 4, previous: null }), false);
  assert.equal('delta' in delta({ change: null, current: 4, previous: 3 }), false);
});

test("an administrator's cards read the previous value from his block", () => {
  const summary = {
    ...SUMMARIES.adminSchedule,
    administrator_personal: {
      staff_id: 1,
      company_id: 1,
      opz_manual_qty: 0,
      metrics: {
        cosmo_sum: { value: 5000, previous_value: 0, change_pct: null },
        clients: { value: 0, previous_value: 0, change_pct: null },
        opz_qty: { value: 3, previous_value: null, change_pct: null },
        opz_pct: { value: 10, previous_value: 5, change_pct: 100 },
      },
    },
  };
  const byLabel = Object.fromEntries(cards.administratorCards(summary).cards.map((card) => [card.label, card]));
  assert.equal(byLabel[label('AdminCosmoSum')].delta, t('dash.changeFromZero'));
  assert.equal('delta' in byLabel[label('AdminClients')], false);
  assert.equal('delta' in byLabel[label('OpzQty')], false);
  assert.match(byLabel[label('OpzPct')].delta, /\+100%/);
});

test('the OPZ split cards carry the count line and the other cards do not', () => {
  const visit = cards.visitCards(SUMMARIES.full);
  const byLabel = Object.fromEntries(visit.map((card) => [card.label, card]));
  assert.equal(byLabel[label('OpzFirstVisit')].count, t('dash.opzOfVisitsOther', { qty: '6', visits: '125' }));
  assert.equal(byLabel[label('OpzRepeatVisit')].count, t('dash.opzOfVisitsOther', { qty: '49', visits: '717' }));
  assert.equal(visit.filter((card) => 'count' in card).length, 2);
  assert.equal('count' in byLabel[label('OpzQty')], false);
});

test('the count line follows the Russian number agreement and is left out without counts', () => {
  const withVisits = (visits) => cards.visitCards({
    visit_metrics: { opz_first_visit_qty: 1, first_visits: visits, opz_repeat_visit_qty: 0, repeat_visits: 0 },
  })[2].count;
  assert.equal(withVisits(21), t('dash.opzOfVisitsOne', { qty: '1', visits: '21' }));
  assert.equal(withVisits(22), t('dash.opzOfVisitsOther', { qty: '1', visits: '22' }));
  assert.equal(withVisits(11), t('dash.opzOfVisitsOther', { qty: '1', visits: '11' }));
  assert.equal(withVisits(0), t('dash.opzOfVisitsOther', { qty: '1', visits: '0' }));
  assert.equal('count' in cards.visitCards({ visit_metrics: {} })[2], false);
});

test('the visit row is the four OPZ cards for everyone; extra services per visit lives in the services section only', () => {
  const labels = (summary) => cards.visitCards(summary).map((card) => card.label);
  assert.deepEqual(labels(SUMMARIES.full), labels(SUMMARIES.adminSchedule));
  assert.equal(labels(SUMMARIES.full).length, 4);
  assert.equal(labels(SUMMARIES.full).some((text) => text === label('ExtraServicesPerAppointment')), false);
  const services = cards.servicesCards(SUMMARIES.full).cards.map((card) => card.label);
  assert.equal(services.filter((text) => text === label('ExtraServicesPerAppointment')).length, 1);
});

const labelsOf = (list) => list.map((card) => card.label);

test("an administrator's cards follow his Plan/fact row and carry the manual top-up under the OPZ total", () => {
  const { cards: administrator } = cards.administratorCards(SUMMARIES.adminSchedule);
  // No revenue / average check: an administrator's money metric is cosmetics.
  const labels = labelsOf(administrator);
  for (const money of [label('TotalRevenue'), label('AverageCheckTotal')]) assert.equal(labels.includes(money), false, money);
  const byLabel = Object.fromEntries(administrator.map((card) => [card.label, card]));
  assert.equal(byLabel[label('OpzQty')].value, '8');
  assert.equal(byLabel[label('OpzQty')].count, t('dash.opzManualNote', { count: '1' }));
  assert.equal(byLabel[label('OpzPct')].value, '24,24%');
  assert.equal(byLabel[label('AdminClients')].deltaValue, -45.9);
  assert.equal(byLabel[label('AdminExtraServices')].value, '16');
  assert.equal(byLabel[label('AdminExtraServicesPct')].value, '37,21%');
  // The split keeps its own counts line; only the total carries the top-up.
  assert.equal(byLabel[label('OpzFirstVisit')].count, t('dash.opzOfVisitsOther', { qty: '6', visits: '125' }));
});

test('no manual top-up, no note under the OPZ total', () => {
  const summary = {
    ...SUMMARIES.adminSchedule,
    administrator_personal: { ...SUMMARIES.adminSchedule.administrator_personal, opz_manual_qty: 0 },
  };
  const total = cards.administratorCards(summary).cards.find((card) => card.label === label('OpzQty'));
  assert.equal('count' in total, false);
});

test('money the role may not see is absent from the block and from the cards', () => {
  const { cards: administrator } = cards.administratorCards(SUMMARIES.adminScheduleFinancialsHidden);
  const labels = labelsOf(administrator);
  for (const money of [label('TotalRevenue'), label('AverageCheckTotal'), label('AdminCosmoSum')]) {
    assert.equal(labels.includes(money), false, money);
  }
  assert.ok(labels.includes(label('AdminClients')));
});

test('a summary without the administrator block has no administrator cards', () => {
  assert.deepEqual(cards.administratorCards(SUMMARIES.full).cards, []);
});

test('the local-estimate notice is for YClients not answering, not for every local count', () => {
  const notice = (breakdown) => cards.appointmentsCards({ appointments_breakdown: breakdown }).notice;
  const local = { source_status: 'local', total: 3, cancelled: 1, completed: 1, incomplete: 1 };
  assert.equal(notice({ ...local, local_reason: 'upstream_error' }), t('dash.appointmentsLocalEstimate'));
  assert.equal(notice({ ...local, local_reason: 'period_includes_today' }), '');
  assert.equal(notice({ ...local, local_reason: 'reporting_window' }), '');
  assert.equal(notice({ ...local, local_reason: 'staff_group' }), '');
  // An older API that does not say why stays quiet rather than crying wolf.
  assert.equal(notice(local), '');
  assert.equal(notice({ source_status: 'unavailable' }), t('dash.appointmentsUnavailable'));
  assert.equal(notice({ source_status: 'ready' }), '');
});

test('client cards carry a report link only when the report url builder gives one', () => {
  const linked = (list) => list.filter((card) => card.href).map((card) => card.label);
  assert.deepEqual(linked(cards.clientsCards(SUMMARIES.full, () => null)), []);
  const withLinks = cards.clientsCards(SUMMARIES.full, reportUrl);
  assert.equal(linked(withLinks).length, 4);
  assert.ok(withLinks.filter((card) => card.href).every((card) => card.href === '/reports/new_vs_returning_cross?stub'));
});

test('a percent missing because the previous window has no data is not reported as "was 0"', () => {
  const visitMetrics = {
    ...SUMMARIES.full.visit_metrics,
    opz_first_visit_pct: 4,
    opz_first_visit_pct_change_pct: null,
    opz_first_visit_pct_previous: null,
    opz_repeat_visit_pct: 7,
    opz_repeat_visit_pct_change_pct: null,
    opz_repeat_visit_pct_previous: 0,
  };
  const byLabel = Object.fromEntries(cards.visitCards({ ...SUMMARIES.full, visit_metrics: visitMetrics })
    .map((card) => [card.label, card]));
  assert.equal('delta' in byLabel[label('OpzFirstVisit')], false);
  assert.equal(byLabel[label('OpzRepeatVisit')].delta, t('dash.changeFromZero'));
});

test('the shift block keeps only the branch visits and clients: the extra services are the administrator\'s own', () => {
  assert.deepEqual(labelsOf(cards.staffBranchCards(SUMMARIES.adminSchedule)), [
    label('BranchShiftAppointments'),
    label('BranchShiftClients'),
  ]);
});

test('without the summary blocks the cards are left out instead of failing', () => {
  assert.deepEqual(cards.kpiCards(SUMMARIES.noBlocks), []);
  assert.deepEqual(cards.revenueCards(SUMMARIES.noBlocks), []);
  assert.doesNotThrow(() => cards.servicesCards(SUMMARIES.noBlocks));
  assert.doesNotThrow(() => cards.clientsCards(SUMMARIES.noBlocks, reportUrl));
});

test('a role without revenue keeps the count cards and loses only the money ones', () => {
  const summary = SUMMARIES.revenueHidden;
  assert.deepEqual(labelsOf(cards.kpiCards(summary)), [label('VisitedAppointments')]);
  assert.deepEqual(cards.revenueCards(summary), []);
  assert.deepEqual(labelsOf(cards.servicesCards(summary).cards), [
    label('ServiceCount'),
    label('GoodsCount'),
    label('ExtraServiceCount'),
    label('ExtraServicesPerAppointment'),
  ]);
});

test('a partial average check is named differently from a complete one', () => {
  const average = (summary) => cards.kpiCards(summary).map((card) => card.label);
  assert.notDeepEqual(average(SUMMARIES.partialAverageCheck), average(SUMMARIES.full));
  assert.equal(average(SUMMARIES.partialAverageCheck).length, average(SUMMARIES.full).length);
});

test('an appointments source that is not available shows "no data" instead of numbers', () => {
  const { cards: appointments } = cards.appointmentsCards(SUMMARIES.adminScheduleFinancialsHidden);
  assert.equal(appointments.length, 4);
  for (const card of appointments) assert.equal(card.value, t('dash.noData'));
});
