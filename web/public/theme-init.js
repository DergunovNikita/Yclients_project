// Sets <html data-theme> before the first paint. Classic script: CSP `script-src 'self'` forbids inline code.
// Keep the resolution in step with src/theme.js (a module cannot import from public/).
(function () {
  var choice = 'system';
  try {
    var stored = localStorage.getItem('app_theme');
    if (stored === 'light' || stored === 'dark') choice = stored;
  } catch (e) { /* site data blocked: follow the OS */ }
  var dark = choice === 'dark';
  if (choice === 'system') {
    try { dark = window.matchMedia('(prefers-color-scheme: dark)').matches; } catch (e) { dark = false; }
  }
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  if (choice !== 'system') {
    var metas = document.querySelectorAll('meta[name="theme-color"]');
    for (var i = 0; i < metas.length; i++) metas[i].setAttribute('content', dark ? '#0b1220' : '#f5f7fb');
  }
})();
