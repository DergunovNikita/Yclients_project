// Merely touching window.localStorage throws when the browser blocks site data, so every read goes through here.
// The global is read at call time: tests stub it.
export function safeLocalStorage() {
  try {
    return typeof localStorage === 'undefined' ? null : globalThis.localStorage;
  } catch {
    return null;
  }
}

export function safeSessionStorage() {
  try {
    return typeof sessionStorage === 'undefined' ? null : globalThis.sessionStorage;
  } catch {
    return null;
  }
}
