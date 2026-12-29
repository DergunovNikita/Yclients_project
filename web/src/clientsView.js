// The «Клиенты» view: how many people of the network hold each status today, and the list behind a status.
// The counters are numbers only. The list carries names and phones: it is fetched on a click by a route that records
// who opened it, and it has neither a snapshot nor an export — it is for calling people, not for passing around.
// Under every person of the list is the call log: how a call went is marked with a button, the mark takes the person
// out of the list for a while (the server decides for how long and says so in `row.call`), and a wrong mark is taken
// back. Some people of a status may be left without a call on purpose («каждый пятый без звонка»): the server does
// not send them at all, only their number, and whoever may turn that switch gets its state with the counters.
// main.js owns the page; everything of it arrives through `host`.
import { enhanceSelect } from './customSelect.js';
import { createLatestRequestScope } from './dashboardRequestState.js';
import { escapeHtml } from './html.js';
import { intlLocale, t } from './i18n.js';
import { mountLoader } from './loader.js';
import { idListParam, keepListed, selectedValues, setSelectedValues } from './multiSelect.js';
import { formatPhone, phoneDigits, phoneHref } from './phone.js';
import { formatDate, formatNumber } from './reports/format.js';
import { branchesForAssignment } from './reportingWindow.js';
import { mountSortHeaders } from './tableSort.js';
import { runViewLoad } from './viewLoad.js';
import './tableSort.css';
import './clientsView.css';

export const CLIENTS_VIEW = 'clients';
const SORT_STORAGE_KEY = 'portal-table-sort/v1/dashboard/clients';
const CALLS_PATH = '/dashboard/clients/calls';
const HOLDOUT_PATH = '/dashboard/clients/holdout';
// The order of the buttons: the good news first.
const CALL_OUTCOMES = ['booked', 'callback', 'no_answer', 'refused'];
// The server's refusal to cancel somebody else's or yesterday's mark (`CALL_CANCEL_DENIED_DETAIL` in
// dashboard_routes.py), said here in the page's own words. Any other 403 of these routes is printed as it came.
const CANCEL_DENIED_DETAIL = 'Only the author can cancel a call mark, on the day it was made';
// The two 404s that mean the page is behind the server (`CLIENT_NOT_LISTED_DETAIL` and `CALL_MARK_NOT_FOUND_DETAIL`
// in dashboard_routes.py). Any other 404 is a route that is not served: a failed mark, not a stale list.
const STALE_LIST_DETAILS = ['Client is not in the lists of your branches', 'Call mark not found'];
const LIST_COLUMNS = 9;

// The owner asked for emoji on client statuses (26.12.2026); they are decoration, the name says the same in words.
const STATUS_EMOJI = {
  new: '🆕',
  starting: '🌱',
  regular: '⭐',
  returned: '🔁',
  cooling: '🧊',
  at_risk: '⚠️',
  lost: '💤',
  one_time: '1️⃣',
  archive: '🗄️',
};

// What the fold-out explains after the statuses: the two yardsticks of the rule and where its numbers come from.
const RULE_TERMS = ['rhythm', 'late', 'origin'];

const SORT_COLUMNS = {
  name: { value: (row) => row.name },
  visits: { value: (row) => row.visits, firstDir: 'desc' },
  last_visit: { value: (row) => row.last_visit, firstDir: 'desc' },
  days_since: { value: (row) => row.days_since, firstDir: 'desc' },
  rhythm_days: { value: (row) => row.rhythm_days },
  branch: { value: (row) => row.branch },
  staff: { value: (row) => row.staff },
  booked_date: { value: (row) => row.booked_date },
};

export function statusLabel(code) {
  return t(`clients.status.${code}`);
}

/** Lower case with «ё» read as «е»: the way a name is typed into a search field. */
export function searchText(value) {
  return String(value ?? '').toLowerCase().replaceAll('ё', 'е').trim();
}

