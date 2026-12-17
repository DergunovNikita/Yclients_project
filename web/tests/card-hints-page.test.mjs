// The touch behaviour of the Overview card hints over the real page: a tap toggles one hint and closes the others, a
// tap elsewhere closes all, Escape dismisses the hover layer until the user moves on. The hints are drawn by the
// Overview render, so the page is opened and the overview painted first. One file = one page; tests run in order.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');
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
};

const failures = [];
const onRejection = (reason) => { failures.push(`unhandledRejection: ${reason?.stack || reason}`); };

let page;
let doc;

const hints = () => [...doc.querySelectorAll('[data-card-hint]')];
const open = () => hints().map((hint) => hint.classList.contains('is-open'));
const dismissed = () => doc.body.classList.contains('hints-dismissed');
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const fire = (target, type, init = {}) => target.dispatchEvent(new page.window.Event(type, { bubbles: true, ...init }));
const key = (name) => {
  const event = new page.window.KeyboardEvent('keydown', { key: name, bubbles: true });
  doc.body.dispatchEvent(event);
};

before(async () => {
  process.on('unhandledRejection', onRejection);
  page = createPage({ routes });
  doc = page.document;
  page.window.addEventListener('error', (event) => { failures.push(`window error: ${event.error?.stack || event.message}`); });
  await import('../src/main.js');
  await until(() => hints().length >= 2, 'the overview to draw its cards with hints');
});

after(async () => {
  process.off('unhandledRejection', onRejection);
  await page?.close();
});

test('a tap on a hint opens it, a second tap closes it, and no hint starts open', () => {
  assert.deepEqual(open().filter(Boolean), []);
  click(hints()[0]);
  assert.deepEqual(open().slice(0, 2), [true, false]);
  click(hints()[0]);
  assert.deepEqual(open().slice(0, 2), [false, false]);
});

test('opening a second hint closes the first, so one hint is open at a time', () => {
  click(hints()[0]);
  click(hints()[1]);
  assert.deepEqual(open().slice(0, 2), [false, true]);
  assert.equal(open().filter(Boolean).length, 1);
});

test('a tap anywhere else closes the open hint', () => {
  click(doc.body);
  assert.deepEqual(open().filter(Boolean), []);
});

test('Escape closes the open hint and dismisses the hover layer', () => {
  click(hints()[0]);
  key('Escape');
  assert.deepEqual(open().filter(Boolean), []);
  assert.equal(dismissed(), true);
});

test('a pointer move lifts the dismissal, and a later Escape dismisses again', () => {
  fire(doc, 'pointermove');
  assert.equal(dismissed(), false);
  key('Escape');
  assert.equal(dismissed(), true);
  fire(doc, 'pointermove');
  assert.equal(dismissed(), false);
});

test('a keystroke other than Escape lifts the dismissal, so a keyboard-only user is not locked out of hints', () => {
  key('Escape');
  assert.equal(dismissed(), true);
  key('Tab');
  assert.equal(dismissed(), false);
});

test('a focus change lifts the dismissal', () => {
  key('Escape');
  assert.equal(dismissed(), true);
  fire(doc, 'focusin');
  assert.equal(dismissed(), false);
});

test('Escape pressed again while already dismissed keeps it dismissed', () => {
  key('Escape');
  key('Escape');
  assert.equal(dismissed(), true);
  fire(doc, 'pointermove');
  assert.equal(dismissed(), false);
});

test('no handler threw', () => {
  assert.deepEqual(failures, []);
});
