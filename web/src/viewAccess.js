// Which dashboard view a person may open and where a link or the tab lands. Pure: the page hands in the context
// `{ user, hasApiKey, today }` (today as `YYYY-MM-DD`, the branch day) and builds it on every call, because the
// day moves under an open tab and picks the Yandex Pay editor.
import { canViewBranchPayments } from './branchPaymentsAccess.js';
import { canEnterManualFacts } from './manualFactAccess.js';
import { holdsPermission } from './permissions.js';
import { canEnterYandexPay, defaultYandexPayMode } from './yandexPayAccess.js';

// Each settings view needs its own server-sent permission (the owner configures them per role on the Team page).
const SETTINGS_VIEW_PERMISSIONS = { planSettings: 'plan.settings', serviceManagement: 'services.manage' };
export const SETTINGS_VIEWS = new Set(Object.keys(SETTINGS_VIEW_PERMISSIONS));
// The view that hands out client names and phones has a permission of its own, like a settings view, without
// being one: it is a list to work through, not a setting.
const VIEW_PERMISSIONS = { ...SETTINGS_VIEW_PERMISSIONS, clients: 'clients.lists' };
// Manual facts are not settings: a staff member enters their own value and the branch
// manager corrects it, so these two tabs follow the server-side scope instead of the role.
export const MANUAL_FACT_VIEWS = new Set(['reviewFacts', 'opzFacts']);
// Branch-wide money by payment form (the monthly Yandex Pay entry): not a settings tab and not a per-person fact, so
// it has its own server-side flag (`branch_payments_access`) and not even every manual-fact role has it.
export const BRANCH_PAYMENT_VIEWS = new Set(['yandexPayMonthly']);
// The daily Yandex Pay entry is per administrator: the server's `yandex_pay_scope` says who enters and for whom.
export const YANDEX_PAY_VIEWS = new Set(['yandexPayFacts']);
// One «Яндекс Пэй» tab over both editors (by day and the monthly sums before the cutover); a switch inside picks one.
export const YANDEX_PAY_TAB = 'yandexPay';
const YANDEX_PAY_MODE_VIEWS = { daily: 'yandexPayFacts', monthly: 'yandexPayMonthly' };
// Hidden by the owner on 22.11.2026 (nobody entered extra OPZ in November): only the interface goes, the editor, its API
// and the values already entered (they still count in reports) stay.
const HIDDEN_VIEWS = new Set(['opzFacts']);

export function canAccessView(view, ctx) {
  if (HIDDEN_VIEWS.has(view)) return false;
  if (view === YANDEX_PAY_TAB) return canAccessView(defaultYandexPayView(ctx), ctx);
  if (MANUAL_FACT_VIEWS.has(view)) return canEnterManualFacts(ctx.user, ctx);
  if (YANDEX_PAY_VIEWS.has(view)) return canEnterYandexPay(ctx.user, ctx);
  if (BRANCH_PAYMENT_VIEWS.has(view)) return canViewBranchPayments(ctx.user, ctx);
  const permission = VIEW_PERMISSIONS[view];
  return !permission || holdsPermission(ctx.user, ctx.hasApiKey, permission);
}

export function defaultYandexPayView(ctx) {
  const mode = defaultYandexPayMode({
    daily: canAccessView(YANDEX_PAY_MODE_VIEWS.daily, ctx),
    monthly: canAccessView(YANDEX_PAY_MODE_VIEWS.monthly, ctx),
    today: ctx.today,
    dailyFrom: ctx.user?.yandex_pay_daily_from || null,
  });
  return YANDEX_PAY_MODE_VIEWS[mode];
}

export function isYandexPayView(view) {
  return Object.values(YANDEX_PAY_MODE_VIEWS).includes(view);
}

// The tab, or a Yandex Pay editor this person may not open (an old link), lands on the editor they may.
export function accessibleView(view, ctx) {
  if (view === YANDEX_PAY_TAB || (isYandexPayView(view) && !canAccessView(view, ctx))) view = defaultYandexPayView(ctx);
  return canAccessView(view, ctx) ? view : 'overview';
}

const HASH_VIEWS = {
  '#plan-fact': 'plan',
  '#clients': 'clients',
  '#plan-settings': 'planSettings',
  '#services': 'serviceManagement',
  '#review-facts': 'reviewFacts',
  '#opz-facts': 'opzFacts',
  '#yandex-pay': YANDEX_PAY_TAB,
  '#yandex-pay-daily': 'yandexPayFacts',
  '#yandex-pay-monthly': 'yandexPayMonthly',
};

export function viewFromLocation({ pathname, hash }, ctx) {
  const isReports = pathname.replace(/\/+$/, '') === '/reports' || pathname.startsWith('/reports/');
  return accessibleView(isReports ? 'reports' : HASH_VIEWS[hash] || 'overview', ctx);
}
