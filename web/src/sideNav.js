// The portal's side menu: one definition for the dashboard, Team and Settings (layout approved by the owner on
// 27.12.2026). A page carries an empty `<aside id="side-nav">` and a `#side-nav-open` button in its header; this module
// fills the first and wires the second. A new section is one line in GROUPS.
//
// Three shapes by window width (sideNav.css): full menu, icon rail, and a drawer behind the button. The numbers are
// tied to Plan/fact, which needs 1216px of table plus the 64px gutters of `.shell`: with a classic 17px scrollbar it
// still fits next to the full menu from 1536px and next to the rail from 1366px.
import { USER_ADMIN_ROLES } from './auth.js';
import { escapeHtml } from './html.js';
import { roleLabel, t } from './i18n.js';
import { branchToday, inputDateValue } from './period.js';
import { safeLocalStorage } from './storage.js';
import { shouldHandleSameTabNavigation } from './unsavedChanges.js';
import { canAccessView, isYandexPayView, YANDEX_PAY_TAB } from './viewAccess.js';

// Keep the key and the width in step with public/theme-init.js: it sets the same attribute before the first paint.
const STORAGE_KEY = 'app_side_nav';
const FULL_MENU_QUERY = '(min-width: 1536px)';
// A fraction under the CSS `min-width: 1366px`: a zoomed window can be 1365.5px wide, and whole pixels on both sides
// would leave it to neither shape.
const DRAWER_QUERY = '(max-width: 1365.98px)';

// `view` items are dashboard views (the dashboard switches them in place through `data-view-link`); `page` items are
// pages of their own.
const GROUPS = [
  {
    labelKey: 'nav.groupAnalytics',
    items: [
      { view: 'overview', href: '/', labelKey: 'dash.tabOverview', icon: 'overview' },
      { view: 'plan', href: '/#plan-fact', labelKey: 'dash.tabPlanFact', icon: 'plan' },
      { view: 'reports', href: '/reports', labelKey: 'dash.tabReports', icon: 'reports' },
      { view: 'clients', href: '/#clients', labelKey: 'dash.tabClients', icon: 'clients' },
    ],
  },
  {
    labelKey: 'nav.groupInput',
    items: [
      { view: 'planSettings', href: '/#plan-settings', labelKey: 'dash.tabPlanSettings', icon: 'targets' },
      { view: 'serviceManagement', href: '/#services', labelKey: 'dash.tabServices', icon: 'services' },
      { view: 'reviewFacts', href: '/#review-facts', labelKey: 'nav.reviewFacts', icon: 'reviews' },
      { view: 'opzFacts', href: '/#opz-facts', labelKey: 'dash.tabOpzFacts', icon: 'rebook' },
      { view: YANDEX_PAY_TAB, href: '/#yandex-pay', labelKey: 'dash.tabYandexPay', icon: 'pay' },
    ],
  },
  {
    labelKey: 'nav.groupManage',
    items: [
      { page: 'team', href: '/admin.html', labelKey: 'nav.team', icon: 'team' },
      { page: 'settings', href: '/settings.html', labelKey: 'nav.settings', icon: 'settings' },
    ],
  },
];
const ITEMS = GROUPS.flatMap((group) => group.items);
const itemKey = (item) => item.view || item.page;

const ICONS = {
  overview: '<rect x="3" y="3" width="8" height="8" rx="2"/><rect x="13" y="3" width="8" height="5" rx="2"/><rect x="13" y="10" width="8" height="11" rx="2"/><rect x="3" y="13" width="8" height="8" rx="2"/>',
  plan: '<path d="M5 20V11M11 20V4M17 20v-7M2 20h20"/>',
  reports: '<path d="M6 3h8l5 5v13H6z"/><path d="M14 3v5h5M9.5 13h6M9.5 17h6"/>',
  clients: '<rect x="5" y="3" width="15" height="18" rx="2.5"/><path d="M3 8h3.5M3 12h3.5M3 16h3.5M8.8 16.5c.5-1.8 1.9-2.7 3.7-2.7s3.2.9 3.7 2.7"/><circle cx="12.5" cy="10" r="2.3"/>',
  targets: '<path d="M4 7h10M18 7h2M4 17h2M10 17h10"/><circle cx="16" cy="7" r="2"/><circle cx="8" cy="17" r="2"/>',
  services: '<path d="M3 12V4h8l10 10-8 8z"/><circle cx="7.5" cy="8.5" r="1.3"/>',
  reviews: '<path d="M12 3l2.7 5.6 6.1.8-4.5 4.3 1.1 6.1L12 16.9 6.6 19.8l1.1-6.1L3.2 9.4l6.1-.8z"/>',
  rebook: '<rect x="3" y="5" width="18" height="16" rx="2.5"/><path d="M3 10h18M8 3v4M16 3v4M9 15.5l2 2 4-4"/>',
  pay: '<rect x="3" y="5" width="18" height="14" rx="2.5"/><path d="M3 10h18M7 15h4"/>',
  team: '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c0-3.6 2.9-5.5 6.5-5.5s6.5 1.9 6.5 5.5"/><path d="M16 4.6a3.5 3.5 0 0 1 0 6.8M18 14.8c2.1.7 3.5 2.4 3.5 5.2"/>',
  settings: '<circle cx="12" cy="12" r="3"/><path d="M19 12a7 7 0 0 0-.1-1.2l2-1.5-2-3.4-2.3.9a7 7 0 0 0-2.1-1.2L14 3h-4l-.5 2.6a7 7 0 0 0-2.1 1.2l-2.3-.9-2 3.4 2 1.5a7 7 0 0 0 0 2.4l-2 1.5 2 3.4 2.3-.9a7 7 0 0 0 2.1 1.2L10 21h4l.5-2.6a7 7 0 0 0 2.1-1.2l2.3.9 2-3.4-2-1.5c.1-.4.1-.8.1-1.2z"/>',
  collapse: '<path d="M14 6l-6 6 6 6M20 5v14"/>',
  burger: '<path d="M4 7h16M4 12h16M4 17h16"/>',
};
const icon = (name) => `<svg viewBox="0 0 24 24" aria-hidden="true">${ICONS[name]}</svg>`;

