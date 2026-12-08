// Vite resolves two things a bare Node cannot, and tests reach them through the app modules:
// - the locale files are imported as plain JSON; Node refuses a JSON module unless the import spells
//   out `with { type: 'json' }`, so without the resolve hook no test can reach src/reports/charts.js
//   (format.js pulls i18n.js, which pulls the locales);
// - `import './x.css'` for side effects (auth.js, idleSession.js, customSelect.js); the load hook
//   hands those an empty module, tests never look at styles.
import { registerHooks } from 'node:module';

registerHooks({
  resolve(specifier, context, nextResolve) {
    const resolved = nextResolve(specifier, context);
    return resolved.url.endsWith('.json')
      ? { ...resolved, importAttributes: { type: 'json' } }
      : resolved;
  },
  load(url, context, nextLoad) {
    // A load hook that does not call nextLoad must say so with shortCircuit: true, or Node rejects its result.
    if (url.endsWith('.css')) return { format: 'module', source: 'export default {};', shortCircuit: true };
    return nextLoad(url, context);
  },
});
