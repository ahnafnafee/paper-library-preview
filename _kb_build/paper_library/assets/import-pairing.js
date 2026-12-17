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
  const previewButton = document.querySelector('#preview-details');
  const details = document.querySelector('#details');
  let revision = 0;

  function clearDetails() {
    revision++;
    details.hidden = true;
    delete details.dataset.hash;
  }
  form.addEventListener('input', clearDetails);
  form.addEventListener('paper-details', event => {
    const result = JSON.parse(event.detail);
    details.hidden = false;
    details.replaceChildren();
    if (result.message) {
      details.textContent = result.message;
      return;
    }
    details.dataset.hash = result.sha256;
    const citation = result.citation;
    const list = document.createElement('dl');
    for (const [label, value] of [
      [result.duplicate ? 'Already saved' : 'Proposed filename', result.file || 'Enter a paper title and preview again.'],
      ['Title', citation.title], ['Author', citation.author], ['Year', citation.year],
      ['Venue', citation.venue], ['DOI', citation.doi], ['Pages', result.pages],
    ]) {
      const term = document.createElement('dt');
      const description = document.createElement('dd');
      term.textContent = label;
      description.textContent = value || 'Unknown';
      list.append(term, description);
    }
    details.append(list);
    if (!result.duplicate && result.file) {
      const note = document.createElement('small');
      note.textContent = 'The number is assigned when you save. Indexing may refine the citation.';
      details.append(note);
    }
  });

  previewButton.addEventListener('click', async event => {
    if (!event.isTrusted) return;
    const file = selectedFile || (!address.disabled && !address.value && form.elements.pdfFile.files[0]);
    if (!file && form.dataset.previewReady) return;
    event.stopImmediatePropagation();
    clearDetails();
    const current = revision;
    function show(result) {
      if (revision === current) form.dispatchEvent(new CustomEvent('paper-details', {detail: JSON.stringify(result)}));
    }
    if (!file) {
      show({message: 'Choose a PDF file, or update and pair Tampermonkey to preview a URL.'});
      return;
    }
    previewButton.disabled = true;
    show({message: 'Checking filename and citation…'});
    try {
      const response = await localRequest('/api/import/preview', {
        body: file, headers: pdfHeaders(file),
      });
      show(await response.json());
    } catch (error) {
      show({message: error.message});
    } finally {
      previewButton.disabled = false;
    }
  }, true);

  function pdfHeaders(file) {
    return {
      'Content-Type': 'application/pdf',
      'X-Paper-Filename': encodeURIComponent(file.name),
      'X-Paper-Title': encodeURIComponent(form.elements.pdfTitle.value.trim()),
      'X-Paper-Hash': details.dataset.hash || '',
    };
  }

  address.addEventListener('input', () => {
    const value = address.value.trim();
    if (value.startsWith('blob:')) {
      status.textContent = /^blob:(moz|chrome)-extension:/i.test(value)
        ? 'This PDF belongs to a browser extension. If access fails, press Ctrl+S in the PDF tab and choose Preview latest download.'
        : 'Keep the website that created this PDF open with Tampermonkey enabled. Select Save PDF to Papers to read it.';
    }
  });

  form.elements.pdfFile.addEventListener('change', () => {
    if (form.elements.pdfFile.files.length && address.value.startsWith('blob:')) {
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
      clearDetails();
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
        headers: pdfHeaders(selectedFile),
      });
      const receipt = await response.json();
      clearDetails();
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
