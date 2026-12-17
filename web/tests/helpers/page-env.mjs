// The dashboard page as a browser would hold it: happy-dom over the real index.html, the globals main.js reads at import
// and during init, and a `fetch` that is a router the test scripts. Nothing here knows what main.js does; it only
// answers its requests and records the ones nobody scripted.
import { readFileSync } from 'node:fs';
import { Window } from 'happy-dom';

const htmlOf = (file) => readFileSync(new URL(`../../${file}`, import.meta.url), 'utf8');

// Window members the page reads as bare globals (`history.replaceState`, `new ResizeObserver`, `HTMLElement`, ...).
// Node answers some of them itself (Event, CustomEvent, navigator, fetch): those must be the window's, or
// `window.dispatchEvent` would receive a foreign object. `fetch` is set apart, to the router.
const WINDOW_GLOBALS = [
  'window', 'document', 'history', 'location', 'navigator', 'localStorage', 'sessionStorage',
  'Event', 'CustomEvent', 'KeyboardEvent', 'MouseEvent', 'PointerEvent', 'FocusEvent', 'InputEvent',
  'Node', 'Element', 'HTMLElement', 'HTMLInputElement', 'HTMLSelectElement', 'HTMLCanvasElement',
  'HTMLDialogElement', 'FormData', 'DOMParser', 'MutationObserver', 'ResizeObserver', 'IntersectionObserver',
  'matchMedia', 'getComputedStyle', 'requestAnimationFrame', 'cancelAnimationFrame', 'DOMRect', 'Image',
];

const jsonResponse = (body, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => structuredClone(body),
});

/**
 * @param page    the HTML file of the page under test, relative to web/ (the dashboard by default).
 * @param routes  `{ 'GET /path': (query, request) => body | { status, body } }`; a path nobody listed answers `{ data: null }`
 *                and is recorded in `unstubbed`.
 */
export function createPage({ routes, page = 'index.html', url = 'http://localhost/', cookie = 'portal_csrf=test-token' }) {
  const window = new Window({
    url,
    settings: {
      disableJavaScriptEvaluation: true,
      disableJavaScriptFileLoading: true,
      disableCSSFileLoading: true,
      disableComputedStyleRendering: true,
    },
  });
  window.document.write(htmlOf(page));
  window.document.cookie = cookie;

  const requests = [];
  const unstubbed = [];
  const fetchStub = async (input, init = {}) => {
    const { pathname, searchParams } = new URL(String(input), window.location.href);
    const method = String(init.method || 'GET').toUpperCase();
    const key = `${method} ${pathname}`;
    const query = Object.fromEntries(searchParams);
    requests.push({ key, query, body: init.body ? JSON.parse(init.body) : null, headers: init.headers });
    const route = routes[key];
    if (!route) {
      unstubbed.push(key);
      return jsonResponse({ data: null });
    }
    const answer = await route(query, requests.at(-1));
    return answer?.status ? jsonResponse(answer.body ?? {}, answer.status) : jsonResponse(answer);
  };

  // Stubs for what a headless DOM lacks. Chart.js asks the canvas for a 2D context and for the sizes of its parent;
  // happy-dom lays nothing out, so the context only has to answer calls and the sizes are zero.
  const noop = () => {};
  window.HTMLCanvasElement.prototype.getContext = function getContext() {
    const canvas = this;
    return new Proxy({}, {
      get: (_, name) => {
        if (name === 'canvas') return canvas;
        if (name === 'measureText') return () => ({ width: 0 });
        if (name === 'createLinearGradient') return () => ({ addColorStop: noop });
        return noop;
      },
      set: () => true,
    });
  };
  class ResizeObserverStub {
    observe() {}

    unobserve() {}

    disconnect() {}
  }
  window.ResizeObserver = ResizeObserverStub;
  window.matchMedia ||= () => ({
    matches: false, addEventListener: noop, removeEventListener: noop, addListener: noop, removeListener: noop,
  });
  window.requestAnimationFrame = (callback) => window.setTimeout(callback, 0);
  window.cancelAnimationFrame = (id) => window.clearTimeout(id);

  const intervals = new Set();
  const originals = new Map();
  const install = (name, value) => {
    if (!originals.has(name)) originals.set(name, Object.getOwnPropertyDescriptor(globalThis, name));
    Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
  };
  WINDOW_GLOBALS.forEach((name) => {
    const value = window[name];
    install(name, typeof value === 'function' && !/^[A-Z]/.test(name) ? value.bind(window) : value);
  });
  install('fetch', fetchStub);
  // The idle-session monitor ticks forever; the test ends by clearing whatever is still ticking.
  const realSetInterval = globalThis.setInterval;
  const realClearInterval = globalThis.clearInterval;
  install('setInterval', (...args) => {
    const id = realSetInterval(...args);
    intervals.add(id);
    return id;
  });
  install('clearInterval', (id) => {
    intervals.delete(id);
    realClearInterval(id);
  });

  return {
    window,
    document: window.document,
    requests,
    unstubbed,
    paths: () => requests.map((request) => request.key),
    requestsTo: (key) => requests.filter((request) => request.key === key),
    async close() {
      intervals.forEach((id) => realClearInterval(id));
      intervals.clear();
      await window.happyDOM.close();
      originals.forEach((descriptor, name) => {
        if (descriptor) Object.defineProperty(globalThis, name, descriptor);
        else delete globalThis[name];
      });
    },
  };
}

/** Bounded poll: resolves when `condition()` holds, fails with `what` after `timeoutMs` of wall time. No fixed sleeps. */
export async function until(condition, what, { timeoutMs = 5000 } = {}) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (condition()) return;
    await new Promise((resolve) => { setImmediate(resolve); });
  }
  if (condition()) return;
  throw new Error(`timed out waiting for: ${what}`);
}
