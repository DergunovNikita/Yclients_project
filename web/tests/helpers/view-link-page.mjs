// The Overview opened by a link that the page does not open: by default an owner with one branch; the staff list is
// given by the test (rows, or a function answering each request). Resolves once the page has said why the link is not
// on screen.
import { createPage, until } from './page-env.mjs';
import { installHistoryModel } from './history-model.mjs';
import { FULL } from '../fixtures/overview-summaries.mjs';

export const BUNDLE = 'GET /dashboard/bundle';
export const STAFF = 'GET /dashboard/staff';

const OWNER = {
  id: 1, email: 'owner@example.test', role: 'owner', portal_account_id: 1, company_ids: [7], permissions: [],
};

export async function openUnopenedLink(query, { staff, user = OWNER, branches = [{ id: 7, title: 'Alpha' }] }) {
  const routes = {
    'GET /auth/me': () => ({ data: user }),
    'GET /onboarding/state': () => ({ data: { step: 'done' } }),
    'GET /dashboard/branches': () => ({ data: branches }),
    [STAFF]: typeof staff === 'function' ? staff : () => ({ data: staff }),
    'GET /dashboard/widget/sync_status': () => ({ data: { sync: { last_successful_sync_at: '2026-12-15T10:00:00' } } }),
    [BUNDLE]: () => ({ data: { summary: FULL, revenue_daily: [], top_services: [], extra_services: [] } }),
  };
  const page = createPage({ routes, url: `http://localhost/?${query}#overview` });
  installHistoryModel(page);
  await import('../../src/main.js');
  await until(() => page.document.getElementById('error').classList.contains('visible'), 'the page to say that the link is not open');
  // Whatever would have been asked for by now has been.
  await new Promise((resolve) => { setImmediate(resolve); });
  return page;
}
