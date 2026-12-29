// A link to a view of the Overview or of Plan/fact. The period and the filters travel in the query under the names a
// report link uses (reports/filters.js), the tab in the fragment: `/?start_date=…&company_ids=1,2#plan-fact`.
// Pure: the page (main.js) writes the query of a view with `viewLinkSearch` and, opened by such an address, applies what
// `viewLinkFromSearch` returns once the two verdicts say that this user's lists hold everything the link names.
import { parseIdList } from './multiSelect.js';
import { isSupportedDay } from './period.js';
import { reportFiltersFromParams, reportSearchParams } from './reports/filters.js';

/**
 * The views a link can restore. It carries their period and filters; how Plan/fact is laid out (table or board, hidden
 * columns) is each browser's own setting and does not travel.
 */
export const VIEW_LINK_VIEWS = new Set(['overview', 'plan']);

/**
 * Query string of a view link: what the request of the view carries, plus the preset the period came from.
 *
 * «All» is not the same set for everybody: a manager's is their branches, a personal role's is its own rows. So where
 * nothing is chosen the link says who «all» was (`all_company_ids`, `all_staff_ids` — the ids the select listed), and
 * a reader with a wider list is put on the sender's set instead of on their own «all».
 */
export function viewLinkSearch({
  start_date, end_date, company_ids, staff_ids, staff_position_ids, period_preset, all_company_ids, all_staff_ids,
}) {
  const params = reportSearchParams({ start_date, end_date, company_ids, staff_ids, staff_position_ids, period_preset });
  if (!company_ids && all_company_ids) params.set('all_company_ids', all_company_ids);
  if (!staff_ids && !staff_position_ids && all_staff_ids) params.set('all_staff_ids', all_staff_ids);
  return params.toString();
}

/** The address of `path` (`/#plan-fact`) with the link's query in front of the fragment. */
export function viewLinkPath(path, search) {
  if (!search) return path;
  const [base, fragment = ''] = path.split('#');
  return `${base}?${search}${fragment ? `#${fragment}` : ''}`;
}

/**
 * What a view link asks for, or null when the address asks for nothing.
 *
 * A period is taken whole or not at all: half of one, an inverted one or a day that does not exist leaves the page on
 * its own period, and the preset goes with it — it names the window it arrived with, not the default one. Which presets
 * exist is the page's knowledge (its buttons); the value is returned as written. `allCompanyIds` / `allStaffIds` are
 * read only where the link makes no choice of its own.
 *
 * @returns {null | {start_date: string, end_date: string, preset: string, companyIds: string[], staffIds: string[],
 *   levelIds: string, allCompanyIds: string[], allStaffIds: string[]}}
 */
export function viewLinkFromSearch(search) {
  const params = new URLSearchParams(search);
  const filters = reportFiltersFromParams(params);
  const hasPeriod = isSupportedDay(filters.start_date) && isSupportedDay(filters.end_date)
    && filters.start_date <= filters.end_date;
  const companyIds = parseIdList(filters.company_ids);
  const staffIds = parseIdList(filters.staff_ids);
  const levelIds = filters.staff_position_ids;
  const link = {
    start_date: hasPeriod ? filters.start_date : '',
    end_date: hasPeriod ? filters.end_date : '',
    preset: hasPeriod ? filters.period_preset : '',
    companyIds,
    staffIds,
    levelIds,
    allCompanyIds: companyIds.length ? [] : parseIdList(params.get('all_company_ids')),
    allStaffIds: staffIds.length || levelIds ? [] : parseIdList(params.get('all_staff_ids')),
  };
  const ids = [companyIds, staffIds, link.allCompanyIds, link.allStaffIds];
  return hasPeriod || levelIds || ids.some((list) => list.length) ? link : null;
}

const idSet = (ids) => new Set((ids || []).map(String));

function everyListed(wanted, listed) {
  const offered = idSet(listed);
  return wanted.every((id) => offered.has(String(id)));
}

function sameIds(left, right) {
  return idSet(left).size === idSet(right).size && everyListed(left, right);
}

/**
 * Whether this user's branch list lets the link be opened: `open`, `refused` (it names a branch the list does not
 * hold, by choice or as part of the sender's «all») or `unknown` (the list did not arrive, so nothing can be said yet).
 *
 * A link naming something outside the lists is not opened at all. Dropping the unknown id instead would show a
 * different scope under the link, and its reader would take those figures for the ones the sender saw.
 */
export function viewLinkBranchVerdict(link, { ready, branchIds }) {
  const named = link.companyIds.length ? link.companyIds : link.allCompanyIds;
  if (!named.length) return 'open';
  if (!ready) return 'unknown';
  return everyListed(named, branchIds) ? 'open' : 'refused';
}

/**
 * The same for the people or the role of the link, against the staff list of its branches. People win over a role, as
 * in the request. `levelIds` is the `staff_position_ids` the role select would send for the link's role: the link is
 * opened only when that is exactly the set it names, never on a part of the role or on a wider one.
 *
 * A link that names nobody is a view of whole branches. A personal role (`personal`) is cut to its own rows by the
 * server, so for it such a link is refused: it would show the reader's own figures under a link to everybody's.
 */
export function viewLinkStaffVerdict(link, { ready, staffIds, levelIds, personal = false }) {
  const named = link.staffIds.length ? link.staffIds : link.allStaffIds;
  if (!named.length && !link.levelIds) return personal ? 'refused' : 'open';
  if (!ready) return 'unknown';
  if (named.length) return everyListed(named, staffIds) ? 'open' : 'refused';
  return sameIds(parseIdList(link.levelIds), parseIdList(levelIds)) ? 'open' : 'refused';
}

/**
 * What a select is put on: the link's own choice; for a link written under «all», nothing when this user's «all» is
 * the same list (`listed`), otherwise the sender's list spelled out. `listed` is null where the reader's «all» is no
 * list of its own: «all people» of anybody but a personal role is the whole of the branches.
 */
export function viewLinkSelection(chosen, all, listed) {
  if (chosen.length) return chosen;
  return sameIds(all, listed) ? [] : all;
}
