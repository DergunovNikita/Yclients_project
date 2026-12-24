// Effective capabilities the server sends in `/auth/me` (`permissions`). Pure.

/**
 * Whether the person holds `code`. No list means no permission: an answer without one must close views, not open them.
 * The API-key session (a key and no user, dev builds only) keeps full access.
 */
export function holdsPermission(user, hasApiKey, code) {
  if (hasApiKey && !user) return true;
  return Array.isArray(user?.permissions) && user.permissions.includes(code);
}

/** Whether a report group's reports open for the person (`reports.<group>`). */
export function canOpenReportGroup(user, hasApiKey, group) {
  return holdsPermission(user, hasApiKey, `reports.${group}`);
}
