// The «Клиенты» view on its own: the real index.html (happy-dom), the real request scopes, sorting and loaders, and a
// scripted host that answers the two routes. What the server said is whatever the test says at that moment.
import assert from 'node:assert/strict';
import test, { afterEach, beforeEach } from 'node:test';

const { createPage } = await import('./helpers/page-env.mjs');
const bootPage = createPage({ routes: {} });
const { createClientsView, matchingRows, ruleNumbers } = await import('../src/clientsView.js');
const { createLatestRequestScope } = await import('../src/dashboardRequestState.js');
await bootPage.close();

const STATUSES = '/dashboard/clients/statuses';
const LIST = '/dashboard/clients/list';
const RULES = { new_client_days: 60, archive_days: 777, regular_min_visits: 4 };
const counters = (more = {}) => ({
  today: '2026-12-27',
  active_clients: 3,
  rules: RULES,
  statuses: [
    { code: 'regular', clients: 2, booked: 1, listed: true },
    { code: 'at_risk', clients: 1, booked: 0, listed: true },
    { code: 'archive', clients: 9, booked: 0, listed: false },
  ],
  ...more,
});
const person = (id, name, more = {}) => ({
  client_id: id,
  name,
  phone: `+7916000000${id}`,
  visits: id,
  last_visit: '2026-12-01',
  days_since: 26,
  rhythm_days: 30,
  company_id: 1,
  branch: 'Alpha',
  staff: 'Anna',
  booked_date: null,
  ...more,
});
const list = (status, rows, total = rows.length) => ({ today: '2026-12-27', status, total, rows });
const BRANCHES = [
  { id: 1, title: 'Alpha' },
  { id: 2, title: 'Beta', reporting_end_date: '2026-12-27' },
  { id: 3, title: 'Gone', reporting_end_date: '2026-08-31' },
];

let page;
let doc;
let view;
let calls;
let answers;
let errors;
// The one message of the page, as main.js keeps it: the latest one, with the retry it offers.
let pageMessage;

const byId = (id) => doc.getElementById(id);
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const fire = (element, type) => element.dispatchEvent(new page.window.Event(type, { bubbles: true }));
const statusButton = (code) => byId('clients-statuses').querySelector(`button[data-status="${code}"]`);
const shownNames = () => [...byId('clients-list-table').querySelectorAll('tbody tr')]
  .map((row) => row.querySelector('td').textContent);
const callsTo = (path) => calls.filter((call) => call.path === path);
const settle = () => new Promise((resolve) => { setImmediate(resolve); });

function chooseBranches(...ids) {
  Array.from(byId('clients-branch').options).forEach((option) => {
    option.selected = ids.includes(option.value);
  });
}

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function build() {
  const viewScope = createLatestRequestScope();
  const isSupersededRequest = (error) => error?.name === 'AbortError';
  const showError = (message, { retry } = {}) => {
    errors.push({ message, retry });
    pageMessage = { message, retry };
  };
  const clearError = () => { pageMessage = null; };
  view = createClientsView({
    root: byId('clients-view'),
    host: {
      fetchJson: async (path, params, options) => {
        calls.push({ path, params, options });
        const data = await answers[path](params);
        if (data instanceof Error) throw data;
        return { data };
      },
      fillBranchSelect: (select, branches) => {
        select.innerHTML = branches.map((branch) => `<option value="${branch.id}">${branch.title}</option>`).join('');
      },
      setFilterLoading: () => {},
      showError,
      clearErrorOf: (retry) => {
        if (pageMessage?.retry === retry) pageMessage = null;
      },
      isSupersededRequest,
      viewLoadHost: () => ({
        beginViewRequest: () => viewScope.start(),
        clearError,
        loadSyncStatus: async () => {},
        markViewLoaded: () => {},
        showError,
        isSupersededRequest,
      }),
      branchOptions: () => BRANCHES,
      today: () => '2026-12-27',
    },
  });
  view.bind();
  view.renderBranchOptions();
  return view;
}

beforeEach(() => {
  page = createPage({ routes: {} });
  doc = page.document;
  calls = [];
  errors = [];
  pageMessage = null;
  answers = {
    [STATUSES]: () => counters(),
    [LIST]: ({ status }) => list(status, [person(1, 'Anton'), person(2, 'Boris')]),
  };
  build();
});

