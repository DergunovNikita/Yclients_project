import test from 'node:test';
import assert from 'node:assert/strict';

import { loginWithRetry } from '../src/auth.js';

function failure(status) {
  const error = new Error(`status ${status}`);
  error.status = status;
  return error;
}

// A fetcher that answers from a script, and records what it was asked.
function scripted(...answers) {
  const calls = [];
  const fetcher = async (path, options) => {
    calls.push({ path, options });
    const answer = answers[calls.length - 1];
    if (answer instanceof Error) throw answer;
    return answer;
  };
  return { fetcher, calls };
}

function pauses() {
  const waited = [];
  return { pause: async (ms) => { waited.push(ms); }, waited };
}

test('a good first answer is returned straight away, without a pause', async () => {
  const { fetcher, calls } = scripted({ user: 'u1' });
  const { pause, waited } = pauses();

  assert.deepEqual(await loginWithRetry('a@b.test', 'secret', { fetcher, pause }), { user: 'u1' });
  assert.equal(calls.length, 1);
  assert.deepEqual(waited, []);
});

test('the credentials go to /auth/login as a POST body', async () => {
  const { fetcher, calls } = scripted({ ok: true });
  await loginWithRetry('a@b.test', 'secret', { fetcher, pause: async () => {} });

  assert.equal(calls[0].path, '/auth/login');
  assert.equal(calls[0].options.method, 'POST');
  assert.deepEqual(JSON.parse(calls[0].options.body), { email: 'a@b.test', password: 'secret' });
});

test('a gateway error is retried once after a pause and the second answer wins', async () => {
  for (const status of [502, 503, 504]) {
    const { fetcher, calls } = scripted(failure(status), { user: 'u1' });
    const { pause, waited } = pauses();

    assert.deepEqual(await loginWithRetry('a@b.test', 'secret', { fetcher, pause }), { user: 'u1' });
    assert.equal(calls.length, 2, `${status}: two requests`);
    assert.equal(waited.length, 1, `${status}: one pause between them`);
  }
});

test('the pause happens between the two requests, not before the first or after the second', async () => {
  const order = [];
  const fetcher = async () => {
    order.push('request');
    if (order.length === 1) throw failure(503);
    return {};
  };
  await loginWithRetry('a@b.test', 'secret', { fetcher, pause: async () => { order.push('pause'); } });

  assert.deepEqual(order, ['request', 'pause', 'request']);
});

test('a wrong password or a rate limit is final: one request, no pause, the error is thrown as it is', async () => {
  for (const status of [400, 401, 403, 429, 500]) {
    const error = failure(status);
    const { fetcher, calls } = scripted(error, { user: 'never reached' });
    const { pause, waited } = pauses();

    await assert.rejects(loginWithRetry('a@b.test', 'secret', { fetcher, pause }), (thrown) => thrown === error);
    assert.equal(calls.length, 1, `${status}: not retried`);
    assert.deepEqual(waited, [], `${status}: no pause`);
  }
});

test('an error without a status (the network is down) is not retried either', async () => {
  const error = new Error('Failed to fetch');
  const { fetcher, calls } = scripted(error, { user: 'never reached' });

  await assert.rejects(loginWithRetry('a@b.test', 'secret', { fetcher, pause: async () => {} }), (thrown) => thrown === error);
  assert.equal(calls.length, 1);
});

test('two gateway errors in a row stop at two requests and throw the last one', async () => {
  const first = failure(502);
  const second = failure(504);
  const { fetcher, calls } = scripted(first, second, { user: 'never reached' });
  const { pause, waited } = pauses();

  await assert.rejects(loginWithRetry('a@b.test', 'secret', { fetcher, pause }), (thrown) => thrown === second);
  assert.equal(calls.length, 2);
  assert.equal(waited.length, 1, 'no pause after the last attempt');
});

test('a gateway error followed by a final refusal throws the refusal', async () => {
  const refusal = failure(401);
  const { fetcher, calls } = scripted(failure(503), refusal);

  await assert.rejects(loginWithRetry('a@b.test', 'secret', { fetcher, pause: async () => {} }), (thrown) => thrown === refusal);
  assert.equal(calls.length, 2);
});
