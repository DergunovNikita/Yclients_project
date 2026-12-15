// Effective capabilities the server sends in `/auth/me` (`permissions`). Pure.

/**
 * Whether the person holds `code`. The API-key session (a key and no user) keeps full access; when the server sent no
 * `permissions` list (an older release during a rollout) the role rule it had before decides: `fallbackRoles`.
 */
export function holdsPermission(user, hasApiKey, code, fallbackRoles) {
  if (hasApiKey && !user) return true;
  if (Array.isArray(user?.permissions)) return user.permissions.includes(code);
  return fallbackRoles.includes(user?.role);
}

/**
 * Whether a report group's reports open for the person (`reports.<group>`). Unlike `holdsPermission` there is no role
 * rule to fall back on: without a `permissions` list (an older server) every group opens, as it did.
 */
export function canOpenReportGroup(user, hasApiKey, group) {
  if (hasApiKey && !user) return true;
  return !Array.isArray(user?.permissions) || user.permissions.includes(`reports.${group}`);
}
