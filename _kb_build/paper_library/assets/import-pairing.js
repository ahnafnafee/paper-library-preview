(() => {
  'use strict';
  const install = document.querySelector('#install-userscript');
  const pair = document.querySelector('#pair-browser');
  const status = document.querySelector('#pairing-status');
  const form = document.querySelector('#pdf-import-form');
  const latest = document.querySelector('#latest-download');
  const save = document.querySelector('#import-pdf');
  const back = document.querySelector('#back-import');
  const framePreview = document.querySelector('#pdf-preview');
  const address = form.elements.pdfUrl;
  const authorization = 'Bearer ' + document.querySelector('#pairing-code').value;
  let selectedFile;

  address.addEventListener('input', () => {
    const value = address.value.trim();
    if (address.validity.customError && status.textContent === address.validationMessage) status.textContent = '';
    address.setCustomValidity('');
    if (!/^blob:/i.test(value) || new URL(value).origin === location.origin) return;
    const message = /^blob:moz-extension:|^blob:chrome-extension:/i.test(value)
      ? 'Only the extension that created this PDF can read its address. Press Ctrl+S in the PDF tab, then choose Preview latest download.'
      : 'On the original website, open Tampermonkey → Save PDF from blob URL and paste this address there.';
    address.setCustomValidity(message);
    status.textContent = message;
  });

  form.elements.pdfFile.addEventListener('change', () => {
    if (form.elements.pdfFile.files.length && address.validity.customError) {
      address.value = '';
      address.dispatchEvent(new Event('input'));
    }
  });

  async function localRequest(path, options = {}) {
    const response = await fetch(path, {
      method: 'POST', redirect: 'error', body: options.body,
      headers: {Authorization: authorization, ...options.headers},
    });
    if (!response.ok) {
      const result = await response.json().catch(() => ({}));
      throw new Error(result.error || 'Could not read the PDF. Choose the downloaded file instead.');
    }
    return response;
  }

  latest.addEventListener('click', async event => {
    if (!event.isTrusted || latest.disabled) return;
    latest.disabled = true;
    status.textContent = 'Checking Downloads…';
    try {
      const response = await localRequest('/api/import/latest');
      const name = decodeURIComponent(response.headers.get('X-Paper-Filename'));
      const pdf = await response.blob();
      if (document.body.classList.contains('viewing')) return;
      selectedFile = new File([pdf], name, {type: 'application/pdf'});
      framePreview.src = URL.createObjectURL(selectedFile);
      framePreview.hidden = false;
      document.body.classList.add('viewing');
      address.disabled = form.elements.pdfFile.disabled = true;
      form.elements.pdfTitle.value = '';
      form.elements.pdfTitle.placeholder = 'Use the PDF title';
      save.textContent = 'Save to Papers';
      save.disabled = back.hidden = false;
      status.textContent = name;
    } catch (error) {
      status.textContent = error.message;
    } finally {
      latest.disabled = false;
    }
  });

  back.addEventListener('click', () => location.reload());
  // A local preview can be saved even when the userscript is unavailable.
  form.addEventListener('submit', async event => {
    if (!selectedFile) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (!event.isTrusted || save.disabled) return;
    save.disabled = back.disabled = true;
    status.textContent = 'Saving PDF…';
    try {
      const response = await localRequest('/api/import', {
        body: selectedFile,
        headers: {
          'Content-Type': 'application/pdf',
          'X-Paper-Filename': encodeURIComponent(selectedFile.name),
          'X-Paper-Title': encodeURIComponent(form.elements.pdfTitle.value.trim()),
        },
      });
      const receipt = await response.json();
      status.textContent = (receipt.duplicate ? 'Already in Papers · ' : 'Saved in Papers · ') + receipt.file;
    } catch (error) {
      status.textContent = error.message;
      save.disabled = false;
    } finally {
      back.disabled = false;
    }
  }, true);
  let frame;
  let timer;
  let waiting = false;
  let attempt = 0;

  function probe() {
    clearTimeout(timer);
    if (!pair.disabled || document.hidden || selectedFile) return;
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
