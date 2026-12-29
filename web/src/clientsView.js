// The «Клиенты» view: how many people of the network hold each status today, and the list behind a status.
// The counters are numbers only. The list carries names and phones: it is fetched on a click by a route that records
// who opened it, and it has neither a snapshot nor an export — it is for calling people, not for passing around.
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

function listRowHtml(row) {
  return `<tr>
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

/**
 * @param {object} deps
 * @param {HTMLElement} deps.root the view's `<section>`
 * @param {object} deps.host `fetchJson`, `fillBranchSelect`, `setFilterLoading`, `showError`,
 *   `clearErrorOf(retry)` (clears the page message only when it offers that retry), `isSupersededRequest`,
 *   getters `viewLoadHost()`, `branchOptions()` and `today()` (the branch day, `YYYY-MM-DD`)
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
  const state = { status: null, list: null, query: '' };

  const scope = () => ({ company_ids: idListParam(selectedValues(els.branch)) });
  // One function for the life of the view: the page's message is known to be the list's by the retry it offers.
  const retryList = () => loadList();

  function paintPressed() {
    els.statuses.querySelectorAll('button[data-status]').forEach((button) => {
      button.setAttribute('aria-pressed', String(button.dataset.status === state.status));
    });
  }

  function renderRules(rules) {
    const numbers = ruleNumbers(rules);
    const item = (termHtml, code) => `<dt>${termHtml}</dt><dd>${escapeHtml(t(`clients.rule.${code}`, numbers))}</dd>`;
    els.rules.innerHTML = [
      ...Object.keys(STATUS_EMOJI).map((code) => item(
        `<span aria-hidden="true">${STATUS_EMOJI[code]}</span> ${escapeHtml(statusLabel(code))}`,
        code,
      )),
      ...RULE_TERMS.map((code) => item(escapeHtml(t(`clients.ruleTerm.${code}`)), code)),
    ].join('');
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
    // The branches may have changed under an open list: it follows the counters.
    if (state.status) void loadList();
  }

  function drawRows() {
    // Still loading or failed: there is nothing to filter, and «nobody holds this status» would be untrue.
    if (!state.list) return;
    const { rows } = state.list;
    const matched = matchingRows(rows, state.query);
    els.body.innerHTML = sort.apply(matched).map(listRowHtml).join('');
    els.tableBox.hidden = matched.length === 0;
    els.empty.hidden = matched.length > 0;
    // A search reads only the rows the server sent: over a cut list it must not speak for the whole status.
    const cut = state.list.total > rows.length;
    const counts = { shown: formatNumber(rows.length), total: formatNumber(state.list.total) };
    const noMatches = cut ? t('clients.listCutNoMatches', counts) : t('reports.searchNoMatches');
    els.empty.textContent = rows.length ? noMatches : t('clients.listEmpty');
    if (searchText(state.query)) {
      els.listMeta.textContent = cut
        ? t('clients.listCutSearch', { ...counts, found: formatNumber(matched.length) })
        : t('reports.rowsCountFiltered', { shown: matched.length, total: rows.length });
    } else if (cut) {
      els.listMeta.textContent = t('clients.listCut', counts);
    } else {
      els.listMeta.textContent = t('clients.listCount', { count: formatNumber(rows.length) });
    }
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
    state.status = null;
    state.list = null;
    state.query = '';
    els.search.value = '';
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
      els.empty.hidden = true;
      els.tableBox.hidden = false;
    }
    els.listTitle.textContent = `${STATUS_EMOJI[status] || ''} ${statusLabel(status)}`.trim();
    els.listPanel.hidden = false;
    listLoader.start(sameList ? 'refresh' : 'first');
    try {
      const payload = await host.fetchJson('/dashboard/clients/list', { status, ...scope() }, {
        retry: retryList,
        signal: request.signal,
      });
      if (!request.isCurrent()) return;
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
    els.statuses.innerHTML = '';
    els.rules.innerHTML = '';
    els.meta.textContent = '';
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
      els.search.value = '';
      paintPressed();
      void loadList();
    });
    els.search.addEventListener('input', () => {
      state.query = els.search.value;
      drawRows();
    });
  }

  return { load, bind, renderBranchOptions, resetForSession, abortRequests, branchSelect: els.branch };
}
