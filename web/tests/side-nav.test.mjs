// The side menu shared by the dashboard, Team and Settings (src/sideNav.js): who gets which item, that a page's own way
// of leaving is used for its links, and that the chosen shape is the one the next page opens in.
import assert from 'node:assert/strict';
import test, { afterEach } from 'node:test';

const { createPage, closePage } = await import('./helpers/dom-env.mjs');
const { mountSideNav, sideNavLabelKey, visibleSideNavKeys } = await import('../src/sideNav.js');

const ctx = (user) => ({ user, hasApiKey: false, today: '2026-12-27' });
const NOTHING = { permissions: [], manual_fact_scope: 'none', yandex_pay_scope: 'none' };
const EVERYTHING = { permissions: ['plan.settings', 'services.manage'], manual_fact_scope: 'branch', yandex_pay_scope: 'branch' };

let window;
afterEach(async () => {
  if (window) await closePage(window);
  window = null;
});

function open(options) {
  window = createPage('settings.html');
  const nav = mountSideNav(options);
  const link = (key) => window.document.querySelector(`#side-nav [data-view-link="${key}"], #side-nav [data-page-link="${key}"]`);
  return { nav, link };
}

test('a person without a right does not get its section; a right opens its own section and no other', () => {
  assert.deepEqual(visibleSideNavKeys(ctx({ ...NOTHING, role: 'barber' })), ['overview', 'plan', 'reports', 'settings']);
  assert.deepEqual(
    visibleSideNavKeys(ctx({ ...NOTHING, role: 'manager', permissions: ['plan.settings'] })),
    ['overview', 'plan', 'reports', 'planSettings', 'settings'],
  );
});

test('Team is for the roles that manage users, not for whoever holds every other right', () => {
  assert.equal(visibleSideNavKeys(ctx({ ...EVERYTHING, role: 'manager' })).includes('team'), false);
  for (const role of ['platform_admin', 'owner', 'branch_admin']) {
    assert.equal(visibleSideNavKeys(ctx({ ...EVERYTHING, role })).includes('team'), true, role);
  }
});

test('the clients section, which shows names and phones, is in the menu only with its own right', () => {
  // The right decides, not the role: an administrator the owner gave the lists to gets the item, an owner without it does not.
  assert.deepEqual(
    visibleSideNavKeys(ctx({ ...NOTHING, role: 'admin', permissions: ['clients.lists'] })),
    ['overview', 'plan', 'reports', 'clients', 'settings'],
  );
  const otherRights = { ...NOTHING, role: 'owner', permissions: ['plan.settings', 'services.manage'] };
  assert.equal(visibleSideNavKeys(ctx(otherRights)).includes('clients'), false);
  // A view without a menu item of its own would be headed by the Overview's words.
  assert.notEqual(sideNavLabelKey('clients'), sideNavLabelKey('overview'));

  const { nav, link } = open({ current: 'settings' });
  assert.equal(link('clients').hidden, true, 'no flash of the section before /auth/me answers');
  nav.setUser({ ...NOTHING, role: 'manager', full_name: 'Manager', permissions: ['clients.lists'] });
  assert.equal(link('clients').hidden, false);
  nav.setUser({ ...NOTHING, role: 'manager', full_name: 'Manager' });
  assert.equal(link('clients').hidden, true, 'a right the owner took away takes the item away');
});

test('both Yandex Pay editors are headed by the one menu item they sit under', () => {
  assert.equal(sideNavLabelKey('yandexPayMonthly'), sideNavLabelKey('yandexPayFacts'));
  assert.notEqual(sideNavLabelKey('yandexPayFacts'), sideNavLabelKey('overview'));
});

test('sections that need a right stay hidden until the person is known, and follow the next person after that', () => {
  const { nav, link } = open({ current: 'settings' });
  assert.equal(link('overview').hidden, false);
  assert.equal(link('planSettings').hidden, true, 'no flash of a section before /auth/me answers');
  assert.equal(link('team').hidden, true);

  nav.setUser({ ...NOTHING, role: 'owner', full_name: 'Owner', permissions: ['plan.settings'] });
  assert.equal(link('planSettings').hidden, false);
  assert.equal(link('team').hidden, false);
  assert.equal(link('serviceManagement').hidden, true);

  nav.setUser({ ...NOTHING, role: 'barber', full_name: 'Barber' });
  assert.equal(link('planSettings').hidden, true, 'the previous person’s sections must not stay');
  assert.equal(link('team').hidden, true);
});

test('a plain click on a menu link leaves through the page; a new-tab click and a click the page already took do not', () => {
  const left = [];
  const { link } = open({ current: 'settings', onLeave: (href) => left.push(href) });
  const click = (element, init = {}) => element.dispatchEvent(
    new window.MouseEvent('click', { bubbles: true, cancelable: true, ...init }),
  );

  click(link('team'));
  assert.deepEqual(left, [link('team').getAttribute('href')]);

  click(link('team'), { ctrlKey: true });
  click(link('team'), { metaKey: true });
  assert.equal(left.length, 1, 'opening in a new tab leaves this page as it is');

  // The dashboard switches its own views: its listener on the link runs first and takes the click.
  link('plan').addEventListener('click', (event) => event.preventDefault());
  click(link('plan'));
  assert.equal(left.length, 1);
});

test('the shape chosen with the collapse button is stored and is the shape the next page opens in', () => {
  window = createPage('settings.html');
  window.localStorage.setItem('app_side_nav', 'collapsed');
  mountSideNav();
  const html = window.document.documentElement;
  assert.equal(html.dataset.sideNav, 'collapsed');

  window.document.querySelector('[data-side-nav-collapse]').dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
  assert.equal(html.dataset.sideNav, 'expanded');
  assert.equal(window.localStorage.getItem('app_side_nav'), 'expanded');
});

test('the drawer takes focus when it opens, keeps Tab inside, and gives focus back to its button when it closes', () => {
  const { link } = open({ current: 'settings' });
  const doc = window.document;
  const html = doc.documentElement;
  const burger = doc.getElementById('side-nav-open');
  const press = (target, key, init = {}) => target.dispatchEvent(
    new window.KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...init }),
  );
  const click = (element) => element.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true }));

  click(burger);
  assert.equal(html.dataset.sideDrawer, 'open');
  assert.equal(doc.activeElement, link('settings'), 'focus goes to the page’s own item');

  // Shift+Tab on the first stop wraps to the last one instead of leaving for the page behind the backdrop.
  link('overview').focus();
  press(link('overview'), 'Tab', { shiftKey: true });
  assert.equal(doc.getElementById('side-nav').contains(doc.activeElement), true);
  assert.notEqual(doc.activeElement, link('overview'));

  press(doc.activeElement, 'Escape');
  assert.equal(html.dataset.sideDrawer, undefined);
  assert.equal(doc.activeElement, burger);

  click(burger);
  click(link('plan'));
  assert.equal(html.dataset.sideDrawer, undefined, 'a taken link closes the drawer');
  assert.equal(doc.activeElement, burger, 'focus must not stay on a link that is now hidden');
});
