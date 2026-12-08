// The stylesheets (theme.css tokens, themeSwitcher.css) are linked from each page's <head>, not imported here:
// a <link> paints with the first frame, so the page does not flash before `theme-init.js` and the tokens apply.
const THEME_STORAGE_KEY = 'app_theme';
const CHOICES = ['system', 'light', 'dark'];
const THEME_COLOR = { light: '#f5f7fb', dark: '#0b1220' };
const DARK_QUERY = '(prefers-color-scheme: dark)';

// public/theme-init.js resolves the same way before the first paint; it is a classic script outside the bundle,
// so the few lines are duplicated rather than shared.
function osPrefersDark() {
  try {
    return window.matchMedia(DARK_QUERY).matches;
  } catch {
    return false;
  }
}

function readChoice() {
  try {
    const stored = localStorage.getItem(THEME_STORAGE_KEY);
    return stored === 'light' || stored === 'dark' ? stored : 'system';
  } catch {
    return 'system';
  }
}

// Set only while site data is blocked: the choice then lasts until the page reloads.
let memoryChoice = null;

export function themeChoice() {
  return memoryChoice ?? readChoice();
}

function resolve(choice) {
  if (choice === 'system') return osPrefersDark() ? 'dark' : 'light';
  return choice;
}

export function currentTheme() {
  return document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light';
}

function syncThemeColorMetas(choice, theme) {
  // For "system" each meta goes back to its own media query's colour (light first, dark second).
  document.querySelectorAll('meta[name="theme-color"]').forEach((meta, index) => {
    const shown = choice === 'system' ? (index === 0 ? 'light' : 'dark') : theme;
    meta.setAttribute('content', THEME_COLOR[shown]);
  });
}

function apply() {
  const choice = themeChoice();
  const theme = resolve(choice);
  const changed = currentTheme() !== theme;
  document.documentElement.dataset.theme = theme;
  syncThemeColorMetas(choice, theme);
  if (changed) document.dispatchEvent(new CustomEvent('portal:theme-change', { detail: { theme } }));
}

export function setThemeChoice(choice) {
  if (!CHOICES.includes(choice)) return;
  memoryChoice = choice;
  try {
    if (choice === 'system') localStorage.removeItem(THEME_STORAGE_KEY);
    else localStorage.setItem(THEME_STORAGE_KEY, choice);
    memoryChoice = null;
  } catch {
    /* kept in memory */
  }
  apply();
}

/** Computed value of the custom property `--name` on <html>, for libraries that cannot read CSS variables. */
export function cssColor(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(`--${name}`).trim();
}

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  try {
    window.matchMedia(DARK_QUERY).addEventListener('change', () => {
      if (themeChoice() === 'system') apply();
    });
  } catch {
    /* no matchMedia: the OS preference is read once */
  }
  window.addEventListener('storage', (event) => {
    if (event.key === THEME_STORAGE_KEY || event.key === null) {
      memoryChoice = null;
      apply();
    }
  });
}

const ICONS = {
  system: '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/>',
  light: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
  dark: '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>',
};

function iconSvg(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');
  svg.innerHTML = ICONS[name]; // constants above, no user data
  return svg;
}

/**
 * Render the System / Light / Dark segmented control into `container`. `t` is passed in (not imported) so this
 * module stays free of i18n.js. Calling it again on the same container is a no-op.
 */
export function mountThemeSwitcher(container, t) {
  if (!container || container.querySelector('.theme-switcher__group')) return;
  const group = document.createElement('div');
  group.className = 'theme-switcher__group';
  group.setAttribute('role', 'group');
  group.setAttribute('aria-label', t('theme.label'));
  const buttons = CHOICES.map((choice) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'theme-switcher__btn';
    button.dataset.choice = choice;
    button.title = t(`theme.${choice}`);
    button.setAttribute('aria-label', t(`theme.${choice}`));
    button.appendChild(iconSvg(choice));
    button.addEventListener('click', () => {
      setThemeChoice(choice);
      sync();
    });
    group.appendChild(button);
    return button;
  });
  const sync = () => {
    const active = themeChoice();
    buttons.forEach((button) => button.setAttribute('aria-pressed', String(button.dataset.choice === active)));
  };
  sync();
  // Switching between "system" and its own value changes the choice but not the theme, so no theme event fires.
  window.addEventListener('storage', sync);
  document.addEventListener('portal:theme-change', sync);
  container.appendChild(group);
}
