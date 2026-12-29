// The link to a view of the Overview or Plan/fact (src/viewLink.js): what it writes and what it agrees to read back.
import assert from 'node:assert/strict';
import test from 'node:test';

import {
  viewLinkBranchVerdict,
  viewLinkFromSearch,
  viewLinkPath,
  viewLinkSearch,
  viewLinkSelection,
  viewLinkStaffVerdict,
} from '../src/viewLink.js';

const VIEW = {
  start_date: '2026-08-01',
  end_date: '2026-08-31',
  company_ids: '7,8',
  staff_ids: '11',
  staff_position_ids: '',
  period_preset: 'month',
};

test('a link reads back as the view it was written from', () => {
  assert.deepEqual(viewLinkFromSearch(`?${viewLinkSearch(VIEW)}`), {
    start_date: '2026-08-01',
    end_date: '2026-08-31',
    preset: 'month',
    companyIds: ['7', '8'],
    staffIds: ['11'],
    levelIds: '',
    allCompanyIds: [],
    allStaffIds: [],
  });
});

test('the default scope writes nothing: an address without filters is not a link', () => {
  assert.equal(viewLinkSearch({ start_date: '', end_date: '', company_ids: '', staff_ids: '' }), '');
  assert.equal(viewLinkFromSearch(''), null);
  assert.equal(viewLinkFromSearch('?utm_source=mail'), null);
});

for (const [what, search] of [
  ['half of a period', 'start_date=2026-08-01'],
  ['an inverted period', 'start_date=2026-08-31&end_date=2026-08-01'],
  ['a day that does not exist', 'start_date=2026-02-01&end_date=2026-02-31'],
  ['a year still being typed', 'start_date=0202-08-01&end_date=0202-08-31'],
  ['a year the server does not serve', 'start_date=2100-01-01&end_date=2100-01-31'],
]) {
  test(`${what} leaves the page on its own period, and the preset that came with it is dropped`, () => {
    const link = viewLinkFromSearch(`?${search}&period_preset=month&company_ids=7`);
    assert.deepEqual([link.start_date, link.end_date, link.preset], ['', '', '']);
    assert.deepEqual(link.companyIds, ['7'], 'the branch of the link is still asked for');
  });
}

test('the query goes in front of the tab fragment, and a link with no query is the plain tab', () => {
  assert.equal(viewLinkPath('/#plan-fact', 'company_ids=7'), '/?company_ids=7#plan-fact');
  assert.equal(viewLinkPath('/#plan-fact', ''), '/#plan-fact');
});

const link = (search) => viewLinkFromSearch(`?${search}`);

test('a view left on «all» says who «all» was for the sender; a choice of its own needs no such note', () => {
  const underAll = { ...VIEW, company_ids: '', staff_ids: '', all_company_ids: '7,8', all_staff_ids: '11' };
  const read = link(viewLinkSearch(underAll));
  assert.deepEqual([read.companyIds, read.allCompanyIds, read.staffIds, read.allStaffIds], [[], ['7', '8'], [], ['11']]);

  const chosen = new URLSearchParams(viewLinkSearch({ ...VIEW, all_company_ids: '7,8,9', all_staff_ids: '11,12' }));
  assert.deepEqual([chosen.has('all_company_ids'), chosen.has('all_staff_ids')], [false, false]);
  const handWritten = link('company_ids=7&all_company_ids=7,8&staff_position_ids=102&all_staff_ids=11');
  assert.deepEqual([handWritten.allCompanyIds, handWritten.allStaffIds], [[], []], 'the choice of the link wins');
});

test('the reader of a link written under «all» stays on their own «all» only where it is the sender\'s list', () => {
  assert.deepEqual(viewLinkSelection([], ['7', '8'], ['8', '7']), [], 'the same list: the request is the sender\'s own');
  assert.deepEqual(viewLinkSelection([], ['7', '8'], ['7', '8', '9']), ['7', '8'], 'a wider reader is put on the sender\'s set');
  assert.deepEqual(viewLinkSelection(['7'], [], ['7', '8']), ['7']);
  assert.deepEqual(viewLinkSelection([], [], ['7', '8']), [], 'a link that says nothing about branches asks for none');
});

