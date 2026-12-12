/**
 * The request lifecycle shared by the views that load one payload and draw it: Overview and Plan/fact.
 * No DOM and no imports: everything the page owns arrives through `host`, so the order below is testable in Node.
 *
 * @param {object} load
 * @param {string} load.view request-scope key (`overview`, `plan`)
 * @param {(on: boolean) => void} load.setLoading the filter's refresh button
 * @param {(request: object) => Promise<{data: *}>} load.fetch must pass `request.signal` to the transport
 * @param {(data: *) => void} load.render draws the payload; whatever else must precede the loader lifting goes here
 * @param {() => *} load.retry offered next to the error message
 * @param {object} host `beginViewRequest` (a latest-request handle: `signal`, `isCurrent`, `hasSuccessor`, `finish`),
 *   `clearError`, `loadSyncStatus`, `markViewLoaded`, `showError`, `isSupersededRequest`
 * @returns {Promise<boolean>} whether this call drew its payload
 */
export async function runViewLoad({ view, setLoading, fetch, render, retry }, host) {
  const request = host.beginViewRequest(view);
  host.clearError();
  setLoading(true);

  // Sync status is independent of the view payload, so it runs in parallel. It never rejects.
  const syncStatus = host.loadSyncStatus();
  try {
    const payload = await fetch(request);
    if (!request.isCurrent()) return false;
    render(payload.data);
    // The loader lifts here, before the wait: `finally` must not hold it for sync_status.
    host.markViewLoaded(view);
    host.clearError();
    await syncStatus;
    return true;
  } catch (error) {
    if (host.isSupersededRequest(error) || !request.isCurrent()) return false;
    host.showError(error.message, { retry });
    return false;
  } finally {
    // The newest request owns the button, however it ends: a cancelled one (tab switch, session end) has no successor
    // to enable it. A replaced request leaves it to the newer one, and only the current request stops the loader.
    if (!request.hasSuccessor()) setLoading(false);
    if (request.isCurrent()) request.finish();
  }
}