/**
 * Rows a typed query keeps: a piece of the name, branch or master, or at least three digits of the phone
 * (typed with any spaces, brackets and dashes; a number dialled the Russian way, from 8, finds the stored +7).
 */
export function matchingRows(rows, query) {
  const needle = searchText(query);
  if (!needle) return rows;
  const digits = phoneDigits(query);
  const dialled = digits.length < 3 ? [] : [digits, ...(digits[0] === '8' ? [`7${digits.slice(1)}`] : [])];
  return rows.filter((row) => (
    [row.name, row.branch, row.staff].some((text) => searchText(text).includes(needle))
    || dialled.some((number) => phoneDigits(row.phone).includes(number))
  ));
}

/** The numbers of the status rule, written the way the page's language writes them. */
export function ruleNumbers(rules) {
  return Object.fromEntries(
    Object.entries(rules || {}).map(([key, value]) => [key, Number(value).toLocaleString(intlLocale())]),
  );
}

function statusCardHtml(status, selected) {
  const label = `<span class="client-status__label"><span aria-hidden="true">${STATUS_EMOJI[status.code] || ''}</span> ${
    escapeHtml(statusLabel(status.code))}</span>`;
  const value = `<span class="client-status__value">${formatNumber(status.clients)}</span>`;
  const note = `<span class="client-status__note">${
    status.booked ? escapeHtml(t('clients.booked', { count: formatNumber(status.booked) })) : ''}</span>`;
  if (!status.listed) {
    return `<div class="client-status client-status--static" data-status="${escapeHtml(status.code)}">${label}${value}${note}</div>`;
  }
  return `<button type="button" class="client-status" data-status="${escapeHtml(status.code)}" aria-pressed="${
    status.code === selected}">${label}${value}${note}</button>`;
}

function phoneCellHtml(phone) {
  if (!phone) return '—';
  const href = phoneHref(phone);
  const text = escapeHtml(formatPhone(phone));
  return href ? `<a href="${escapeHtml(href)}">${text}</a>` : text;
}

function clientRowHtml(row) {
  return `<tr class="client-row${row.call?.hidden ? ' is-marked' : ''}" data-client-id="${escapeHtml(row.client_id)}">
    <td>${escapeHtml(row.name || '—')}</td>
    <td class="client-phone">${phoneCellHtml(row.phone)}</td>
    <td class="number">${formatNumber(row.visits)}</td>
    <td>${escapeHtml(formatDate(row.last_visit))}</td>
    <td class="number">${formatNumber(row.days_since)}</td>
    <td class="number">${formatNumber(row.rhythm_days)}</td>
    <td>${escapeHtml(row.branch || '—')}</td>
    <td>${escapeHtml(row.staff || '—')}</td>
    <td>${escapeHtml(formatDate(row.booked_date))}</td>
  </tr>`;
}

/** What the marks of a person's current pause say, in plain words: why they are out of the list or back in it. */
function callNote(call, today) {
  let key = `inForce.${call.outcome}`;
  if (!call.hidden) {
    key = call.outcome === 'callback' && call.return_on === today ? 'returned.callback_today' : `returned.${call.outcome}`;
  } else if (call.outcome === 'no_answer' && !call.return_on) {
    key = 'inForce.no_answer_last';
  }
  const text = t(`clients.call.${key}`, {
    day: formatDate(call.mark_day),
    return: formatDate(call.return_on),
    attempts: formatNumber(call.attempts),
  });
  return call.author ? `${text} ${t('clients.call.author', { author: call.author })}` : text;
}

/**
 * @param {object} deps
 * @param {HTMLElement} deps.root the view's `<section>`
 * @param {object} deps.host `fetchJson`, `postJson` and `deleteJson` (the call marks), `putJson` (the switch
 *   «каждый пятый без звонка»), `fillBranchSelect`,
 *   `setFilterLoading`, `showError`, `clearErrorOf(retry)` (clears the page message only when it offers that retry),
 *   `isSupersededRequest`, getters `viewLoadHost()`, `branchOptions()`, `today()` (the branch day, `YYYY-MM-DD`) and
 *   `readOnly()` (the demo network: nothing that writes is drawn)
 */