afterEach(async () => {
  view.resetForSession();
  await page.close();
});

test('only a status that has a list can be pressed, and the counters keep the order the server sent', async () => {
  await view.load();

  const blocks = [...byId('clients-statuses').children];
  assert.deepEqual(blocks.map((block) => block.dataset.status), ['regular', 'at_risk', 'archive']);
  assert.deepEqual(blocks.map((block) => block.tagName), ['BUTTON', 'BUTTON', 'DIV']);
  assert.equal(callsTo(LIST).length, 0);
});

test('a press on a status asks for its people in the chosen branches and draws them', async () => {
  chooseBranches('1', '2');
  await view.load();

  click(statusButton('at_risk'));
  await settle();

  assert.deepEqual(callsTo(LIST).map((call) => call.params), [{ status: 'at_risk', company_ids: '1,2' }]);
  assert.deepEqual(shownNames(), ['Anton', 'Boris']);
  assert.equal(byId('clients-list-panel').hidden, false);
  assert.equal(statusButton('at_risk').getAttribute('aria-pressed'), 'true');
  assert.equal(statusButton('regular').getAttribute('aria-pressed'), 'false');
  const phone = byId('clients-list-table').querySelector('td.client-phone a');
  assert.equal(phone.getAttribute('href'), 'tel:+79160000001');
});

test('a second press on the open status closes the list and leaves no name in the page', async () => {
  await view.load();
  click(statusButton('regular'));
  await settle();

  click(statusButton('regular'));

  assert.equal(byId('clients-list-panel').hidden, true);
  assert.deepEqual(shownNames(), []);
  assert.equal(byId('clients-view').textContent.includes('Anton'), false);
  assert.equal(statusButton('regular').getAttribute('aria-pressed'), 'false');
});

test('an answer for a status that is no longer the open one is not drawn over the new list', async () => {
  const slow = deferred();
  answers[LIST] = ({ status }) => (status === 'regular' ? slow.promise : list(status, [person(3, 'Risky')]));
  await view.load();

  click(statusButton('regular'));
  click(statusButton('at_risk'));
  await settle();
  slow.resolve(list('regular', [person(1, 'Late answer')]));
  await settle();

  assert.deepEqual(shownNames(), ['Risky']);
});

test('the people of another status do not stay under the new title while the new list loads', async () => {
  await view.load();
  click(statusButton('regular'));
  await settle();
  const slow = deferred();
  answers[LIST] = () => slow.promise;

  click(statusButton('at_risk'));

  assert.deepEqual(shownNames(), []);
  slow.resolve(list('at_risk', []));
  await settle();
});

test('a reload of the counters reloads the open list for the branches chosen now', async () => {
  await view.load();
  click(statusButton('regular'));
  await settle();

  chooseBranches('2');
  fire(byId('clients-branch'), 'change');
  await settle();
  await settle();

  assert.deepEqual(callsTo(STATUSES).map((call) => call.params.company_ids), ['', '2']);
  assert.deepEqual(callsTo(LIST).map((call) => call.params.company_ids), ['', '2']);
});

test('an open status the server no longer lists closes its list instead of asking for it', async () => {
  await view.load();
  click(statusButton('regular'));
  await settle();
  answers[STATUSES] = () => counters({ statuses: [{ code: 'regular', clients: 2, booked: 0, listed: false }] });

  await view.load();

  assert.equal(byId('clients-list-panel').hidden, true);
  assert.equal(callsTo(LIST).length, 1);
});

test('a list that failed says so with a way to repeat it, and draws nobody', async () => {
  answers[LIST] = () => new Error('Client lists are not allowed for this role');
  await view.load();

  click(statusButton('regular'));
  await settle();

  assert.deepEqual(errors.map((error) => error.message), ['Client lists are not allowed for this role']);
  assert.equal(typeof errors[0].retry, 'function');
  assert.deepEqual(shownNames(), []);
});

test('a list that arrives takes the page message of its failed attempt away', async () => {
  answers[LIST] = () => new Error('temporarily unavailable');
  await view.load();
  click(statusButton('regular'));
  await settle();
  answers[LIST] = ({ status }) => list(status, [person(1, 'Anton')]);

  await errors[0].retry();

  assert.deepEqual(shownNames(), ['Anton']);
  assert.equal(pageMessage, null);
});

