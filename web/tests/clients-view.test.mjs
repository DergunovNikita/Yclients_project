// The «Клиенты» view on its own: the real index.html (happy-dom), the real request scopes, sorting and loaders, and a
// scripted host that answers the routes of the view. What the server said is whatever the test says at that moment.
import assert from 'node:assert/strict';
import test, { afterEach, beforeEach } from 'node:test';

const { createPage } = await import('./helpers/page-env.mjs');
const bootPage = createPage({ routes: {} });
const { createClientsView, matchingRows, ruleNumbers } = await import('../src/clientsView.js');
const { createLatestRequestScope } = await import('../src/dashboardRequestState.js');
await bootPage.close();

const STATUSES = '/dashboard/clients/statuses';
const LIST = '/dashboard/clients/list';
const CALLS = '/dashboard/clients/calls';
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
const list = (status, rows, total = rows.length, held = 0) => ({
  today: '2026-12-27',
  status,
  total,
  hidden: rows.filter((row) => row.call?.hidden).length,
  held,
  callback_days: { min: '2026-12-28', max: '2027-03-27' },
  rows,
});
// What the server says about the calls of a person's pause: by default a call nobody answered today, which hides them.
const call = (more = {}) => ({
  mark_id: 7,
  outcome: 'no_answer',
  mark_day: '2026-12-27',
  return_on: '2026-12-29',
  hidden: true,
  attempts: 1,
  author: 'Maria Desk',
  can_cancel: true,
  ...more,
});
const HOLDOUT = '/dashboard/clients/holdout';
// The switch «каждый пятый без звонка» as the counters send it to whoever may turn it.
const holdout = (enabled, startedOn = enabled ? '2026-12-20' : null) => ({ enabled, started_on: startedOn });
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
let readOnly;
// What the reader answers to «turn it off?», and how many times they were asked.
let confirmAnswer;
let confirmAsked;

const byId = (id) => doc.getElementById(id);
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const fire = (element, type) => element.dispatchEvent(new page.window.Event(type, { bubbles: true }));
const statusButton = (code) => byId('clients-statuses').querySelector(`button[data-status="${code}"]`);
const shownNames = () => [...byId('clients-list-table').querySelectorAll('tbody tr.client-row')]
  .map((row) => row.querySelector('td').textContent);
const callsTo = (path) => calls.filter((request) => request.path === path);
const writes = () => calls.filter((request) => request.method);
const callRow = (id) => byId('clients-list-table').querySelector(`tbody tr.client-call-row[data-client-id="${id}"]`);
const outcomeButton = (id, outcome) => callRow(id).querySelector(`button[data-call-outcome="${outcome}"]`);
const offeredOutcomes = (id) => [...callRow(id).querySelectorAll('button[data-call-outcome]')]
  .map((button) => button.getAttribute('data-call-outcome'));
const switchLine = () => byId('clients-holdout');
const switchButton = () => byId('clients-holdout-switch');
const showMarked = (on) => {
  byId('clients-show-marked').checked = on;
  fire(byId('clients-show-marked'), 'change');
};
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
      postJson: async (path, body) => {
        calls.push({ method: 'POST', path, body });
        const data = await answers.mark(body);
        if (data instanceof Error) throw data;
        return { data };
      },
      deleteJson: async (path) => {
        calls.push({ method: 'DELETE', path });
        const data = await answers.cancel(path);
        if (data instanceof Error) throw data;
        return { data };
      },
      putJson: async (path, body) => {
        calls.push({ method: 'PUT', path, body });
        const data = await answers.switch(body);
        if (data instanceof Error) throw data;
        return { data };
      },
      readOnly: () => readOnly,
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
  readOnly = false;
  answers = {
    [STATUSES]: () => counters(),
    [LIST]: ({ status }) => list(status, [person(1, 'Anton'), person(2, 'Boris')]),
    mark: ({ outcome }) => ({ call: call({ outcome }) }),
    cancel: () => ({ call: null }),
    switch: ({ enabled }) => ({ holdout: holdout(enabled, enabled ? '2026-12-27' : null) }),
  };
  confirmAnswer = true;
  confirmAsked = 0;
  globalThis.confirm = () => {
    confirmAsked += 1;
    return confirmAnswer;
  };
  build();
});