export function createClientsView({ root, host }) {
  const find = (selector) => root.querySelector(selector);
  const els = {
    branch: find('#clients-branch'),
    load: find('#clients-load'),
    meta: find('#clients-statuses-meta'),
    statuses: find('#clients-statuses'),
    rules: find('#clients-rules'),
    listPanel: find('#clients-list-panel'),
    listTitle: find('#clients-list-title'),
    listMeta: find('#clients-list-meta'),
    search: find('#clients-list-search'),
    showMarked: find('#clients-show-marked'),
    showMarkedBox: find('#clients-show-marked-box'),
    callHint: find('#clients-call-hint'),
    heldHint: find('#clients-held-hint'),
    holdout: find('#clients-holdout'),
    holdoutState: find('#clients-holdout-state'),
    holdoutSwitch: find('#clients-holdout-switch'),
    holdoutAbout: find('#clients-holdout-about'),
    table: find('#clients-list-table'),
    body: find('#clients-list-table tbody'),
    tableBox: find('#clients-list-box'),
    empty: find('#clients-list-empty'),
  };
  const branchDropdown = enhanceSelect(els.branch, {
    placeholder: t('dash.allBranches'),
    commitOnClose: true,
    clearable: true,
  });
  const listScope = createLatestRequestScope();
  const listLoader = mountLoader(els.listPanel.querySelector('.view-loader'), { t });
  const collator = new Intl.Collator(intlLocale(), { numeric: true, sensitivity: 'base' });
  let sort = null;
  // `status` is the open list's status; `list` is the payload on screen (it may lag behind `status` while loading).
  // The call log of the list on screen: `kept` — people marked since it arrived, who stay in view so that a wrong
  // click can be taken back; `open` — the one row whose outcome buttons or callback day are unfolded
  // (`{ clientId, mode: 'outcomes' | 'callback', day }`; `day` is the callback day once it was sent: the row is drawn
  // again around the write, and a failed one must leave the chosen day in the field, not the first offered one);
  // `busy` — people with a mark on its way to the server. `busy` outlives a list payload (a reload must not offer
  // the buttons of a mark still being written) and is replaced only with the session, so its identity also tells an
  // answer that belongs to the previous one.
  // `holdout` — the switch «каждый пятый без звонка» as the counters sent it (`{ enabled, started_on }`), or null for
  // everybody who may not turn it; `switching` — the state a press asked for while its answer is on the way;
  // `failedSwitch` — the state a failed press asked for, which «repeat» asks for again;
  // `numbers` — the rule's numbers of the latest counters, for the sentences drawn after them.
  const state = {
    status: null, list: null, query: '',
    showMarked: false, kept: new Set(), open: null, busy: new Set(), failedCall: null,
    holdout: null, switching: null, failedSwitch: null, numbers: {},
  };

  const scope = () => ({ company_ids: idListParam(selectedValues(els.branch)) });
  // One function for the life of the view: the page's message is known to be the list's by the retry it offers.
  const retryList = () => loadList();
  // The same for a mark that failed (`failedCall` — whose and how to send it again): «repeat» sends that mark again.
  const retryCall = () => state.failedCall?.send();
  // And for the switch: «repeat» asks for the state the failed press asked for, not for the opposite of what is drawn.
  const retrySwitch = () => (state.failedSwitch === null ? null : switchHoldout(state.failedSwitch));

  function paintPressed() {
    els.statuses.querySelectorAll('button[data-status]').forEach((button) => {
      button.setAttribute('aria-pressed', String(button.dataset.status === state.status));
    });
  }

  // The switch is drawn for whoever the counters sent its state to, unless nothing that writes is drawn at all.
  const switchDrawn = () => Boolean(state.holdout) && !host.readOnly();

  /** The owner's line: whether every n-th client is left without a call, since when, and the button that turns it. */
  function renderHoldout() {
    const { holdout } = state;
    els.holdout.hidden = !switchDrawn();
    if (els.holdout.hidden) return;
    els.holdoutState.textContent = holdout.enabled
      ? t('clients.holdout.on', { ...state.numbers, date: formatDate(holdout.started_on) })
      : t('clients.holdout.off', state.numbers);
    els.holdoutSwitch.textContent = t(holdout.enabled ? 'clients.holdout.disable' : 'clients.holdout.enable');
    els.holdoutSwitch.disabled = state.switching !== null;
    els.holdoutAbout.textContent = t('clients.rule.holdout', state.numbers);
  }

  /**
   * Turn the switch to `enabled`. The lists change with it at once (people leave or come back), so an open list
   * is read again. Asking twice for the same state is harmless: the server answers with the state it is in.
   */
  async function switchHoldout(enabled) {
    if (state.switching !== null) return;
    const session = state.busy;
    state.switching = enabled;
    renderHoldout();
    try {
      const payload = await host.putJson(HOLDOUT_PATH, { enabled });
      if (state.busy !== session) return;
      state.holdout = payload.data.holdout;
      state.failedSwitch = null;
      host.clearErrorOf(retrySwitch);
      if (state.status) void loadList();
    } catch (error) {
      if (host.isSupersededRequest(error) || state.busy !== session) return;
      state.failedSwitch = enabled;
      host.showError(error.message, { retry: retrySwitch });
    } finally {
      if (state.busy === session) {
        state.switching = null;
        renderHoldout();
      }
    }
  }

  function renderRules(rules) {
    const numbers = ruleNumbers(rules);
    state.numbers = numbers;
    const item = (termHtml, code) => `<dt>${termHtml}</dt><dd>${escapeHtml(t(`clients.rule.${code}`, numbers))}</dd>`;
    els.rules.innerHTML = [
      ...Object.keys(STATUS_EMOJI).map((code) => item(
        `<span aria-hidden="true">${STATUS_EMOJI[code]}</span> ${escapeHtml(statusLabel(code))}`,
        code,
      )),
      ...RULE_TERMS.map((code) => item(escapeHtml(t(`clients.ruleTerm.${code}`)), code)),
    ].join('');
    // How long each mark keeps a person out of the list: the same server numbers, said next to the buttons.
    els.callHint.textContent = t('clients.rule.calls', numbers);
  }

  function renderCounters(data) {
    const listed = new Set(data.statuses.filter((status) => status.listed).map((status) => status.code));
    if (state.status && !listed.has(state.status)) closeList();
    els.statuses.innerHTML = data.statuses.map((status) => statusCardHtml(status, state.status)).join('');
    els.meta.textContent = t('clients.activeCount', {
      count: formatNumber(data.active_clients),
      date: formatDate(data.today),
    });
    renderRules(data.rules);
    // Sent only to whoever may turn the switch; a press whose answer is on its way knows better than these counters.
    if (state.switching === null) state.holdout = data.holdout || null;
    renderHoldout();
    // The branches may have changed under an open list: it follows the counters.
    if (state.status) void loadList();
  }

  const rowOf = (clientId) => state.list?.rows.find((row) => row.client_id === clientId);
  // In the list by default: nobody a mark hides today, except the ones marked a moment ago.
  const inList = (row) => state.showMarked || !row.call?.hidden || state.kept.has(row.client_id);

  function callButton(attribute, label, { disabled = false, value = '', submit = false } = {}) {
    return `<button type="${submit ? 'submit' : 'button'}" class="secondary" ${attribute}="${escapeHtml(value)}"${
      disabled ? ' disabled' : ''}>${escapeHtml(label)}</button>`;
  }

  /** The call log of one person: what was marked before, and the buttons for what can be done now. */
  function callRowHtml(row) {
    const { call, client_id: clientId } = row;
    const disabled = state.busy.has(clientId);
    const mode = state.open?.clientId === clientId ? state.open.mode : null;
    let controls;
    if (mode === 'callback') {
      const { min, max } = state.list.callback_days;
      controls = `<form class="client-call__day" data-call-day>
        <label>${escapeHtml(t('clients.call.callbackDay'))}
          <input type="date" required min="${escapeHtml(min)}" max="${escapeHtml(max)}" value="${
            escapeHtml(state.open.day || min)}"${disabled ? ' disabled' : ''} />
        </label>
        ${callButton('data-call-save', t('clients.call.save'), { disabled, submit: true })}
        ${callButton('data-call-close', t('clients.call.close'), { disabled })}
      </form>`;
    } else if (call?.hidden && mode !== 'outcomes') {
      // Out of the list already: the mark is taken back by its author, or replaced by another outcome.
      controls = (call.can_cancel ? callButton('data-call-cancel', t('clients.call.cancel'), { disabled }) : '')
        + callButton('data-call-open', t('clients.call.change'), { disabled });
    } else {
      controls = CALL_OUTCOMES.map((outcome) => callButton(
        'data-call-outcome', t(`clients.call.outcome.${outcome}`), { disabled, value: outcome },
      )).join('') + (call?.hidden ? callButton('data-call-close', t('clients.call.close'), { disabled }) : '');
    }
    const note = call
      ? `<span class="client-call__note">${escapeHtml(callNote(call, state.list.today))}</span>`
      : '';
    return `<tr class="client-call-row${call?.hidden ? ' is-marked' : ''}" data-client-id="${escapeHtml(clientId)}">
      <td colspan="${LIST_COLUMNS}"><div class="client-call">${note}<span class="client-call__buttons">${
        controls}</span></div></td>
    </tr>`;
  }

  const personHtml = (row) => clientRowHtml(row) + (host.readOnly() ? '' : callRowHtml(row));

  function drawMeta(shown, matched) {
    const { rows } = state.list;
    // A search reads only the rows the server sent: over a cut list it must not speak for the whole status.
    const cut = state.list.total > rows.length;
    const counts = { shown: formatNumber(rows.length), total: formatNumber(state.list.total) };
    let noMatches = cut ? t('clients.listCutNoMatches', counts) : t('reports.searchNoMatches');
    // Everybody the server sent is hidden by a mark: «nobody found» would send the reader away from the switch.
    if (shown.length === 0) noMatches = t('clients.listAllMarked');
    // Nobody was sent, yet the counter is not zero: the people of the status are left without a call.
    const nobody = state.list.held ? t('clients.listAllHeld') : t('clients.listEmpty');
    els.empty.textContent = rows.length ? noMatches : nobody;
    let text;
    if (searchText(state.query)) {
      text = cut
        ? t('clients.listCutSearch', { ...counts, found: formatNumber(matched.length) })
        : t('reports.rowsCountFiltered', { shown: matched.length, total: shown.length });
    } else if (cut) {
      text = t('clients.listCut', counts);
    } else {
      text = t('clients.listCount', { count: formatNumber(shown.length) });
    }
    const hidden = state.list.hidden
      ? t('clients.listHidden', { count: formatNumber(state.list.hidden) })
      : '';
    const held = state.list.held ? t('clients.listHeld', { count: formatNumber(state.list.held) }) : '';
    els.listMeta.textContent = [text, hidden, held].filter(Boolean).join(' · ');
    // Why the list is shorter than the counter: nobody is named, only the rule. Whoever has the switch on the page
    // reads the same two sentences under it.
    els.heldHint.hidden = !state.list.held || switchDrawn();
    els.heldHint.textContent = els.heldHint.hidden ? '' : t('clients.rule.holdout', state.numbers);
  }

  function drawRows() {
    // Still loading or failed: there is nothing to filter, and «nobody holds this status» would be untrue.
    if (!state.list) return;
    const shown = state.list.rows.filter(inList);
    const matched = matchingRows(shown, state.query);
    els.body.innerHTML = sort.apply(matched).map(personHtml).join('');
    els.tableBox.hidden = matched.length === 0;
    els.empty.hidden = matched.length > 0;
    drawMeta(shown, matched);
  }

  /** One person's two rows drawn again in place: the rest of the table, its scroll and its focus stay as they are. */
  function redrawPerson(clientId, { focus = false } = {}) {
    const row = rowOf(clientId);
    const drawn = els.body.querySelectorAll(`tr[data-client-id="${clientId}"]`);
    if (!row || drawn.length === 0) return;
    const fresh = document.createElement('tbody');
    fresh.innerHTML = personHtml(row);
    const nodes = [...fresh.children];
    drawn[0].replaceWith(...nodes);
    [...drawn].slice(1).forEach((node) => node.remove());
    // The button that was pressed is gone with the old row: the keyboard goes on from what replaced it.
    if (focus) nodes.at(-1)?.querySelector('input:not([disabled]), button:not([disabled])')?.focus();
  }

  /** Unfold one row's buttons or day (`null` folds whatever is open); only one row is unfolded at a time. */
  function setOpen(open) {
    const previous = state.open?.clientId;
    state.open = open;
    if (previous !== undefined && previous !== open?.clientId) redrawPerson(previous, { focus: !open });
    if (open) redrawPerson(open.clientId, { focus: true });
  }

  function forgetCalls() {
    host.clearErrorOf(retryCall);
    state.kept = new Set();
    state.open = null;
    state.failedCall = null;
  }

  /** The view is being left: a list still on its way must neither draw nor report into another view. */
  function abortRequests() {
    listScope.abort();
    listLoader.stop();
  }

  function closeList() {
    abortRequests();
    // A failure or «the server is slow» about this list would be left offering a retry that does nothing.
    host.clearErrorOf(retryList);
    forgetCalls();
    state.status = null;
    state.list = null;
    state.query = '';
    state.showMarked = false;
    els.search.value = '';
    els.showMarked.checked = false;
    els.body.innerHTML = '';
    els.listPanel.hidden = true;
    paintPressed();
  }

  async function loadList() {
    const status = state.status;
    if (!status) return;
    const request = listScope.start();
    const sameList = state.list?.status === status;
    if (!sameList) {
      // Another status: nothing of the previous list stays under the new title while the new one loads.
      state.list = null;
      els.body.innerHTML = '';
      els.listMeta.textContent = '';
      els.heldHint.hidden = true;
      els.empty.hidden = true;
      els.tableBox.hidden = false;
    }
    els.listTitle.textContent = `${STATUS_EMOJI[status] || ''} ${statusLabel(status)}`.trim();
    els.listPanel.hidden = false;
    els.showMarkedBox.hidden = host.readOnly();
    els.callHint.hidden = host.readOnly();
    listLoader.start(sameList ? 'refresh' : 'first');
    try {
      const payload = await host.fetchJson('/dashboard/clients/list', { status, ...scope() }, {
        retry: retryList,
        signal: request.signal,
      });
      if (!request.isCurrent()) return;
      // A fresh answer already says who is hidden: nobody is kept in view, nothing is unfolded.
      forgetCalls();
      state.list = payload.data;
      drawRows();
      // What the page said about this list (a failed attempt, «the server is slow») is over; a message of the
      // counters stays.
      host.clearErrorOf(retryList);
    } catch (error) {
      if (host.isSupersededRequest(error) || !request.isCurrent()) return;
      host.showError(error.message, { retry: retryList });
    } finally {
      if (request.isCurrent()) {
        request.finish();
        listLoader.stop();
      }
    }
  }

  const isDrawn = (clientId) => els.body.querySelector(`tr[data-client-id="${clientId}"]`) !== null;
  // The pressed button went with its redrawn row, so the focus is nowhere; a reader who has moved on (to the search,
  // to another row) keeps it.
  const focusIsFree = () => !document.activeElement || document.activeElement === document.body;

  /**
   * One write of the call log for one person: `send()` answers with what their row now says (`data.call`).
   * A second write for the same person while one is on its way does nothing. The answer is about the person, not
   * about the list payload it was pressed in: if the list was read again meanwhile, it lands on their row there
   * (that read may be older than the mark); a person who is no longer on screen gets neither a row nor a message.
   */
  async function writeCall(clientId, send) {
    const session = state.busy;
    if (!rowOf(clientId) || session.has(clientId)) return;
    session.add(clientId);
    redrawPerson(clientId);
    const onScreen = () => (state.busy === session ? rowOf(clientId) : undefined);
    try {
      const payload = await send();
      const row = onScreen();
      if (!row) return;
      const wasHidden = row.call?.hidden ? 1 : 0;
      row.call = payload.data.call;
      state.list.hidden += (row.call?.hidden ? 1 : 0) - wasHidden;
      // Kept in view only where the reader sees them: a list read again that already hides them stays as it is.
      if (isDrawn(clientId)) state.kept.add(clientId);
      if (state.open?.clientId === clientId) state.open = null;
      // The message of this person's failed mark is over; the one about somebody else's stays.
      if (state.failedCall?.clientId === clientId) {
        host.clearErrorOf(retryCall);
        state.failedCall = null;
      }
    } catch (error) {
      if (host.isSupersededRequest(error) || !onScreen()) return;
      const stale = (error.status === 404 && STALE_LIST_DETAILS.includes(error.message))
        || (error.status === 403 && error.message === CANCEL_DENIED_DETAIL);
      if (stale) {
        // The page is behind the server (the client came or moved, the mark is gone or no longer one's own to
        // cancel): say so and show the list as it is now. Repeating the same press would only be refused again.
        host.showError(t(error.status === 404 ? 'clients.call.stale' : 'clients.call.cancelDenied'));
        void loadList();
        return;
      }
      state.failedCall = { clientId, send: () => writeCall(clientId, send) };
      host.showError(error.message, { retry: retryCall });
    } finally {
      session.delete(clientId);
      if (onScreen()) {
        redrawPerson(clientId, { focus: focusIsFree() });
        const shown = state.list.rows.filter(inList);
        drawMeta(shown, matchingRows(shown, state.query));
      }
    }
  }

  const markCall = (clientId, outcome, callbackDay) => writeCall(clientId, () => host.postJson(CALLS_PATH, {
    client_id: clientId,
    outcome,
    ...(callbackDay ? { callback_day: callbackDay } : {}),
  }));

  const cancelCall = (clientId) => {
    const markId = rowOf(clientId)?.call?.mark_id;
    return markId ? writeCall(clientId, () => host.deleteJson(`${CALLS_PATH}/${markId}`)) : null;
  };

  function load() {
    const retry = () => load();
    return runViewLoad({
      view: CLIENTS_VIEW,
      setLoading: (on) => host.setFilterLoading({ load: els.load }, on),
      fetch: ({ signal }) => host.fetchJson('/dashboard/clients/statuses', scope(), { retry, signal }),
      render: renderCounters,
      retry,
    }, host.viewLoadHost());
  }

  /** Branches that still belong to the network: a branch that left has no clients here. */
  function renderBranchOptions() {
    const selected = selectedValues(els.branch);
    const options = branchesForAssignment(host.branchOptions(), [], host.today());
    host.fillBranchSelect(els.branch, options);
    setSelectedValues(els.branch, keepListed(selected, options.map((branch) => branch.id)));
    branchDropdown?.refresh();
  }

  /** The page is being torn down (logout, session ended, another user): no name or phone stays in it. */
  function resetForSession() {
    closeList();
    // A mark of the session that is ending may still be on its way: its answer is not this page's any more.
    state.busy = new Set();
    state.holdout = null;
    state.switching = null;
    state.failedSwitch = null;
    host.clearErrorOf(retrySwitch);
    renderHoldout();
    els.statuses.innerHTML = '';
    els.rules.innerHTML = '';
    els.meta.textContent = '';
    els.callHint.textContent = '';
  }

  function onCallClick(event) {
    const button = event.target.closest('button');
    const clientId = Number(button?.closest('tr.client-call-row')?.dataset.clientId);
    if (!button || !clientId || button.disabled) return;
    if (button.hasAttribute('data-call-outcome')) {
      const outcome = button.getAttribute('data-call-outcome');
      // «Перезвонить» asks for the day first; the other outcomes are a mark at once.
      if (outcome === 'callback') setOpen({ clientId, mode: 'callback' });
      else void markCall(clientId, outcome);
    } else if (button.hasAttribute('data-call-cancel')) {
      void cancelCall(clientId);
    } else if (button.hasAttribute('data-call-open')) {
      setOpen({ clientId, mode: 'outcomes' });
    } else if (button.hasAttribute('data-call-close')) {
      // Back from the day to the outcomes it was picked among; back from the outcomes of a hidden person to their mark.
      setOpen(state.open?.mode === 'callback' && rowOf(clientId)?.call?.hidden ? { clientId, mode: 'outcomes' } : null);
    }
  }

  function onCallDay(event) {
    const form = event.target.closest('form[data-call-day]');
    if (!form) return;
    event.preventDefault();
    const clientId = Number(form.closest('tr.client-call-row')?.dataset.clientId);
    const input = form.querySelector('input[type="date"]');
    const { min, max } = state.list.callback_days;
    // ISO days compare as text. A day outside the range would only come back as the server's refusal.
    if (!(input.value >= min && input.value <= max)) {
      input.setAttribute('aria-invalid', 'true');
      input.focus();
      return;
    }
    state.open = { clientId, mode: 'callback', day: input.value };
    void markCall(clientId, 'callback', input.value);
  }

  function bind() {
    sort = mountSortHeaders(els.table, {
      storageKey: SORT_STORAGE_KEY,
      columns: SORT_COLUMNS,
      collator,
      tie: (row) => row.client_id,
      resettable: true,
      onChange: drawRows,
    });
    els.load.addEventListener('click', () => load());
    els.branch.addEventListener('change', () => load());
    els.statuses.addEventListener('click', (event) => {
      const button = event.target.closest('button[data-status]');
      if (!button) return;
      if (button.dataset.status === state.status) {
        closeList();
        return;
      }
      state.status = button.dataset.status;
      state.query = '';
      state.showMarked = false;
      els.search.value = '';
      els.showMarked.checked = false;
      paintPressed();
      void loadList();
    });
    els.search.addEventListener('input', () => {
      state.query = els.search.value;
      drawRows();
    });
    els.showMarked.addEventListener('change', () => {
      state.showMarked = els.showMarked.checked;
      drawRows();
    });
    els.holdoutSwitch.addEventListener('click', () => {
      if (!state.holdout) return;
      const enabled = !state.holdout.enabled;
      // Turning it off cannot be taken back: the people come back into the lists and may be called the same day.
      if (!enabled && !confirm(t('clients.holdout.disableConfirm'))) return;
      void switchHoldout(enabled);
    });
    els.body.addEventListener('click', onCallClick);
    els.body.addEventListener('submit', onCallDay);
  }

  return { load, bind, renderBranchOptions, resetForSession, abortRequests, branchSelect: els.branch };
}