test('a list that arrives leaves the message of a counters load that failed', async () => {
  await view.load();
  answers[STATUSES] = () => new Error('counters unavailable');
  await view.load();

  click(statusButton('regular'));
  await settle();

  assert.deepEqual(shownNames(), ['Anton', 'Boris']);
  assert.equal(pageMessage?.message, 'counters unavailable');
});

test('a list still on its way when the view is left neither draws nor reports into the next view', async () => {
  const slow = deferred();
  answers[LIST] = () => slow.promise;
  await view.load();
  click(statusButton('regular'));

  view.abortRequests();
  pageMessage = { message: 'of the next view', retry: null };
  slow.resolve(new Error('too late'));
  await settle();

  assert.deepEqual(errors, []);
  assert.equal(pageMessage?.message, 'of the next view');
  assert.deepEqual(shownNames(), []);
});

test('a search or a sort while the list is not there does not declare the status empty', async () => {
  const nameHeader = () => byId('clients-list-table').querySelector('th[data-sort="name"] button');
  const touch = () => {
    byId('clients-list-search').value = 'Bor';
    fire(byId('clients-list-search'), 'input');
    click(nameHeader());
  };
  const slow = deferred();
  answers[LIST] = () => slow.promise;
  await view.load();

  click(statusButton('regular'));
  touch();

  assert.equal(byId('clients-list-empty').hidden, true);
  assert.equal(byId('clients-list-box').hidden, false);
  // What was typed during the wait applies to the people once they arrive.
  slow.resolve(list('regular', [person(1, 'Anton'), person(2, 'Boris')]));
  await settle();
  assert.deepEqual(shownNames(), ['Boris']);

  answers[LIST] = () => new Error('temporarily unavailable');
  click(statusButton('at_risk'));
  await settle();
  touch();

  assert.equal(byId('clients-list-empty').hidden, true);
  assert.equal(byId('clients-list-box').hidden, false);
});

test('closing a list takes its failure or «slow server» message away, retry and all', async () => {
  answers[LIST] = () => new Error('temporarily unavailable');
  await view.load();
  click(statusButton('regular'));
  await settle();

  click(statusButton('regular'));

  assert.equal(pageMessage, null);

  answers[LIST] = () => deferred().promise;
  click(statusButton('regular'));
  // The transport raises the slow notice itself, with the retry the request was given.
  pageMessage = { message: 'slow', retry: callsTo(LIST).at(-1).options.retry };

  click(statusButton('regular'));

  assert.equal(pageMessage, null);
});

test('closing a list leaves the message of a counters load that failed', async () => {
  await view.load();
  click(statusButton('regular'));
  await settle();
  answers[STATUSES] = () => new Error('counters unavailable');
  await view.load();

  click(statusButton('regular'));

  assert.equal(pageMessage?.message, 'counters unavailable');
});

test('typing filters the drawn people and a header sorts them, the server order coming back on the third click', async () => {
  answers[LIST] = ({ status }) => list(status, [
    person(2, 'Boris'), person(1, 'Anton', { visits: 7 }), person(3, 'Семён', { visits: 5 }),
  ]);
  await view.load();
  click(statusButton('regular'));
  await settle();
  const visitsHeader = byId('clients-list-table').querySelector('th[data-sort="visits"] button');

  click(visitsHeader);
  assert.deepEqual(shownNames(), ['Anton', 'Семён', 'Boris']);
  click(visitsHeader);
  assert.deepEqual(shownNames(), ['Boris', 'Семён', 'Anton']);
  click(visitsHeader);
  assert.deepEqual(shownNames(), ['Boris', 'Anton', 'Семён']);

  byId('clients-list-search').value = 'семен';
  fire(byId('clients-list-search'), 'input');
  assert.deepEqual(shownNames(), ['Семён']);
  assert.equal(byId('clients-list-empty').hidden, true);

  byId('clients-list-search').value = 'nobody';
  fire(byId('clients-list-search'), 'input');
  assert.deepEqual(shownNames(), []);
  assert.equal(byId('clients-list-empty').hidden, false);
});

