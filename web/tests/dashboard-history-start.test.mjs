// A dashboard opened on an entry without a position (a fresh tab) starts its counter at zero and tags the entry; the
// other half of the position story is in dashboard-history-page.test.mjs (one page per file).
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');
const { installHistoryModel } = await import('./helpers/history-model.mjs');
const { FULL } = await import('./fixtures/overview-summaries.mjs');

const routes = {
  'GET /auth/me': () => ({
    data: { id: 1, email: 'o@example.test', full_name: 'O', role: 'owner', portal_account_id: 1, company_ids: [7], permissions: [] },
  }),
  'GET /onboarding/state': () => ({ data: { step: 'done' } }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }] }),
  'GET /dashboard/staff': () => ({ data: [] }),
  'GET /dashboard/widget/sync_status': () => ({ data: { sync: { last_successful_sync_at: '2026-12-15T10:00:00' } } }),
  'GET /dashboard/bundle': () => ({ data: { summary: FULL, revenue_daily: [], top_services: [], extra_services: [] } }),
  'GET /dashboard/widget/plan_fact': () => ({ data: { view_scope: 'network', metrics: [], groups: [] } }),
};

let page;
let model;
const onRejection = () => {};

before(async () => {
  process.on('unhandledRejection', onRejection);
  page = createPage({ routes });
  model = installHistoryModel(page);
  await import('../src/main.js');
  await until(() => page.document.getElementById('revenue-meta').textContent !== '', 'init to draw the overview');
});

after(async () => {
  process.off('unhandledRejection', onRejection);
  await page?.close();
});

test('an entry without a position is tagged 0 at start and the first tab click pushes 1', async () => {
  assert.equal(model.current.state.dashboardPosition, 0);
  assert.equal(model.current.state.view, 'overview');
  page.document.querySelector('[data-view-link="plan"]').dispatchEvent(
    new page.window.MouseEvent('click', { bubbles: true, cancelable: true }),
  );
  await until(() => model.entries.length === 2, 'the tab click to push an entry');
  assert.equal(model.current.state.dashboardPosition, 1);
});
