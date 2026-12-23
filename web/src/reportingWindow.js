/**
 * Which branches a period may be filtered by.
 *
 * A branch belongs to its tenant only inside its reporting window, and every metric is cut
 * by `reporting_window_clause` on the server. Offering a branch whose window does not reach
 * the chosen period would therefore offer a selection that can only ever return zeroes —
 * and, for a branch that left the tenant, one it has no business showing at all.
 *
 * The dates arrive on the branch payload, so this is a filter over data the server already
 * sent, not a second implementation of the rule. Both bounds are inclusive ISO days, which
 * compare correctly as plain strings.
 */
// A date input reports every digit of a year being typed (0002, 0020, 0202): such a day is not a period yet.
export function isHalfTypedDay(value) {
  return Boolean(value) && value < '2000-01-01';
}

function branchInPeriod(branch, start, end) {
  // No period, or one still being typed: filtering by it would empty the list and drop the chosen branch for good.
  if (!start || !end || start > end || isHalfTypedDay(start) || isHalfTypedDay(end)) return true;
  const opened = branch?.reporting_start_date;
  const left = branch?.reporting_end_date;
  if (opened && opened > end) return false;
  if (left && left < start) return false;
  return true;
}

export function branchesForPeriod(branches, start, end) {
  return (branches || []).filter((branch) => branchInPeriod(branch, start, end));
}

/**
 * Branches a person or a credential may be newly attached to: those that have not left the tenant yet (reporting
 * window ended before `today`, the branch-local day as `YYYY-MM-DD`: `reporting_end_date` is an ISO string too). A branch already assigned stays listed so it can be unticked.
 */
export function branchesForAssignment(branches, assignedIds, today) {
  const assigned = new Set(assignedIds || []);
  return (branches || []).filter((branch) => {
    const left = branch?.reporting_end_date;
    return !left || left >= today || assigned.has(branch.id);
  });
}
