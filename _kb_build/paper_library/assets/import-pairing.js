(() => {
  'use strict';
  const install = document.querySelector('#install-userscript');
  const pair = document.querySelector('#pair-browser');
  const status = document.querySelector('#pairing-status');
  let frame;
  let timer;
  let waiting = false;
  let attempt = 0;

  function probe() {
    clearTimeout(timer);
    if (!pair.disabled || document.hidden) return;
    if (!frame) {
      frame = document.createElement('iframe');
      frame.hidden = true;
      frame.title = 'Check for the Paper Library userscript';
      document.body.append(frame);
    }
    // Tampermonkey evaluates newly loaded documents after installation.
    frame.src = '/import/probe?attempt=' + (++attempt);
    if (waiting) timer = setTimeout(probe, 2000);
  }

  install.addEventListener('click', () => {
    if (!pair.disabled) return;
    waiting = true;
    status.textContent = 'Finish installing in Tampermonkey, then return here to pair.';
    timer = setTimeout(probe, 500);
  });

  const observer = new MutationObserver(() => {
    if (!pair.disabled) {
      clearTimeout(timer);
      observer.disconnect();
    }
  });
  observer.observe(pair, {attributes: true, attributeFilter: ['disabled']});
  window.addEventListener('focus', probe);
  document.addEventListener('visibilitychange', probe);
})();
