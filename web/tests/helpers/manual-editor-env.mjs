// Fake page the three manual-entry editors run against, plus the scripted conversation both the original
// main.js code and the extracted module were driven through (the trace of that conversation is the golden file).
import { FakeEditorContainer, FakeElement } from './fake-dom.mjs';

export function makeEnv() {
  const log = [];
  const picker = (id, value = '') => new FakeElement({ id, value });
  const button = (text = '') => new FakeElement({ textContent: text });
  // A multiple select: nothing chosen is «all». `choose` is what the user does; the editors read it through multiSelect.js.
  const multi = (id, ids) => {
    const select = new FakeElement({ id, multiple: true, options: ids.map((value) => ({ value, selected: false })) });
    select.choose = (values) => select.options.forEach((option) => { option.selected = values.includes(option.value); });
    return select;
  };
  const branchSelect = (id) => multi(id, ['1', '2', '3']);
  const staffSelect = (id) => multi(id, ['10', '11', '12']);

  const els = {
    reviewFactEditor: new FakeEditorContainer(),
    reviewFactMeta: new FakeElement(),
    reviewFactSave: button('Save'),
    opzFactEditor: new FakeEditorContainer(),
    opzFactMeta: new FakeElement(),
    opzFactSave: button('Save'),
    yandexPayEditor: new FakeEditorContainer(),
    yandexPayMeta: new FakeElement(),
    yandexPayFromHint: new FakeElement({ hidden: true }),
    yandexPaySave: button('Save'),
    yandexPayMonthlyEditor: new FakeEditorContainer(),
    yandexPayMonthlyMeta: new FakeElement(),
    yandexPayMonthlyFutureHint: new FakeElement({ hidden: true }),
    yandexPayMonthlyDailyHint: new FakeElement({ hidden: true }),
    yandexPayMonthlySave: button('Save'),
  };
  const filterEls = {
    reviewFacts: {
      day: picker('review-day', '2026-09-15'),
      branch: branchSelect('review-branch'),
      staff: staffSelect('review-staff'),
      load: button('Refresh'),
    },
    opzFacts: {
      day: picker('opz-day', '2026-09-15'),
      branch: branchSelect('opz-branch'),
      staff: staffSelect('opz-staff'),
      load: button('Refresh'),
    },
    yandexPay: {
      day: picker('yandex-day', '2026-12-02'),
      branch: branchSelect('yandex-branch'),
      staff: staffSelect('yandex-staff'),
      load: button('Refresh'),
    },
    yandexPayMonthly: {
      month: picker('yandex-monthly-month', '2026-09'),
      branch: branchSelect('yandex-monthly-branch'),
      load: button('Refresh'),
    },
  };
  const customFilterDropdowns = Object.fromEntries(
    Object.values(filterEls).flatMap((filter) => [filter.branch, filter.staff])
      .filter(Boolean)
      .map((select) => [select.id, { refresh: () => log.push(['dropdownRefresh', select.id]) }]),
  );

  const scripts = new Map();
  const deferred = new Map();
  const env = {
    log,
    els,
    filterEls,
    customFilterDropdowns,
    probe: () => ({}),
    lastRetry: null,
    requestCount: 0,
    stale: new Set(),
    confirmAnswer: true,
    confirmCalls: 0,
  };

  function respond(key) {
    const queue = scripts.get(key);
    if (!queue?.length) throw new Error(`no scripted response for ${key}`);
    const next = queue.shift();
    if (next.hold) {
      return new Promise((resolve, reject) => {
        deferred.set(key, { resolve: (value) => resolve(value), reject });
      });
    }
    if (next.error) {
      throw Object.assign(new Error(next.error.message), { status: next.error.status, apiStatus: next.error.apiStatus });
    }
    return Promise.resolve(next.ok);
  }

  env.script = (key, ...responses) => {
    scripts.set(key, [...(scripts.get(key) || []), ...responses]);
  };
  env.release = (key, response) => {
    const pending = deferred.get(key);
    deferred.delete(key);
    if (response.error) {
      pending.reject(Object.assign(new Error(response.error.message), {
        status: response.error.status,
        apiStatus: response.error.apiStatus,
      }));
    } else {
      pending.resolve(response.ok);
    }
  };

  const plain = (value) => JSON.parse(JSON.stringify(value ?? null));

  env.host = {
    fetchJson: async (path, params, options = {}) => {
      log.push(['fetchJson', path, plain(params), { signal: options.signal ?? null, retry: Boolean(options.retry) }]);
      return respond(`GET ${path}`);
    },
    postJson: async (path, body) => {
      log.push(['postJson', path, plain(body)]);
      return respond(`POST ${path}`);
    },
    setApiState: (text, kind) => log.push(['setApiState', text, kind]),
    showError: (message, options = {}) => {
      env.lastRetry = options.retry || null;
      log.push(['showError', message, { apiStatus: options.apiStatus ?? null, retry: Boolean(options.retry) }]);
    },
    clearError: () => log.push(['clearError']),
    updateFloatingEditorSave: () => log.push(['floating', plain(env.probe())]),
    beginViewRequest: (view) => {
      const id = ++env.requestCount;
      log.push(['beginViewRequest', view, id]);
      return {
        signal: `signal-${id}`,
        isCurrent: () => !env.stale.has(id),
        finish: () => log.push(['requestFinish', id]),
      };
    },
    setFilterLoading: (filter, isLoading) => log.push(['setFilterLoading', filter.load === undefined ? '?' : (filter.day || filter.month).id, isLoading]),
    loadSyncStatus: async () => {
      log.push(['loadSyncStatus']);
    },
    viewsWithData: {
      add: (view) => log.push(['viewsWithData', view]),
    },
    setLoadedApiState: (data, options) => log.push(['setLoadedApiState', data, options]),
    // The real one reloads the list (people absent from it drop out of the pick), then runs the view's own load.
    refreshStaffForBranch: async (filter, loadView) => {
      log.push(['refreshStaffForBranch', (filter.day || filter.month).id]);
      await loadView();
    },
    // The period refilter (branch and worker lists) is not part of what the editors do themselves.
    refilterForPeriod: async () => {},
    isSupersededRequest: (error) => error?.apiStatus === 'superseded',
    confirmLeave: async () => {
      env.confirmCalls += 1;
      log.push(['confirmLeave']);
      return env.confirmAnswer;
    },
  };

  return env;
}