test('a link that names no branch, person or role is open to anybody, whatever arrived', () => {
  const period = link('start_date=2026-08-01&end_date=2026-08-31');
  assert.equal(viewLinkBranchVerdict(period, { ready: false, branchIds: [] }), 'open');
  assert.equal(viewLinkStaffVerdict(period, { ready: false, staffIds: [], levelIds: '' }), 'open');
});

test('a branch outside the list refuses the link, one missing among several included', () => {
  assert.equal(viewLinkBranchVerdict(link('company_ids=7,8'), { ready: true, branchIds: ['7', '8', '9'] }), 'open');
  assert.equal(viewLinkBranchVerdict(link('company_ids=7,99'), { ready: true, branchIds: ['7', '8'] }), 'refused');
});

test('the sender\'s «all» is held to the same rule: a reader who lacks one of those branches or people is refused', () => {
  assert.equal(viewLinkBranchVerdict(link('all_company_ids=7,8'), { ready: true, branchIds: ['7', '8', '9'] }), 'open');
  assert.equal(viewLinkBranchVerdict(link('all_company_ids=7,99'), { ready: true, branchIds: ['7', '8'] }), 'refused');
  const state = { ready: true, staffIds: ['11', '12'], levelIds: '' };
  assert.equal(viewLinkStaffVerdict(link('all_staff_ids=11'), state), 'open');
  assert.equal(viewLinkStaffVerdict(link('all_staff_ids=11,404'), state), 'refused');
});

test('ids are matched as the address spells them, whether the list holds numbers or strings (a demo network\'s are negative)', () => {
  assert.equal(viewLinkBranchVerdict(link('company_ids=-1,-2'), { ready: true, branchIds: ['-1', '-2'] }), 'open');
  assert.equal(viewLinkStaffVerdict(link('staff_ids=-7'), { ready: true, staffIds: [-7, -8], levelIds: '' }), 'open');
});

test('a person outside the staff list refuses the link, and a role is not asked about when people are named', () => {
  const state = { ready: true, staffIds: [11, 12], levelIds: '' };
  assert.equal(viewLinkStaffVerdict(link('staff_ids=11,404'), state), 'refused');
  assert.equal(viewLinkStaffVerdict(link('staff_ids=11&staff_position_ids=999'), state), 'open');
});

test('a role opens only as the very set of positions the link names: not on a part of it, not on a wider one', () => {
  const role = link('staff_position_ids=102,101');
  const asked = (levelIds) => viewLinkStaffVerdict(role, { ready: true, staffIds: [11], levelIds });
  assert.equal(asked('101,102'), 'open');
  assert.equal(asked('101'), 'refused');
  assert.equal(asked('101,102,555'), 'refused');
  assert.equal(asked(''), 'refused');
});

test('a personal reader is refused a link that names nobody: it is a view of everybody, and the server would show one row', () => {
  const own = { ready: true, staffIds: ['11'], levelIds: '', personal: true };
  assert.equal(viewLinkStaffVerdict(link('company_ids=7'), own), 'refused');
  assert.equal(viewLinkStaffVerdict(link('company_ids=7&all_staff_ids=11'), own), 'open');
  assert.equal(viewLinkStaffVerdict(link('company_ids=7'), { ...own, personal: false }), 'open');
});

test('only a personal reader\'s «all people» is a list of its own: anybody else is put on the sender\'s rows by name', () => {
  assert.deepEqual(viewLinkSelection([], ['11'], ['11']), []);
  assert.deepEqual(viewLinkSelection([], ['11'], null), ['11'], 'a one-person branch is still everybody to a manager');
  assert.deepEqual(viewLinkSelection([], [], null), []);
});

test('a list that did not arrive is not a refusal: nothing is known about the link yet', () => {
  const missing = { ready: false, staffIds: [], levelIds: '' };
  assert.equal(viewLinkBranchVerdict(link('company_ids=7'), { ready: false, branchIds: [] }), 'unknown');
  assert.equal(viewLinkBranchVerdict(link('all_company_ids=7'), { ready: false, branchIds: [] }), 'unknown');
  assert.equal(viewLinkStaffVerdict(link('staff_ids=11'), missing), 'unknown');
  assert.equal(viewLinkStaffVerdict(link('staff_position_ids=102'), missing), 'unknown');
});