test('a search of a list the server cut does not pass for a search of the whole status', async () => {
  const headerAndEmpty = async (total, query) => {
    answers[LIST] = ({ status }) => list(status, [person(1, 'Anton'), person(2, 'Boris')], total);
    click(statusButton('regular'));
    await settle();
    byId('clients-list-search').value = query;
    fire(byId('clients-list-search'), 'input');
    const seen = { header: byId('clients-list-meta').textContent, empty: byId('clients-list-empty').textContent };
    click(statusButton('regular'));
    return seen;
  };
  const digits = (text) => text.replace(/\D/g, '');
  await view.load();

  for (const query of ['nobody', 'Anton']) {
    const cut = await headerAndEmpty(5432, query);
    const whole = await headerAndEmpty(2, query);

    assert.notEqual(cut.header, whole.header, query);
    assert.ok(digits(cut.header).includes('5432'), query);
  }
  const cut = await headerAndEmpty(5432, 'nobody');
  const whole = await headerAndEmpty(2, 'nobody');
  assert.notEqual(cut.empty, whole.empty);
  assert.ok(digits(cut.empty).includes('5432'));
});

test('a search typed for one status is not carried into the next one', async () => {
  await view.load();
  click(statusButton('regular'));
  await settle();
  byId('clients-list-search').value = 'Anton';
  fire(byId('clients-list-search'), 'input');

  click(statusButton('at_risk'));
  await settle();

  assert.equal(byId('clients-list-search').value, '');
  assert.deepEqual(shownNames(), ['Anton', 'Boris']);
});

test('the end of a session leaves neither a counter nor a client in the page', async () => {
  await view.load();
  click(statusButton('regular'));
  await settle();

  view.resetForSession();

  assert.equal(byId('clients-statuses').children.length, 0);
  assert.equal(byId('clients-list-panel').hidden, true);
  assert.deepEqual(shownNames(), []);
});

test('the branch filter offers the branches that are still in the network and keeps a choice that remains', () => {
  const offered = () => Array.from(byId('clients-branch').options).map((option) => option.value);
  assert.deepEqual(offered(), ['1', '2']);

  chooseBranches('2');
  view.renderBranchOptions();

  assert.deepEqual(Array.from(byId('clients-branch').options).filter((option) => option.selected)
    .map((option) => option.value), ['2']);
});

test('a name is found whichever way «ё» is typed, and a phone by its digits however they are spaced', () => {
  const rows = [
    { name: 'Семён Петров', phone: '+79161234567', branch: 'Ривьера', staff: 'Артём' },
    { name: 'Олег', phone: '79260000000', branch: 'Строгино', staff: null },
  ];
  const names = (query) => matchingRows(rows, query).map((row) => row.name);

  assert.deepEqual(names('семен'), ['Семён Петров']);
  assert.deepEqual(names('АРТЕМ'), ['Семён Петров']);
  assert.deepEqual(names('строг'), ['Олег']);
  assert.deepEqual(names('8 (916) 123'), ['Семён Петров']);
  assert.deepEqual(names('+7 926'), ['Олег']);
  assert.deepEqual(names('79'), []);
  assert.deepEqual(names('   '), ['Семён Петров', 'Олег']);
});

test('the numbers of the rule are written for the page language, and no rule is no numbers', () => {
  const numbers = ruleNumbers({ regular_min_visits: 4, archive_days: 365 });

  assert.deepEqual(numbers, { regular_min_visits: '4', archive_days: '365' });
  assert.deepEqual(ruleNumbers(undefined), {});
});

test('the explanation has a sentence for every status and every term it lists, filled with the server numbers', async () => {
  await view.load();

  const texts = (tag) => [...byId('clients-rules').querySelectorAll(tag)].map((node) => node.textContent.trim());
  const terms = texts('dt');
  const sentences = texts('dd');

  // A term the page lists without its words in the locale file would print the key instead.
  assert.deepEqual([...terms, ...sentences].filter((text) => !text || text.includes('clients.')), []);
  assert.equal(sentences.length, terms.length);
  assert.equal(sentences.some((sentence) => sentence.includes(String(RULES.archive_days))), true);
});