function itemVisible(item, ctx) {
  if (item.view) return canAccessView(item.view, ctx);
  if (item.page === 'team') return USER_ADMIN_ROLES.includes(ctx.user?.role);
  return true;
}

/** Keys of the menu items a person gets, in menu order. `ctx` is the dashboard's access context `{ user, hasApiKey, today }`. */
export function visibleSideNavKeys(ctx) {
  return ITEMS.filter((item) => itemVisible(item, ctx)).map(itemKey);
}

// Items nobody is refused are drawn at once; the rest wait for the person's rights, so a forbidden section never flashes.
const ALWAYS_VISIBLE = new Set(visibleSideNavKeys({ user: null, hasApiKey: false, today: '' }));

/** i18n key of the menu label of a dashboard view: the page heading says the same words as the menu. */
export function sideNavLabelKey(view) {
  const key = isYandexPayView(view) ? YANDEX_PAY_TAB : view;
  return ITEMS.find((item) => item.view === key)?.labelKey || ITEMS[0].labelKey;
}

function accountDisplayName(user) {
  const fullName = user?.full_name?.trim();
  if (fullName) return fullName;
  return user?.email?.split('@')[0] || '';
}

function initials(name) {
  return name.split(/\s+/).filter(Boolean).slice(0, 2).map((word) => word[0].toUpperCase()).join('');
}

function itemMarkup(item, current) {
  const key = itemKey(item);
  const isCurrent = key === current;
  const label = escapeHtml(t(item.labelKey));
  const attrs = [
    `class="side-nav__item${isCurrent ? ' active' : ''}"`,
    `href="${item.href}"`,
    item.view ? `data-view-link="${item.view}"` : `data-page-link="${item.page}"`,
    `data-i18n-attr="title:${item.labelKey}"`,
    `title="${label}"`,
    isCurrent ? 'aria-current="page"' : '',
    ALWAYS_VISIBLE.has(key) || isCurrent ? '' : 'hidden',
  ].filter(Boolean).join(' ');
  return `<a ${attrs}>${icon(item.icon)}<span class="side-nav__label" data-i18n="${item.labelKey}">${label}</span></a>`;
}

function markup(current) {
  const groups = GROUPS.map((group) => `
    <div class="side-nav__group">
      <p class="side-nav__heading" data-i18n="${group.labelKey}">${escapeHtml(t(group.labelKey))}</p>
      ${group.items.map((item) => itemMarkup(item, current)).join('')}
    </div>`).join('');
  return `
    <div class="side-nav__brand">
      <span class="side-nav__mark" data-i18n="brand.mark">${escapeHtml(t('brand.mark'))}</span>
      <span class="side-nav__label" data-i18n="brand.name">${escapeHtml(t('brand.name'))}</span>
    </div>
    <nav class="side-nav__menu" data-i18n-attr="aria-label:nav.label" aria-label="${escapeHtml(t('nav.label'))}">${groups}</nav>
    <div class="side-nav__foot">
      <div class="side-nav__user" data-side-nav-user hidden>
        <span class="side-nav__avatar" aria-hidden="true"></span>
        <span class="side-nav__user-meta side-nav__label"><b></b><small></small></span>
      </div>
      <div class="side-nav__switchers">
        <div class="auth-lang" id="lang-switcher"></div>
        <div class="theme-switcher" id="theme-switcher"></div>
      </div>
      <button type="button" class="side-nav__item side-nav__collapse" data-side-nav-collapse
        data-i18n-attr="title:nav.toggle" title="${escapeHtml(t('nav.toggle'))}">
        ${icon('collapse')}<span class="side-nav__label" data-i18n="nav.collapse">${escapeHtml(t('nav.collapse'))}</span>
      </button>
    </div>`;
}

