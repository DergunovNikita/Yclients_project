// A browser's session history for a happy-dom page, because happy-dom's own is not one: its `pushState` fires
// `hashchange`, its `go()` leaves `history.state` on the wrong entry and a traversal does not move `location`.
// What is modelled: one list of entries `{ state, url }` and a current index; `pushState` / `replaceState` / `go` as
// the page calls them (bare `history`, so the model replaces the global); `go()` is asynchronous and moves the URL,
// then fires `popstate` with that entry's state, then `hashchange` when only the fragment changed; `navigateHash()` is
// the user editing the fragment (a new entry with no state, then `hashchange`; `popstate` before it only when asked).
// happy-dom queues a `hashchange` of its own, on a timer and with the URL it had then, whenever the URL changes (`setURL`);
// a browser fires exactly one, in order, so those are swallowed and only the model's own reach the page.
// What is NOT modelled: cross-document navigation, `beforeunload`, scroll restoration, the 50-entry cap.
// Install it right after `createPage()` and before the page script is imported; `page.close()` restores the global.
export function installHistoryModel(page, { state = null } = {}) {
  const { window } = page;
  const entries = [{ state, url: window.location.href }];
  let index = 0;
  let inFlight = 0;

  const absolute = (url) => new URL(url, window.location.href).href;
  const showUrl = (url) => window.happyDOM.setURL(url);
  const sameDocumentExceptHash = (a, b) => {
    const left = new URL(a);
    const right = new URL(b);
    return left.hash !== right.hash && left.pathname === right.pathname && left.search === right.search;
  };

  let delivering = false;
  const deliverHashChange = (event) => {
    delivering = true;
    try {
      window.dispatchEvent(event);
    } finally {
      delivering = false;
    }
  };
  window.addEventListener('hashchange', (event) => {
    if (!delivering) event.stopImmediatePropagation();
  });

  const traverse = (delta) => {
    const target = index + delta;
    if (target < 0 || target >= entries.length) return;
    const oldUrl = entries[index].url;
    index = target;
    showUrl(entries[index].url);
    window.dispatchEvent(new window.PopStateEvent('popstate', { state: structuredClone(entries[index].state) }));
    if (sameDocumentExceptHash(oldUrl, entries[index].url)) {
      deliverHashChange(new window.HashChangeEvent('hashchange', { oldURL: oldUrl, newURL: entries[index].url }));
    }
  };

  const later = (action) => {
    inFlight += 1;
    setImmediate(() => {
      inFlight -= 1;
      action();
    });
  };

  const model = {
    entries,
    get index() { return index; },
    get current() { return entries[index]; },
    /** True when no traversal or fragment edit is waiting to be delivered to the page. */
    get idle() { return inFlight === 0; },
    /**
     * The user editing the address bar to another fragment of the same page; `popstate` also fires first (with no
     * state), as it does when the fragment comes from a plain `<a href="#...">` link.
     */
    navigateHash(hash, { popstate = false } = {}) {
      const oldUrl = entries[index].url;
      const newUrl = absolute(hash);
      entries.splice(index + 1);
      entries.push({ state: null, url: newUrl });
      index += 1;
      showUrl(newUrl);
      later(() => {
        if (popstate) window.dispatchEvent(new window.PopStateEvent('popstate', { state: null }));
        deliverHashChange(new window.HashChangeEvent('hashchange', { oldURL: oldUrl, newURL: newUrl }));
      });
    },
    history: {
      get state() { return structuredClone(entries[index].state); },
      get length() { return entries.length; },
      pushState(newState, _title, url) {
        const newUrl = url === undefined ? entries[index].url : absolute(url);
        entries.splice(index + 1);
        entries.push({ state: structuredClone(newState), url: newUrl });
        index += 1;
        showUrl(newUrl);
      },
      replaceState(newState, _title, url) {
        if (url !== undefined) entries[index].url = absolute(url);
        entries[index].state = structuredClone(newState);
        showUrl(entries[index].url);
      },
      go(delta = 0) {
        if (delta) later(() => traverse(delta));
      },
      back() { this.go(-1); },
      forward() { this.go(1); },
    },
  };

  // `page.close()` puts back what `createPage()` captured for `history`, so this needs no cleanup of its own.
  Object.defineProperty(globalThis, 'history', { value: model.history, configurable: true, writable: true });
  return model;
}