afterEach(async () => {
  view.resetForSession();
  delete globalThis.confirm;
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

// --- the call log ------------------------------------------------------------------------------------------------

const openRegulars = async () => {
  await view.load();
  click(statusButton('regular'));
  await settle();
};
const refusal = (status, detail) => Object.assign(new Error(detail), { status });

test('an outcome pressed under a client sends who and what, and nothing else about them', async () => {
  await openRegulars();

  click(outcomeButton(2, 'refused'));
  await settle();

  assert.deepEqual(writes(), [{ method: 'POST', path: CALLS, body: { client_id: 2, outcome: 'refused' } }]);
});

test('a client marked a moment ago stays in view with the way back, and is out of the list when it is read again', async () => {
  await openRegulars();
  answers[LIST] = ({ status }) => list(status, [person(1, 'Anton', { call: call() }), person(2, 'Boris')]);

  click(outcomeButton(1, 'no_answer'));
  await settle();

  assert.deepEqual(shownNames(), ['Anton', 'Boris']);
  assert.deepEqual(offeredOutcomes(1), []);
  assert.ok(callRow(1).querySelector('button[data-call-cancel]'));

  click(byId('clients-load'));
  await settle();
  await settle();

  assert.deepEqual(shownNames(), ['Boris']);
});

test('the switch brings the clients hidden by marks back into the table and takes them away again', async () => {
  answers[LIST] = ({ status }) => list(status, [person(1, 'Anton', { call: call() }), person(2, 'Boris')]);
  await openRegulars();
  assert.deepEqual(shownNames(), ['Boris']);

  showMarked(true);
  assert.deepEqual(shownNames(), ['Anton', 'Boris']);

  showMarked(false);
  assert.deepEqual(shownNames(), ['Boris']);
});

test('the list says how many clients the marks hide, and the number follows a mark and its cancel', async () => {
  const hiddenInHeader = () => byId('clients-list-meta').textContent.replace(/\D+/g, ' ').trim().split(' ');
  answers[LIST] = ({ status }) => list(status, [
    person(1, 'Anton', { call: call() }), person(2, 'Boris'), person(3, 'Viktor'),
  ]);
  await openRegulars();
  // Two in the table, one hidden.
  assert.deepEqual(hiddenInHeader(), ['2', '1']);

  click(outcomeButton(2, 'refused'));
  await settle();
  assert.deepEqual(hiddenInHeader(), ['2', '2']);

  click(callRow(2).querySelector('button[data-call-cancel]'));
  await settle();
  assert.deepEqual(hiddenInHeader(), ['2', '1']);
});

test('a cancel takes back that very mark and the client can be marked again', async () => {
  await openRegulars();
  answers.mark = () => ({ call: call({ mark_id: 41 }) });
  click(outcomeButton(1, 'no_answer'));
  await settle();

  click(callRow(1).querySelector('button[data-call-cancel]'));
  await settle();

  assert.deepEqual(writes().at(-1), { method: 'DELETE', path: `${CALLS}/41` });
  assert.deepEqual(offeredOutcomes(1), ['booked', 'callback', 'no_answer', 'refused']);
});

test('a mark of somebody else or of another day offers no cancel, only another outcome', async () => {
  answers[LIST] = ({ status }) => list(status, [person(1, 'Anton', { call: call({ can_cancel: false }) })]);
  await openRegulars();
  showMarked(true);

  assert.equal(callRow(1).querySelector('button[data-call-cancel]'), null);
  click(callRow(1).querySelector('button[data-call-open]'));
  click(outcomeButton(1, 'booked'));
  await settle();

  assert.deepEqual(writes(), [{ method: 'POST', path: CALLS, body: { client_id: 1, outcome: 'booked' } }]);
});

test('«call back» asks for the day before anything is sent, within the days the server offered', async () => {
  await openRegulars();

  click(outcomeButton(1, 'callback'));

  assert.deepEqual(writes(), []);
  const day = callRow(1).querySelector('input[type="date"]');
  assert.deepEqual([day.getAttribute('min'), day.getAttribute('max')], ['2026-12-28', '2027-03-27']);

  day.value = '2027-01-12';
  callRow(1).querySelector('form').dispatchEvent(new page.window.Event('submit', { bubbles: true, cancelable: true }));
  await settle();

  assert.deepEqual(writes(), [{
    method: 'POST', path: CALLS, body: { client_id: 1, outcome: 'callback', callback_day: '2027-01-12' },
  }]);
});

test('a day outside the offered ones is not sent', async () => {
  await openRegulars();
  click(outcomeButton(1, 'callback'));

  for (const wrong of ['2026-12-27', '2027-03-28', '']) {
    callRow(1).querySelector('input[type="date"]').value = wrong;
    callRow(1).querySelector('form').dispatchEvent(new page.window.Event('submit', { bubbles: true, cancelable: true }));
  }
  await settle();

  assert.deepEqual(writes(), []);
});

test('a «call back» that failed keeps the chosen day in the field, and saving again sends that day', async () => {
  const dayField = () => callRow(1).querySelector('input[type="date"]');
  const save = () => callRow(1).querySelector('form')
    .dispatchEvent(new page.window.Event('submit', { bubbles: true, cancelable: true }));
  answers.mark = () => new Error('temporarily unavailable');
  await openRegulars();
  click(outcomeButton(1, 'callback'));
  dayField().value = '2027-01-12';

  save();
  await settle();

  // The row was drawn again around the failed write: the day must not fall back to the first offered one.
  assert.equal(dayField().value, '2027-01-12');

  save();
  await settle();

  assert.deepEqual(writes().map((request) => request.body.callback_day), ['2027-01-12', '2027-01-12']);
});

test('only one client has its day or outcomes unfolded at a time, and «back» folds them', async () => {
  await openRegulars();

  click(outcomeButton(1, 'callback'));
  click(outcomeButton(2, 'callback'));

  assert.equal(callRow(1).querySelector('input[type="date"]'), null);
  assert.ok(callRow(2).querySelector('input[type="date"]'));

  click(callRow(2).querySelector('button[data-call-close]'));

  assert.equal(callRow(2).querySelector('input[type="date"]'), null);
  assert.deepEqual(offeredOutcomes(2), ['booked', 'callback', 'no_answer', 'refused']);
});

test('a second press while a mark is on its way sends nothing', async () => {
  const slow = deferred();
  answers.mark = () => slow.promise;
  await openRegulars();

  click(outcomeButton(1, 'refused'));
  click(outcomeButton(1, 'refused'));
  click(outcomeButton(1, 'booked'));
  // Another client is not held up by it.
  click(outcomeButton(2, 'booked'));
  slow.resolve({ call: call() });
  await settle();

  assert.deepEqual(writes().map((request) => request.body), [
    { client_id: 1, outcome: 'refused' }, { client_id: 2, outcome: 'booked' },
  ]);
});

test('a mark that failed says so, and its repeat sends the same mark and takes the message away', async () => {
  answers.mark = () => new Error('temporarily unavailable');
  await openRegulars();

  click(outcomeButton(1, 'refused'));
  await settle();

  assert.equal(pageMessage?.message, 'temporarily unavailable');
  assert.deepEqual(offeredOutcomes(1), ['booked', 'callback', 'no_answer', 'refused']);
  answers.mark = () => ({ call: call({ outcome: 'refused', return_on: null }) });

  await pageMessage.retry();

  assert.deepEqual(writes().map((request) => request.body), [
    { client_id: 1, outcome: 'refused' }, { client_id: 1, outcome: 'refused' },
  ]);
  assert.equal(pageMessage, null);
  assert.ok(callRow(1).querySelector('button[data-call-cancel]'));
});

test('a mark of another client that goes through leaves the message and the repeat of the failed one', async () => {
  answers.mark = () => new Error('temporarily unavailable');
  await openRegulars();
  click(outcomeButton(1, 'refused'));
  await settle();
  answers.mark = () => ({ call: call() });

  click(outcomeButton(2, 'booked'));
  await settle();

  assert.equal(pageMessage?.message, 'temporarily unavailable');
  await pageMessage.retry();
  assert.deepEqual(writes().map((request) => request.body), [
    { client_id: 1, outcome: 'refused' }, { client_id: 2, outcome: 'booked' }, { client_id: 1, outcome: 'refused' },
  ]);
  assert.equal(pageMessage, null);
});

test('a mark the server no longer takes because the list is behind reads the list again instead of offering a repeat', async () => {
  const cases = [
    [() => click(outcomeButton(1, 'refused')), refusal(404, 'Client is not in the lists of your branches')],
    [() => click(callRow(1).querySelector('button[data-call-cancel]')), refusal(404, 'Call mark not found')],
    [
      () => click(callRow(1).querySelector('button[data-call-cancel]')),
      refusal(403, 'Only the author can cancel a call mark, on the day it was made'),
    ],
  ];
  for (const [press, error] of cases) {
    answers[LIST] = ({ status }) => list(status, [person(1, 'Anton')]);
    answers.mark = () => ({ call: call() });
    await openRegulars();
    if (error.message !== 'Client is not in the lists of your branches') {
      click(outcomeButton(1, 'no_answer'));
      await settle();
    }
    answers.mark = () => error;
    answers.cancel = () => error;
    const listsRead = callsTo(LIST).length;

    press();
    await settle();
    await settle();

    assert.equal(callsTo(LIST).length, listsRead + 1, error.message);
    assert.equal(pageMessage?.retry ?? null, null, error.message);
    // Said in the page's words, not in the server's English.
    assert.notEqual(pageMessage?.message, error.message);
    click(statusButton('regular'));
  }
});

test('a refusal that is not about a stale list is shown as it came', async () => {
  answers.mark = () => refusal(403, 'Client lists are not allowed for this role');
  await openRegulars();

  click(outcomeButton(1, 'refused'));
  await settle();

  assert.equal(pageMessage?.message, 'Client lists are not allowed for this role');
  assert.equal(callsTo(LIST).length, 1);
});

test('a 404 of a route that is not served is a failed mark with a repeat, not a stale list', async () => {
  const notServed = refusal(404, 'The data could not be loaded');
  const presses = [
    () => click(outcomeButton(1, 'refused')),
    () => click(callRow(1).querySelector('button[data-call-cancel]')),
  ];
  for (const press of presses) {
    answers.mark = () => ({ call: call() });
    await openRegulars();
    if (press === presses[1]) {
      click(outcomeButton(1, 'no_answer'));
      await settle();
    }
    answers.mark = () => notServed;
    answers.cancel = () => notServed;
    const listsRead = callsTo(LIST).length;
    const written = writes().length;

    press();
    await settle();
    await settle();

    assert.equal(pageMessage?.message, notServed.message);
    assert.equal(callsTo(LIST).length, listsRead);
    await pageMessage.retry();
    assert.equal(writes().length, written + 2);
    click(statusButton('regular'));
  }
});

test('closing the list takes the message of a failed mark away with it', async () => {
  answers.mark = () => new Error('temporarily unavailable');
  await openRegulars();
  click(outcomeButton(1, 'refused'));
  await settle();

  click(statusButton('regular'));

  assert.equal(pageMessage, null);
});

test('a mark answered or failed after its client left the screen draws nothing and says nothing', async () => {
  for (const answer of [{ call: call() }, new Error('temporarily unavailable')]) {
    const slow = deferred();
    answers.mark = () => slow.promise;
    answers[LIST] = ({ status }) => list(status, status === 'regular' ? [person(1, 'Anton')] : [person(3, 'Viktor')]);
    await openRegulars();
    click(outcomeButton(1, 'refused'));

    click(statusButton('at_risk'));
    await settle();
    slow.resolve(answer);
    await settle();

    assert.deepEqual(shownNames(), ['Viktor']);
    assert.deepEqual(offeredOutcomes(3), ['booked', 'callback', 'no_answer', 'refused']);
    assert.equal(pageMessage, null);
    click(statusButton('at_risk'));
  }
});

test('a list read again while a mark is on its way does not offer that client a second mark', async () => {
  const slow = deferred();
  answers.mark = () => slow.promise;
  await openRegulars();
  click(outcomeButton(1, 'refused'));

  click(byId('clients-load'));
  await settle();
  await settle();

  assert.equal(outcomeButton(1, 'booked').disabled, true);
  assert.equal(outcomeButton(2, 'booked').disabled, false);
  slow.resolve({ call: call() });
  await settle();
});

test('a mark answered after the list was read again shows on the client the fresh list still called unmarked', async () => {
  const slow = deferred();
  answers.mark = () => slow.promise;
  await openRegulars();
  click(outcomeButton(1, 'refused'));
  // The list is read again before the server has stored the mark: it still says nobody called Anton.
  click(byId('clients-load'));
  await settle();
  await settle();

  slow.resolve({ call: call({ outcome: 'refused', return_on: null }) });
  await settle();

  assert.deepEqual(offeredOutcomes(1), []);
  assert.ok(callRow(1).querySelector('button[data-call-cancel]'));
  assert.equal(byId('clients-list-meta').textContent.replace(/\D+/g, ' ').trim(), '2 1');
});

test('a mark answered after a fresh list already hid its client does not bring them back into the table', async () => {
  const slow = deferred();
  answers.mark = () => slow.promise;
  await openRegulars();
  click(outcomeButton(1, 'refused'));
  answers[LIST] = ({ status }) => list(status, [person(1, 'Anton', { call: call() }), person(2, 'Boris')]);
  click(byId('clients-load'));
  await settle();
  await settle();

  slow.resolve({ call: call() });
  await settle();
  fire(byId('clients-list-search'), 'input');

  assert.deepEqual(shownNames(), ['Boris']);
  assert.equal(byId('clients-list-meta').textContent.replace(/\D+/g, ' ').trim(), '1 1');
});

test('the repeat of a failed mark sends nothing while another mark of that client is on its way', async () => {
  answers.mark = () => new Error('temporarily unavailable');
  await openRegulars();
  click(outcomeButton(1, 'refused'));
  await settle();
  const slow = deferred();
  answers.mark = () => slow.promise;
  click(outcomeButton(1, 'booked'));

  await pageMessage.retry();
  slow.resolve({ call: call({ outcome: 'booked' }) });
  await settle();

  assert.deepEqual(writes().map((request) => request.body.outcome), ['refused', 'booked']);
});

test('a mark answered after the session ended is not drawn for whoever signs in next', async () => {
  const slow = deferred();
  answers.mark = () => slow.promise;
  await openRegulars();
  click(outcomeButton(1, 'refused'));

  view.resetForSession();
  await openRegulars();
  slow.resolve({ call: call() });
  await settle();

  assert.deepEqual(offeredOutcomes(1), ['booked', 'callback', 'no_answer', 'refused']);
  assert.equal(outcomeButton(1, 'booked').disabled, false);
});

test('a client who is back in the list comes with who marked what before, and can be marked again', async () => {
  answers[LIST] = ({ status }) => list(status, [
    person(1, 'Anton', { call: call({ hidden: false, attempts: 2 }) }), person(2, 'Boris'),
  ]);
  await openRegulars();

  assert.deepEqual(shownNames(), ['Anton', 'Boris']);
  assert.equal(callRow(1).textContent.includes('Maria Desk'), true);
  assert.equal(callRow(2).textContent.includes('Maria Desk'), false);
  assert.deepEqual(offeredOutcomes(1), ['booked', 'callback', 'no_answer', 'refused']);
});

test('a sentence is there for every way a mark can read, so that no key is printed instead', async () => {
  const states = [
    call({ outcome: 'booked' }), call({ outcome: 'callback' }), call(), call({ return_on: null, attempts: 3 }),
    call({ outcome: 'refused', return_on: null }),
    call({ outcome: 'booked', hidden: false }), call({ outcome: 'callback', hidden: false }),
    call({ outcome: 'callback', hidden: false, return_on: '2026-12-27' }), call({ hidden: false }),
  ];
  answers[LIST] = ({ status }) => list(status, states.map((state, index) => person(index + 1, `P${index + 1}`, {
    call: state,
  })));
  await openRegulars();
  showMarked(true);

  const notes = states.map((_, index) => callRow(index + 1).textContent);

  assert.deepEqual(notes.filter((note) => note.includes('clients.')), []);
  assert.equal(new Set(notes.map((note) => note.split('Maria Desk')[0].trim())).size, states.length);
  assert.equal(byId('clients-call-hint').textContent.includes('clients.'), false);
});

test('the demo network draws nothing that writes: no outcome buttons and no switch', async () => {
  readOnly = true;
  await openRegulars();

  assert.deepEqual(shownNames(), ['Anton', 'Boris']);
  assert.equal(callRow(1), null);
  assert.equal(byId('clients-show-marked-box').hidden, true);
  assert.equal(byId('clients-call-hint').hidden, true);
});

test('the end of a session leaves no mark of a call in the page either', async () => {
  answers[LIST] = ({ status }) => list(status, [person(1, 'Anton', { call: call({ hidden: false }) })]);
  await openRegulars();

  view.resetForSession();

  assert.equal(byId('clients-view').textContent.includes('Maria Desk'), false);
});

// --- «каждый пятый без звонка» ---------------------------------------------------------------------------------------

test('the list says how many of the status are left without a call, next to the ones the marks hide', async () => {
  answers[LIST] = ({ status }) => list(status, [person(1, 'Anton', { call: call() }), person(2, 'Boris')], 2, 3);
  await openRegulars();

  // One in the table, one hidden by a mark, three left without a call.
  assert.equal(byId('clients-list-meta').textContent.replace(/\D+/g, ' ').trim(), '1 1 3');
  assert.equal(byId('clients-held-hint').hidden, false);
  assert.equal(byId('clients-held-hint').textContent.includes('clients.'), false);
});

test('whoever has the switch on the page is not told its two sentences a second time over the list', async () => {
  answers[STATUSES] = () => counters({ holdout: holdout(true) });
  answers[LIST] = ({ status }) => list(status, [person(2, 'Boris')], 1, 3);
  await openRegulars();

  assert.equal(byId('clients-list-meta').textContent.replace(/\D+/g, ' ').trim(), '1 3');
  assert.equal(byId('clients-held-hint').hidden, true);
});

test('a list nobody is held in says nothing about it', async () => {
  await openRegulars();

  assert.equal(byId('clients-list-meta').textContent.replace(/\D+/g, ' ').trim(), '2');
  assert.equal(byId('clients-held-hint').hidden, true);
});

test('the sentence about the held of one status does not stay over the list of the next one', async () => {
  answers[LIST] = ({ status }) => list(status, [person(1, 'Anton')], 1, status === 'regular' ? 2 : 0);
  await openRegulars();
  const slow = deferred();
  answers[LIST] = () => slow.promise;

  click(statusButton('at_risk'));

  assert.equal(byId('clients-held-hint').hidden, true);
  slow.resolve(list('at_risk', [person(3, 'Risky')]));
  await settle();
  assert.equal(byId('clients-held-hint').hidden, true);
});

test('a status whose every client is held does not read as a status nobody holds', async () => {
  answers[LIST] = ({ status }) => list(status, []);
  await openRegulars();
  const nobody = byId('clients-list-empty').textContent;
  answers[LIST] = ({ status }) => list(status, [], 0, 2);

  click(byId('clients-load'));
  await settle();
  await settle();

  assert.equal(byId('clients-list-empty').hidden, false);
  assert.notEqual(byId('clients-list-empty').textContent, nobody);
  assert.equal(byId('clients-list-empty').textContent.includes('clients.'), false);
});

test('the switch is drawn only for whoever the counters sent its state to', async () => {
  await view.load();
  assert.equal(switchLine().hidden, true);

  answers[STATUSES] = () => counters({ holdout: holdout(false) });
  await view.load();

  assert.equal(switchLine().hidden, false);
  assert.equal(switchLine().textContent.includes('clients.'), false);
});

test('a switch that is on says the day it was turned on', async () => {
  answers[STATUSES] = () => counters({ holdout: holdout(true, '2026-12-20') });
  await view.load();
  const since = byId('clients-holdout-state').textContent;

  answers[STATUSES] = () => counters({ holdout: holdout(true, '2026-12-21') });
  await view.load();

  assert.notEqual(byId('clients-holdout-state').textContent, since);
});

test('the demo network draws no switch even when its state arrives', async () => {
  readOnly = true;
  answers[STATUSES] = () => counters({ holdout: holdout(true) });

  await view.load();

  assert.equal(switchLine().hidden, true);
});

test('a press turns the switch on, the line says since when, and the open list is read again', async () => {
  answers[STATUSES] = () => counters({ holdout: holdout(false) });
  await openRegulars();
  const off = byId('clients-holdout-state').textContent;
  answers[LIST] = ({ status }) => list(status, [person(2, 'Boris')], 1, 1);

  click(switchButton());
  await settle();
  await settle();

  assert.deepEqual(writes(), [{ method: 'PUT', path: HOLDOUT, body: { enabled: true } }]);
  assert.equal(confirmAsked, 0);
  assert.notEqual(byId('clients-holdout-state').textContent, off);
  // Whoever is left without a call is gone from the table at once.
  assert.deepEqual(shownNames(), ['Boris']);
});

test('turning the switch off is asked about first: a refusal sends nothing, a yes sends it', async () => {
  answers[STATUSES] = () => counters({ holdout: holdout(true) });
  await view.load();

  confirmAnswer = false;
  click(switchButton());
  await settle();
  assert.equal(confirmAsked, 1);
  assert.deepEqual(writes(), []);

  confirmAnswer = true;
  click(switchButton());
  await settle();

  assert.deepEqual(writes().map((request) => request.body), [{ enabled: false }]);
  // The next press would turn it on again.
  click(switchButton());
  await settle();
  assert.deepEqual(writes().map((request) => request.body), [{ enabled: false }, { enabled: true }]);
});

test('a second press while the switch is on its way sends nothing', async () => {
  answers[STATUSES] = () => counters({ holdout: holdout(false) });
  await view.load();
  const slow = deferred();
  answers.switch = () => slow.promise;

  click(switchButton());
  click(switchButton());
  assert.equal(switchButton().disabled, true);
  slow.resolve({ holdout: holdout(true) });
  await settle();

  assert.equal(writes().length, 1);
  assert.equal(switchButton().disabled, false);
});

test('a switch that failed says so, and its repeat asks for the same state, not the opposite', async () => {
  answers[STATUSES] = () => counters({ holdout: holdout(false) });
  await view.load();
  answers.switch = () => new Error('temporarily unavailable');

  click(switchButton());
  await settle();

  assert.equal(pageMessage?.message, 'temporarily unavailable');
  answers.switch = ({ enabled }) => ({ holdout: holdout(enabled) });

  await pageMessage.retry();

  assert.deepEqual(writes().map((request) => request.body), [{ enabled: true }, { enabled: true }]);
  assert.equal(pageMessage, null);
});

test('counters read while the switch is on its way do not draw the state it is leaving', async () => {
  answers[STATUSES] = () => counters({ holdout: holdout(false) });
  await view.load();
  const off = byId('clients-holdout-state').textContent;
  const slow = deferred();
  answers.switch = () => slow.promise;

  click(switchButton());
  await view.load();
  slow.resolve({ holdout: holdout(true) });
  await settle();

  assert.notEqual(byId('clients-holdout-state').textContent, off);
});

test('the end of a session takes the switch out of the page, and its late answer draws nothing', async () => {
  answers[STATUSES] = () => counters({ holdout: holdout(false) });
  await view.load();
  const slow = deferred();
  answers.switch = () => slow.promise;
  click(switchButton());

  view.resetForSession();
  slow.resolve({ holdout: holdout(true) });
  await settle();

  assert.equal(switchLine().hidden, true);
});