function storedChoice() {
  try {
    const value = safeLocalStorage()?.getItem(STORAGE_KEY);
    return value === 'expanded' || value === 'collapsed' ? value : null;
  } catch {
    return null;
  }
}

/**
 * Fill `#side-nav` and wire the collapse button and the drawer. Call before the page collects its elements and before
 * the language switcher is mounted: the menu holds `#theme-switcher`, `#lang-switcher` and the `[data-view-link]` links.
 *
 * @param current  key of the page's own item (`team`, `settings`); the dashboard marks its active view itself.
 * @param onLeave  `(href) => void` instead of a plain navigation for a same-tab click on a link nobody else handled:
 *                 the page asks about unsaved work there.
 */
export function mountSideNav({ current = null, onLeave = null } = {}) {
  const root = document.getElementById('side-nav');
  const html = document.documentElement;
  root.innerHTML = markup(current);

  const collapse = root.querySelector('[data-side-nav-collapse]');
  const burger = document.getElementById('side-nav-open');
  const backdrop = document.createElement('div');
  backdrop.className = 'side-nav-backdrop';
  root.after(backdrop);
  if (burger) burger.innerHTML = icon('burger');

  const fullMenu = window.matchMedia(FULL_MENU_QUERY);
  const drawer = window.matchMedia(DRAWER_QUERY);
  // Blocked site data: the choice then lasts until the page reloads.
  let chosen = storedChoice();
  const applyState = () => {
    const state = chosen ?? (fullMenu.matches ? 'expanded' : 'collapsed');
    html.dataset.sideNav = state;
    collapse.setAttribute('aria-expanded', String(state === 'expanded'));
  };
  applyState();
  fullMenu.addEventListener('change', applyState);
  collapse.addEventListener('click', () => {
    chosen = html.dataset.sideNav === 'collapsed' ? 'expanded' : 'collapsed';
    try {
      safeLocalStorage()?.setItem(STORAGE_KEY, chosen);
    } catch {
      /* kept in `chosen` */
    }
    applyState();
  });

  const drawerOpen = () => html.dataset.sideDrawer === 'open';
  const setDrawer = (open, { returnFocus = false } = {}) => {
    if (open === drawerOpen()) return;
    if (open) html.dataset.sideDrawer = 'open';
    else delete html.dataset.sideDrawer;
    burger?.setAttribute('aria-expanded', String(open));
    if (open) {
      (root.querySelector('.side-nav__item.active:not([hidden])') || root.querySelector('.side-nav__item:not([hidden])'))?.focus();
    } else if (returnFocus) {
      burger?.focus();
    }
  };
  burger?.setAttribute('aria-expanded', 'false');
  burger?.addEventListener('click', () => setDrawer(true));
  backdrop.addEventListener('click', () => setDrawer(false, { returnFocus: true }));
  drawer.addEventListener('change', () => setDrawer(false));
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && drawerOpen()) setDrawer(false, { returnFocus: true });
  });

  // Tab stays inside the open drawer: the page behind the backdrop is out of reach for the keyboard as well.
  root.addEventListener('keydown', (event) => {
    if (event.key !== 'Tab' || !drawerOpen()) return;
    const stops = [...root.querySelectorAll('a.side-nav__item, button:not([data-side-nav-collapse]), select')]
      .filter((element) => !element.closest('[hidden]'));
    const [from, to] = event.shiftKey ? [stops[0], stops.at(-1)] : [stops.at(-1), stops[0]];
    if (document.activeElement !== from) return;
    event.preventDefault();
    to.focus();
  });

  // Capture: the drawer closes and focus is back on its button before the page's own link handlers run, so a «leave?»
  // dialog they open remembers an element that is still on screen.
  root.addEventListener('click', (event) => {
    if (event.target.closest('a.side-nav__item')) setDrawer(false, { returnFocus: true });
  }, true);
  root.addEventListener('click', (event) => {
    const link = event.target.closest('a.side-nav__item');
    if (!link || !onLeave || event.defaultPrevented || !shouldHandleSameTabNavigation(event)) return;
    event.preventDefault();
    onLeave(link.getAttribute('href'));
  });

  const userBlock = root.querySelector('[data-side-nav-user]');
  return {
    /** Name and role in the foot, and the items this person may open. */
    setUser(user, { hasApiKey = false } = {}) {
      const ctx = { user, hasApiKey, today: inputDateValue(branchToday()) };
      const visible = new Set(visibleSideNavKeys(ctx));
      root.querySelectorAll('a.side-nav__item').forEach((link) => {
        link.hidden = !visible.has(link.dataset.viewLink || link.dataset.pageLink);
      });
      const name = accountDisplayName(user);
      userBlock.hidden = !name;
      if (!name) return;
      const role = roleLabel(user.role);
      userBlock.title = `${name}, ${role}`;
      userBlock.querySelector('.side-nav__avatar').textContent = initials(name);
      userBlock.querySelector('b').textContent = name;
      userBlock.querySelector('small').textContent = role;
    },
  };
}
