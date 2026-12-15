import assert from 'node:assert/strict';
import test from 'node:test';

import { createLatestRequestScope } from '../src/dashboardRequestState.js';
import { stopLoaderWithRequest } from '../src/loader.js';
import { runViewLoad } from '../src/viewLoad.js';

const SUPERSEDED = Object.assign(new Error('aborted'), { apiStatus: 'superseded' });

function deferred() {
  const gate = {};
  gate.promise = new Promise((resolve, reject) => {
    gate.resolve = resolve;
    gate.reject = reject;
  });
  return gate;
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

// The page's side: one request scope per view whose requests stop the loader exactly as main.js's beginViewRequest
// does (the real scope and the real stopLoaderWithRequest), and a log of everything the load touches.
function createPage({ syncStatus = () => Promise.resolve() } = {}) {
  const log = [];
  const scopes = new Map();
  const count = (entry) => log.filter((line) => line === entry).length;
  const host = {
    beginViewRequest(view) {
      if (!scopes.has(view)) scopes.set(view, createLatestRequestScope());
      log.push(`begin:${view}`);
      return stopLoaderWithRequest(scopes.get(view).start(), () => log.push('loader:stop'));
    },
    clearError: () => log.push('clearError'),
    loadSyncStatus: () => {
      log.push('loadSyncStatus');
      return syncStatus();
    },
    markViewLoaded: (view) => log.push(`markViewLoaded:${view}`),
    showError: (message, options) => log.push({ error: message, retry: options.retry }),
    // Mirrors `isSupersededRequest` in dashboardApi.js (kept out of the import: that module pulls in auth.js).
    isSupersededRequest: (error) => error?.apiStatus === 'superseded',
  };

  // One load of the page: `answers` hands out the transport reply of each call, `renders` is what got drawn.
  function loader(answers) {
    const requests = [];
    const load = () => {
      const answer = answers.shift();
      return runViewLoad({
        view: 'plan',
        setLoading: (on) => log.push(`loading:${on}`),
        fetch: (request) => {
          requests.push(request);
          log.push('fetch');
          return answer.promise;
        },
        render: (data) => log.push(`render:${data}`),
        retry: () => load(),
      }, host);
    };
    return { load, requests };
  }

  // What `setActiveView` and the end of a session do to a view's request: cancel it, with nothing started in its place.
  const abort = (view) => scopes.get(view).abort();

  return { log, host, count, loader, abort };
}

test('the loader lifts at the render point, before the load waits for the sync status', async () => {
  // A render drawn but the indicator held until sync_status answers would look like a hang on a slow status call.
  const sync = deferred();
  const page = createPage({ syncStatus: () => sync.promise });
  const reply = deferred();
  const { load } = page.loader([reply]);

  let finished = false;
  const run = load().then((result) => {
    finished = true;
    return result;
  });
  await flush();
  assert.ok(page.log.includes('loading:true') && page.log.includes('clearError'), 'the load announces itself');
  assert.ok(page.log.indexOf('loadSyncStatus') < page.log.indexOf('fetch'),
    'the status call is already running while the payload is awaited');

  reply.resolve({ data: 'payload' });
  await flush();
  const drawn = page.log.indexOf('render:payload');
  assert.ok(drawn !== -1 && page.log.indexOf('markViewLoaded:plan') > drawn,
    'drawn, then the indicator lifted, all while sync_status is still pending');
  assert.equal(finished, false);

  sync.resolve();
  assert.equal(await run, true);
  assert.equal(page.count('loading:false'), 1);
  assert.equal(page.count('loader:stop'), 1);
});

test('a response that arrives after a newer load started is not drawn and touches nothing', async () => {
  // Drawn over the newer load, it would show stale numbers under the new filters, or lift the new loader early.
  const page = createPage();
  const first = deferred();
  const second = deferred();
  const { load, requests } = page.loader([first, second]);

  const stale = load();
  const fresh = load();
  assert.equal(requests[0].signal.aborted, true, 'the transport got the signal that cancels the superseded request');
  first.resolve({ data: 'stale' });
  assert.equal(await stale, false);

  assert.equal(page.log.some((line) => String(line).startsWith('render')), false);
  assert.equal(page.count('markViewLoaded:plan'), 0);
  assert.equal(page.count('loading:false'), 0, 'the refresh button stays busy for the newer load');
  assert.equal(page.count('loader:stop'), 0, 'the newer load keeps its loader');

  second.resolve({ data: 'fresh' });
  assert.equal(await fresh, true);
  assert.ok(page.log.includes('render:fresh'));
  assert.equal(page.count('loading:false'), 1);
  assert.equal(page.count('loader:stop'), 1);
});

test('the error of a request that is no longer current is not shown', async () => {
  // An aborted request fails with an ordinary-looking error as often as with the marked one; a banner for it would
  // sit over data the newer request is about to draw.
  const page = createPage();
  const first = deferred();
  const second = deferred();
  const { load } = page.loader([first, second]);

  const stale = load();
  const fresh = load();
  first.reject(new Error('Network down'));
  assert.equal(await stale, false);
  assert.equal(page.log.some((line) => typeof line === 'object'), false);
  assert.equal(page.count('loading:false'), 0);
  assert.equal(page.count('loader:stop'), 0);

  second.resolve({ data: 'fresh' });
  await fresh;
});

test('a superseded error is silent, and a current request still releases its button and loader', async () => {
  const page = createPage();
  const first = deferred();
  const second = deferred();
  const { load } = page.loader([first, second]);

  // Not current: a late "superseded" rejection leaves the newer load's button and loader alone.
  const stale = load();
  const fresh = load();
  first.reject(SUPERSEDED);
  assert.equal(await stale, false);
  assert.equal(page.log.some((line) => typeof line === 'object'), false);
  assert.equal(page.count('loading:false'), 0);
  assert.equal(page.count('loader:stop'), 0);
  second.resolve({ data: 'fresh' });
  await fresh;

  // Current: no banner, but the load is over, so the button comes back and the loader stops.
  const single = createPage();
  const alone = deferred();
  const lone = single.loader([alone]).load();
  alone.reject(SUPERSEDED);
  assert.equal(await lone, false);
  assert.equal(single.log.some((line) => typeof line === 'object'), false);
  assert.equal(single.count('loading:false'), 1);
  assert.equal(single.count('loader:stop'), 1);
});

test('the error of the current request is shown once with a retry that loads again', async () => {
  const page = createPage();
  const failed = deferred();
  const retried = deferred();
  const { load } = page.loader([failed, retried]);

  const run = load();
  failed.reject(new Error('Server error'));
  assert.equal(await run, false);

  const shown = page.log.filter((line) => typeof line === 'object');
  assert.equal(shown.length, 1);
  assert.equal(shown[0].error, 'Server error');
  assert.equal(page.count('markViewLoaded:plan'), 0, 'nothing was drawn, so the view still counts as unloaded');
  assert.equal(page.count('loading:false'), 1);
  assert.equal(page.count('loader:stop'), 1, 'the failure ends the loader through the request');

  const again = shown[0].retry();
  retried.resolve({ data: 'recovered' });
  assert.equal(await again, true);
  assert.ok(page.log.includes('render:recovered'));
  assert.equal(page.count('fetch'), 2);
});

test('a request replaced while the load waits for the sync status leaves the newer load running', async () => {
  // The payload is drawn by then, so the load reports success, but ending it must not switch the newer load off.
  const sync = deferred();
  const page = createPage({ syncStatus: () => sync.promise });
  const first = deferred();
  const second = deferred();
  const { load } = page.loader([first, second]);

  const older = load();
  first.resolve({ data: 'older' });
  await flush();
  assert.ok(page.log.includes('render:older'));

  const newer = load();
  sync.resolve();
  assert.equal(await older, true);
  assert.equal(page.count('loading:false'), 0);
  assert.equal(page.count('loader:stop'), 0);

  second.resolve({ data: 'newer' });
  assert.equal(await newer, true);
  assert.equal(page.count('loading:false'), 1);
  assert.equal(page.count('loader:stop'), 1);
});

test('a load cancelled by a tab switch gives the refresh button back; the tab switch stops the loader itself', async () => {
  // Nothing replaces the request, so no newer load will ever enable the button it disabled.
  const page = createPage();
  const reply = deferred();
  const { load, requests } = page.loader([reply]);

  const run = load();
  page.abort('plan');
  assert.equal(requests[0].signal.aborted, true);
  reply.reject(SUPERSEDED);
  assert.equal(await run, false);

  assert.equal(page.log.some((line) => typeof line === 'object'), false, 'a cancelled load is not an error');
  assert.equal(page.count('loading:false'), 1);
  assert.equal(page.count('loader:stop'), 0, 'the loader of a cancelled request is stopped by whoever cancelled it');
});

test('a load cancelled after it drew, while it waits for the sync status, still gives the button back', async () => {
  // The loader is already lifted, but the button is held until the load ends; the cancelled request is not current.
  const sync = deferred();
  const page = createPage({ syncStatus: () => sync.promise });
  const reply = deferred();
  const { load } = page.loader([reply]);

  const run = load();
  reply.resolve({ data: 'payload' });
  await flush();
  assert.ok(page.log.includes('render:payload'));
  assert.equal(page.count('loading:false'), 0);

  page.abort('plan');
  sync.resolve();
  assert.equal(await run, true);
  assert.equal(page.count('loading:false'), 1);
});

test('a cancelled load that ends after the view loaded again leaves the button to the newer load', async () => {
  const sync = deferred();
  const page = createPage({ syncStatus: () => sync.promise });
  const first = deferred();
  const second = deferred();
  const { load } = page.loader([first, second]);

  const cancelled = load();
  first.resolve({ data: 'older' });
  await flush();
  page.abort('plan');
  const returned = load();
  sync.resolve();
  assert.equal(await cancelled, true);
  assert.equal(page.count('loading:false'), 0, 'the newer load is still running');

  second.resolve({ data: 'newer' });
  assert.equal(await returned, true);
  assert.equal(page.count('loading:false'), 1);
  assert.equal(page.count('loader:stop'), 1);
});

test('a render that throws is reported like a failed request and still ends the load', async () => {
  // Left outside the try, a draw error would leave the button disabled and the indicator running for good.
  const page = createPage();
  const run = runViewLoad({
    view: 'plan',
    setLoading: (on) => page.log.push(`loading:${on}`),
    fetch: () => Promise.resolve({ data: {} }),
    render: () => {
      throw new Error('cannot draw');
    },
    retry: () => {},
  }, page.host);

  assert.equal(await run, false);
  assert.equal(page.log.filter((line) => typeof line === 'object')[0].error, 'cannot draw');
  assert.equal(page.count('markViewLoaded:plan'), 0);
  assert.equal(page.count('loading:false'), 1);
  assert.equal(page.count('loader:stop'), 1);
});
