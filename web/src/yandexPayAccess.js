// Who may open the daily Yandex Pay tab, and whether they enter for themselves only.
// The server decides (`yandex_pay_scope` on /auth/me); this module only reads the answer.

export function yandexPayScope(user, { hasApiKey = false } = {}) {
  if (!user) return hasApiKey ? 'branch' : 'none';
  const scope = user.yandex_pay_scope;
  return scope === 'branch' || scope === 'self' ? scope : 'none';
}

export function canEnterYandexPay(user, options) {
  return yandexPayScope(user, options) !== 'none';
}

export function entersYandexPayForSelf(user, options) {
  return yandexPayScope(user, options) === 'self';
}

// «Яндекс Пэй» is one tab over two editors: by day per administrator (from the server's cutover day) and the branch's
// monthly sum (the months before it). Opening the tab lands on the one that is entered today; a person allowed only one
// of them gets that one. Without the cutover (an api-key build) the by-day editor is the default.
export function defaultYandexPayMode({ daily, monthly, today, dailyFrom }) {
  if (daily && monthly) return dailyFrom && today < dailyFrom ? 'monthly' : 'daily';
  return monthly ? 'monthly' : 'daily';
}
