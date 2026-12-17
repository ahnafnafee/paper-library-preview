(() => {
  'use strict';
  const key = 'paper-library-theme';
  // Earlier builds prefixed both settings with the library name.
  try {
    for (const setting of [key, 'paper-library-preferences']) {
      if (localStorage.getItem(setting) !== null) continue;
      const previous = Object.keys(localStorage).find(name => name.endsWith('-' + setting));
      if (previous) localStorage.setItem(setting, localStorage.getItem(previous));
    }
  } catch {} // Storage may be disabled.
  const system = matchMedia('(prefers-color-scheme: dark)');
  function savedTheme() {
    try { return localStorage.getItem(key); } catch { return null; }
  }
  let preference = savedTheme();
  function apply() {
    const dark = preference === 'dark' || (preference !== 'light' && system.matches);
    document.documentElement.dataset.theme = dark ? 'dark' : 'light';
    const toggle = document.querySelector('#theme-toggle');
    if (toggle) {
      toggle.setAttribute('aria-pressed', String(dark));
      toggle.title = dark ? 'Switch to light mode' : 'Switch to dark mode';
    }
  }
  apply();
  document.addEventListener('DOMContentLoaded', () => {
    apply();
    document.querySelector('#theme-toggle')?.addEventListener('click', () => {
      preference = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
      try { localStorage.setItem(key, preference); } catch {}
      apply();
    });
  });
  system.addEventListener('change', apply);
  window.addEventListener('storage', event => {
    if (event.key === key || event.key === null) {
      preference = savedTheme();
      apply();
    }
  });
})();
