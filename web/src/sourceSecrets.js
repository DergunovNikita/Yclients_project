// The secrets of a YClients source as a form sends them, and what a saved one says about its application token.
// YClients accepts the application token alone; the partner token with a login and a password is the scheme it
// switches off on 2027-01-25. The token is entered on the Team page only: it does not list the branches of a network,
// so the wizard and «Sources», which link every branch they find, still take the login.
import { t } from './i18n.js';

/** Only the filled secrets: an empty one is left out of the request. The password is sent as typed. */
export function sourceSecrets({ appToken = '', partnerToken = '', login = '', password = '' }) {
  const secrets = {};
  if (appToken.trim()) secrets.app_token = appToken.trim();
  if (partnerToken.trim()) secrets.partner_token = partnerToken.trim();
  if (login.trim()) secrets.login = login.trim();
  if (password) secrets.password = password;
  return secrets;
}

/** Whether the secrets can authenticate: an application token, the whole old trio or both; never half of the trio. */
export function hasCompleteScheme(secrets) {
  const trio = [secrets.partner_token, secrets.login, secrets.password].filter(Boolean).length;
  return trio === 3 || (trio === 0 && Boolean(secrets.app_token));
}

/** «application token until 27.12.2027» (or «…expires…» inside the warning window); null without a token. */
export function appTokenStatus(credential, formatDate) {
  if (!credential.has_app_token) return null;
  const date = formatDate(credential.app_token_expires_at);
  if (!date) return t('sources.appToken');
  return t(credential.app_token_expires_soon ? 'sources.appTokenExpiring' : 'sources.appTokenUntil', { date });
}