export const REVIEW_ROWS = {
  data: {
    total_value: 12,
    rows: [
      {
        company_id: 1, company_title: 'Alpha', staff_id: 10, staff_name: 'Ann', value: 5, is_active: true,
        updated_by_name: 'Bob <b>', updated_at: '2026-09-01T10:00:00',
      },
      {
        company_id: 1, company_title: null, staff_id: 11, staff_name: 'Cy', value: null, is_active: false,
        updated_by_name: null, updated_at: null,
      },
      { company_id: 2, company_title: 'Beta & Co', staff_id: 12, staff_name: 'Di', value: 7, updated_by_name: 'Eve', updated_at: '2026-09-02T23:30:00' },
    ],
  },
};

export const OPZ_ROWS = {
  data: {
    current_total: 40,
    manual_total: 6,
    combined_total: 46,
    rows: [
      {
        company_id: 1, company_title: 'Alpha', staff_id: 10, staff_name: 'Ann', current_value: 25, value: 4, total_value: 29,
        counted: true, is_active: true, updated_by_name: 'Bob', updated_at: '2026-09-01T10:00:00',
      },
      {
        company_id: 1, company_title: 'Alpha', staff_id: 11, staff_name: 'Cy', current_value: 15, value: null, total_value: 15,
        counted: false, is_active: false, updated_by_name: null, updated_at: null,
      },
      { company_id: 2, company_title: null, staff_id: 12, staff_name: 'Di', current_value: 0, value: 2, counted: true },
    ],
  },
};

export const DAILY_ROWS = {
  data: {
    day: '2026-12-02',
    month: '2026-12',
    daily_from: '2026-12-01',
    editable: true,
    money_visible: true,
    total_value: 2000.25,
    month_total_value: 5000.25,
    rows: [
      {
        company_id: 1, company_title: 'Alpha', staff_id: 10, staff_name: 'Ann', is_active: true, counted: true,
        on_shift: true, value: 2000.25, month_value: 5000.25, cashless_shift: 8000, share_pct: 25,
        updated_by_name: 'Bob', updated_at: '2026-12-02T10:00:00',
      },
      {
        company_id: 1, company_title: 'Alpha', staff_id: 11, staff_name: 'Cy', is_active: false, counted: true,
        on_shift: false, value: null, month_value: 0, cashless_shift: 0, share_pct: null,
      },
      {
        company_id: 2, company_title: 'Beta', staff_id: 12, staff_name: 'Di', is_active: true, counted: true,
        on_shift: true, value: 0, month_value: 0, cashless_shift: 1200, share_pct: 0,
      },
    ],
  },
};

// The same day for a role that may not see the money: the server leaves the money keys out.
export const DAILY_ROWS_NO_MONEY = {
  data: {
    ...DAILY_ROWS.data,
    money_visible: false,
    rows: DAILY_ROWS.data.rows.map(({ cashless_shift: _c, share_pct: _s, ...row }) => row),
  },
};

export const DAILY_BEFORE_START = {
  data: { day: '2026-11-20', month: '2026-11', daily_from: '2026-12-01', editable: false, money_visible: true, rows: [] },
};

export const MONTHLY_ROWS = {
  data: {
    editable: true,
    daily_from: '2026-12-01',
    rows: [
      {
        company_id: 1, company_title: 'Alpha', cashless_yclients: 120000.5, value: 2000.25, data_through: '2026-09-10',
        default_data_through: '2026-09-29', max_data_through: '2026-09-29', counted: true, updated_by_name: 'Bob',
        updated_at: '2026-09-10T10:00:00',
      },
      {
        company_id: 2, company_title: 'Beta', cashless_yclients: 5000, value: null, data_through: null,
        default_data_through: '2026-09-29', max_data_through: '2026-09-29', counted: false,
      },
    ],
  },
};

export const MONTHLY_FUTURE = { data: { editable: false, daily_from: '2026-12-01', rows: MONTHLY_ROWS.data.rows } };
