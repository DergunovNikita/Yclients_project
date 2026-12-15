import test from 'node:test';
import assert from 'node:assert/strict';

import {
  createLatestRequestScope,
  createTimedAbortContext,
  responseError,
  scopeParams,
  staffRefreshAllowsDataLoad,
} from '../src/dashboardRequestState.js';

test('HTTP errors keep the server message, code and retry metadata', () => {
  const error = responseError(
    { status: 503 },
    { detail: { code: 'report_calculation_failed', message: 'Retry the calculation', retryable: true } },
    'fallback',
  );
  assert.equal(error.message, 'Retry the calculation');
  assert.equal(error.code, 'report_calculation_failed');
  assert.equal(error.retryable, true);
});

test('a bare routing 404/405 phrase falls back to the localized message, a real one is kept', () => {
  for (const [status, detail] of [[404, 'Not found'], [404, 'Not Found'], [405, 'Method not allowed']]) {
    assert.equal(responseError({ status }, { error: detail, detail }, 'fallback').message, 'fallback');
  }
  assert.equal(responseError({ status: 404 }, { detail: 'Report not found' }, 'fallback').message, 'Report not found');
  assert.equal(responseError({ status: 400 }, { detail: 'Not found' }, 'fallback').message, 'Not found');
});

test('a newer filter request aborts and invalidates the stale request', () => {
  const scope = createLatestRequestScope();
  const first = scope.start();
  const second = scope.start();

  assert.equal(first.signal.aborted, true);
  assert.equal(first.isCurrent(), false);
  assert.equal(second.signal.aborted, false);
  assert.equal(second.isCurrent(), true);

  scope.abort();
  assert.equal(second.signal.aborted, true);
  assert.equal(second.isCurrent(), false);
});

test('only a request that a newer one followed has a successor, whatever became of the newer one', () => {
  const scope = createLatestRequestScope();
  const first = scope.start();
  assert.equal(first.hasSuccessor(), false);

  scope.abort();
  assert.equal(first.hasSuccessor(), false, 'aborted with nothing after it: no one else will end its work');

  const second = scope.start();
  assert.equal(first.hasSuccessor(), true);
  assert.equal(second.hasSuccessor(), false);

  second.finish();
  scope.abort();
  assert.equal(first.hasSuccessor(), true, 'the newer request ending does not give its place back');
  assert.equal(second.hasSuccessor(), false);
});

test('branch data loads after staff success or failure, but not after stale refreshes', () => {
  assert.equal(staffRefreshAllowsDataLoad('ready', '1', '1'), true);
  assert.equal(staffRefreshAllowsDataLoad('failed', '1', 1), true);
  assert.equal(staffRefreshAllowsDataLoad('superseded', '1', '1'), false);
  assert.equal(staffRefreshAllowsDataLoad('ready', '1', '2'), false);
  assert.equal(staffRefreshAllowsDataLoad('ready', '1', '1', false), false);
});

test('slow warning keeps retry action and timeout aborts the request', () => {
  const timers = new Map();
  let nextTimer = 0;
  const retry = () => 'retry';
  let slowEvent = null;
  const context = createTimedAbortContext(null, {
    slowState: true,
    onSlow: (event) => { slowEvent = event; },
    retry,
    slowMs: 12000,
    timeoutMs: 60000,
    timeoutError: () => new Error('timeout'),
    supersededError: () => Object.assign(new Error('superseded'), { apiStatus: 'superseded' }),
    setTimer: (callback, delay) => {
      const id = ++nextTimer;
      timers.set(id, { callback, delay });
      return id;
    },
    clearTimer: (id) => timers.delete(id),
  });

  [...timers.values()].find((timer) => timer.delay === 12000).callback();
  assert.equal(slowEvent.state, 'slow');
  assert.equal(slowEvent.retry, retry);
  [...timers.values()].find((timer) => timer.delay === 60000).callback();
  assert.equal(context.signal.aborted, true);
  assert.equal(context.abortError().message, 'timeout');
  context.cleanup();
  assert.equal(timers.size, 0);
});

test('the Overview and plan/fact ask for the chosen branches, people and levels', () => {
  const option = (value, selected) => ({ value, selected, dataset: {} });
  const select = (...entries) => ({ options: entries.map(([value, selected]) => option(value, selected)) });
  const filter = {
    branch: select(['1', true], ['2', false], ['3', true]),
    staff: select(['10', false]),
    level: select(['7,12', true], ['3', true]),
  };
  assert.deepEqual(scopeParams(filter), { company_ids: '1,3', staff_ids: '', staff_position_ids: '3,7,12' });
  // People win over levels, as on the server.
  filter.staff = select(['10', true], ['11', true]);
  assert.deepEqual(scopeParams(filter), { company_ids: '1,3', staff_ids: '10,11', staff_position_ids: '' });
  // Nothing chosen asks for everything, and a single select (an editor's) reads the same way.
  assert.deepEqual(
    scopeParams({ branch: select(['', true], ['5', false]), staff: select(['', true]), level: select(['', true]) }),
    { company_ids: '', staff_ids: '', staff_position_ids: '' },
  );
});
