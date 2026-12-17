// ==UserScript==
// @name         Paper Library PDF Import
// @namespace    paper-library-preview
// @version      1.7.1
// @description  File a PDF you select in the local numbered Papers library.
// @match        https://*/*
// @match        http://*/*
// @connect      127.0.0.1
// @connect      *
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_deleteValue
// @grant        GM_addValueChangeListener
// @grant        GM_removeValueChangeListener
// @grant        GM_registerMenuCommand
// @grant        GM_openInTab
// @grant        GM_xmlhttpRequest
// @run-at       document-idle
// ==/UserScript==

(() => {
  'use strict';

  const library = 'http://127.0.0.1:8879';
  const pairingKey = 'paperLibraryPairing';
  const maxBytes = 256 * 1024 * 1024;
  const openImport = () => GM_openInTab(library + '/import', {active: true});
  let active = false;

  function pdfUrl(value, base) {
    let url;
    try {
      url = new URL(value, base);
    } catch {
      throw new Error('Enter the full PDF address.');
    }
    if (url.protocol === 'blob:') {
      if (url.origin !== location.origin) {
        throw new Error('Open the original website and use Save PDF from blob URL there. For extension PDFs, press Ctrl+S and use Preview latest download.');
      }
    } else if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) {
      throw new Error('Use an HTTP or HTTPS PDF address, or choose a PDF file.');
    }
    url.hash = '';
    return url.href;
  }

  function urlFilename(url) {
    const name = new URL(url).pathname.split('/').pop() || '';
    try { return decodeURIComponent(name); } catch { return name; }
  }

  function downloadPdf(url) {
    if (url.startsWith('blob:')) return readBlob(url);
    return new Promise((resolve, reject) => {
      const accessError = () => new Error('The site did not return a PDF. Try its download link, then choose the saved file in Paper Library.');
      const request = GM_xmlhttpRequest({
        method: 'GET',
        url,
        responseType: 'blob',
        timeout: 120000,
        onprogress(event) {
          if (event.loaded > maxBytes) {
            reject(new Error('The PDF exceeds the 256 MB import limit.'));
            request.abort();
          }
        },
        onload({status, response, finalUrl}) {
          if (status === 200 && typeof response?.slice === 'function') {
            resolve({pdf: response, filename: urlFilename(finalUrl || url)});
          } else {
            reject(accessError());
          }
        },
        onerror: () => reject(accessError()),
        ontimeout: () => reject(new Error('The PDF download timed out.')),
        onabort: () => reject(new Error('The PDF download was stopped.')),
      });
    });
  }

  async function readBlob(url) {
    const response = await fetch(url).catch(() => null);
    if (!response?.ok) throw new Error('The PDF link expired or is private to another tab. Reopen it on the original website.');
    if (Number(response.headers.get('Content-Length')) > maxBytes) {
      throw new Error('The PDF exceeds the 256 MB import limit.');
    }
    const pdf = await response.blob();
    if (await pdf.slice(0, 5).text() !== '%PDF-') throw new Error('This blob does not contain a PDF.');
    return {pdf, filename: 'Paper.pdf'};
  }

  // Exchange only short-lived requests and receipts. PDF bytes stay in the
  // source tab until the import page selects one responder to upload them.
  function waitForReply(key, timeout, message) {
    return new Promise((resolve, reject) => {
      const listener = GM_addValueChangeListener(key, (_, old, reply) => {
        if (!reply) return;
        clearTimeout(timer);
        GM_removeValueChangeListener(listener);
        GM_deleteValue(key);
        resolve(reply);
      });
      const timer = setTimeout(() => {
        GM_removeValueChangeListener(listener);
        reject(new Error(message));
      }, timeout);
    });
  }

  async function saveBlobAddress(value, title, token, options) {
    const url = new URL(value);
    url.hash = '';
    if (url.origin === library || !/^https?:\/\//.test(url.origin)) {
      const item = await readBlob(url.href).catch(() => {
        throw new Error('Firefox could not read this private or expired blob. Press Ctrl+S in the PDF tab and choose Preview latest download.');
      });
      return savePdf(item, title, token, options);
    }
    const id = 'pdf-' + crypto.getRandomValues(new Uint32Array(4)).join('-');
    const channel = 'blob-request:' + url.origin;
    const offer = waitForReply(id, 10000, 'No matching tab could read this blob. Keep the source website open with the updated script, or use Preview latest download.');
    GM_setValue(channel, {id, url: url.href, expires: Date.now() + 10000});
    try {
      const {responder} = await offer;
      const result = waitForReply(id + ':receipt', 130000, 'The source tab did not confirm the save. Check your library.');
      GM_setValue(responder, {title, options});
      const receipt = await result;
      if (receipt.error) throw new Error(receipt.error);
      return receipt;
    } finally {
      if (GM_getValue(channel, null)?.id === id) GM_deleteValue(channel);
      GM_deleteValue(id);
    }
  }

  async function offerBlob(_, old, request) {
    if (!request || request.expires < Date.now()) return;
    const token = GM_getValue(pairingKey, '');
    if (!token) return;
    const url = new URL(request.url);
    if (url.protocol !== 'blob:' || url.origin !== location.origin) return;
    const item = await readBlob(url.href).catch(() => null);
    if (!item || Date.now() >= request.expires) return;
    const responder = request.id + ':' + crypto.getRandomValues(new Uint32Array(4)).join('-');
    const accepted = waitForReply(responder, 12000, 'Expired').catch(() => null);
    GM_setValue(request.id, {responder});
    const selection = await accepted;
    if (!selection) return;
    const receipt = await savePdf(item, selection.title, token, selection.options).catch(error => ({error: error.message}));
    GM_setValue(request.id + ':receipt', receipt);
  }

  async function savePdf({pdf, filename}, title, token, {inspect = false, hash = ''} = {}) {
    if (pdf.size > maxBytes) throw new Error('The PDF exceeds the 256 MB import limit.');
    if (await pdf.slice(0, 5).text() !== '%PDF-') throw new Error('The selected item is not a PDF.');
    return new Promise((resolve, reject) => {
      GM_xmlhttpRequest({
        method: 'POST',
        url: library + (inspect ? '/api/import/preview' : '/api/import'),
        headers: {
          Authorization: 'Bearer ' + token,
          'Content-Type': 'application/pdf',
          'X-Paper-Title': encodeURIComponent(title),
          'X-Paper-Filename': encodeURIComponent(filename),
          'X-Paper-Hash': hash,
        },
        data: pdf,
        responseType: 'json',
        anonymous: true,
        timeout: 120000,
        onload({status, response}) {
          if (status === 200 || status === 201) resolve(response);
          else reject(new Error(response?.error || 'The Paper Library could not file the PDF.'));
        },
        onerror: () => reject(new Error('Open the local Paper Library and try again.')),
        ontimeout: () => reject(new Error('The Paper Library did not respond in time.')),
        onabort: () => reject(new Error('The PDF transfer was stopped.')),
      });
    });
  }

  function receiptMessage(receipt) {
    return (receipt.duplicate ? 'Already in Papers\n' : 'Saved in Papers\n') + receipt.file;
  }

  function openPreview(selection) {
    const key = 'preview-' + Array.from(crypto.getRandomValues(new Uint32Array(4)),
      n => n.toString(16).padStart(8, '0')).join('');
    GM_setValue(key, {...selection, created: Date.now()});
    GM_openInTab(library + '/import#' + key, {active: true});
    setTimeout(() => GM_deleteValue(key), 60000);
  }

  function bindPairing(page) {
    const pair = page.querySelector('#pair-browser');
    const code = page.querySelector('#pairing-code');
    const status = page.querySelector('#pairing-status');
    const form = page.querySelector('#pdf-import-form');
    const save = page.querySelector('#import-pdf');
    if (!pair?.disabled || !code || !status || !form || !save) return;
    const paired = 'This browser is paired. Drop a PDF here or use Preview in Papers on a PDF link.';
    const view = page.defaultView;
    const frame = page.querySelector('#pdf-preview');
    const drop = page.querySelector('#drop-pdf');
    const inspectButton = page.querySelector('#preview-details');
    const details = page.querySelector('#details');
    let revision = 0;
    form.addEventListener('input', () => revision++);
    let preview;
    let pending;
    let busy = false;

    async function showPreview(selection) {
      if (busy || !frame) return;
      if (GM_getValue(pairingKey, '') !== code.value) {
        pending = selection;
        status.textContent = 'Pair this browser to preview the selected PDF.';
        return;
      }
      busy = true;
      save.disabled = true;
      status.textContent = 'Opening PDF…';
      try {
        const item = selection.pdf ? selection : await downloadPdf(selection.url);
        if (item.pdf.size > maxBytes || await item.pdf.slice(0, 5).text() !== '%PDF-') {
          throw new Error('Choose a PDF up to 256 MB. If the site requires a login, drop the downloaded file here.');
        }
        const blob = item.pdf.slice(0, item.pdf.size, 'application/pdf');
        const src = view.URL.createObjectURL(blob);
        view.addEventListener('pagehide', event => {
          if (!event.persisted) view.URL.revokeObjectURL(src);
        }, {once: true});
        revision++;
        if (details) {
          details.hidden = true;
          delete details.dataset.hash;
        }
        preview = item;
        frame.src = src;
        frame.hidden = false;
        page.body.classList.add('viewing');
        form.elements.pdfUrl.disabled = form.elements.pdfFile.disabled = true;
        form.elements.pdfTitle.value = selection.title || '';
        form.elements.pdfTitle.placeholder = 'Use the PDF title';
        save.textContent = 'Save to Papers';
        status.textContent = item.filename || 'PDF preview';
      } catch (error) {
        status.textContent = error.message;
      } finally {
        busy = false;
        save.disabled = false;
      }
    }
    const alreadyPaired = GM_getValue(pairingKey, '') === code.value;
    status.textContent = alreadyPaired ? paired : 'Tampermonkey detected. Pair this browser to enable PDF import.';
    pair.addEventListener('click', event => {
      if (!event.isTrusted || !/^[A-Za-z0-9_-]{43}$/.test(code.value)) return;
      GM_setValue(pairingKey, code.value);
      status.textContent = paired;
      save.disabled = false;
      if (pending) {
        showPreview(pending);
        pending = null;
      }
    });
    async function submit(event, inspect = false) {
      event.preventDefault();
      if (!event.isTrusted || busy) return;
      const current = revision;
      function show(result) {
        if (current !== revision) return;
        form.dispatchEvent(new view.CustomEvent('paper-details', {detail: JSON.stringify(result)}));
      }
      function message(text) {
        if (inspect) show({message: text});
        else status.textContent = text;
      }
      const token = GM_getValue(pairingKey, '');
      if (token !== code.value) {
        message('Pair this browser before importing.');
        return;
      }
      const link = form.elements.pdfUrl.value.trim();
      const file = form.elements.pdfFile.files[0];
      if (!preview && Boolean(link) === Boolean(file)) {
        message('Enter a PDF URL or choose a PDF file.');
        return;
      }
      const title = form.elements.pdfTitle.value.trim();
      const options = {inspect, hash: inspect ? '' : details?.dataset.hash || ''};
      busy = save.disabled = true;
      if (inspectButton) inspectButton.disabled = true;
      message(inspect ? 'Checking filename and citation…' : 'Reading the PDF…');
      try {
        let result;
        if (!preview && /^blob:/i.test(link)) {
          result = await saveBlobAddress(link, title, token, options);
        } else {
          const selection = preview || (file ? {pdf: file, filename: file.name} : await downloadPdf(pdfUrl(link)));
          result = await savePdf(selection, title, token, options);
        }
        if (inspect) {
          show(result);
        } else {
          if (details) {
            details.hidden = true;
            delete details.dataset.hash;
          }
          status.textContent = receiptMessage(result);
        }
      } catch (error) {
        message(error.message);
      } finally {
        busy = save.disabled = false;
        if (inspectButton) inspectButton.disabled = false;
      }
    }
    form.addEventListener('submit', event => submit(event));
    if (inspectButton) {
      form.dataset.previewReady = 'true';
      inspectButton.addEventListener('click', event => submit(event, true));
    }
    save.disabled = !alreadyPaired;
    pair.disabled = false;
    if (!frame || !drop) return;
    drop.addEventListener('dragover', event => {
      event.preventDefault();
      drop.classList.add('over');
    });
    drop.addEventListener('dragleave', () => drop.classList.remove('over'));
    drop.addEventListener('drop', event => {
      event.preventDefault();
      drop.classList.remove('over');
      if (!event.isTrusted || busy) return;
      const data = event.dataTransfer;
      const file = data.files[0];
      if (file) return showPreview({pdf: file, filename: file.name});
      const value = data.getData('text/uri-list') || data.getData('text/x-moz-url') || data.getData('text/plain');
      try {
        const link = value.split(/\r?\n/).find(line => line && !line.startsWith('#'));
        showPreview({url: pdfUrl(link)});
      } catch (error) {
        status.textContent = error.message;
      }
    });
    const key = view.location.hash.slice(1);
    if (/^preview-[a-f0-9]{32}$/.test(key)) {
      const selection = GM_getValue(key, null);
      GM_deleteValue(key);
      view.history.replaceState(null, '', '/import');
      if (selection && Date.now() - selection.created < 60000) showPreview(selection);
      else status.textContent = 'This preview expired. Open the PDF link again.';
    }
  }

  if (location.origin === library) {
    if (location.pathname === '/import' && window.top === window) {
      bindPairing(document);
    } else if (location.pathname === '/import/probe' && window.parent === window.top && window.parent !== window) {
      try {
        if (window.parent.location.origin === library && window.parent.location.pathname === '/import') {
          bindPairing(window.parent.document);
        }
      } catch {}
    }
    return;
  }

  GM_addValueChangeListener('blob-request:' + location.origin, offerBlob);
  if (window.top !== window) return;

  function pdfLink(link) {
    const label = (link.getAttribute('aria-label') || link.textContent || '').replace(/\s+/g, ' ').trim();
    const download = /^(?:download|view|open)?\s*(?:the )?pdf\b/i.test(label);
    if (download || link.type === 'application/pdf' || /\.pdf(?:[?#]|$)/i.test(link.href) ||
        (link.protocol === 'blob:' && /\.pdf$/i.test(link.download || label))) {
      return {label, download};
    }
  }

  function pdfLinks() {
    const articleTitle = (document.querySelector('meta[name="citation_title" i]')?.content ||
      document.querySelector('main h1, h1')?.textContent || '').trim();
    const options = new Map();
    function add(value, label, title = '') {
      if (!value) return;
      try {
        const url = pdfUrl(value, document.baseURI);
        if (!options.has(url)) options.set(url, {url, label: label || urlFilename(url) || url, title});
      } catch {}
    }
    if (/\.pdf$/i.test(location.pathname)) add(location.href);
    for (const meta of document.querySelectorAll('meta[name="citation_pdf_url" i], meta[name="eprints.document_url" i]')) {
      add(meta.content, articleTitle || 'Article PDF', articleTitle);
    }
    for (const link of document.querySelectorAll('a[href], link[type="application/pdf"][href]')) {
      const match = pdfLink(link);
      if (match) add(link.href, match.label, match.download ? articleTitle : '');
    }
    for (const embed of document.querySelectorAll('iframe[src^="blob:"],embed[src^="blob:"],object[data^="blob:"]')) {
      add(embed.src || embed.data, embed.title || 'Embedded PDF');
    }
    return [...options.values()];
  }

  async function save(preview = false, selected = null) {
    if (active) return;
    const token = GM_getValue(pairingKey, '');
    if (!token) {
      openImport();
      return;
    }
    active = true;
    try {
      const links = selected ? [selected] : pdfLinks();
      let selection = links[0];
      if (links.length > 1) {
        const choice = prompt('Choose the PDF to save\n' + links.map((link, i) =>
          (i + 1) + '. ' + link.label.slice(0, 100)).join('\n'), '1');
        if (choice === null) return;
        selection = links[Number(choice) - 1];
        if (!selection) throw new Error('Choose a number from the PDF list.');
      } else if (!selection) {
        openImport();
        return;
      }
      if (preview && !selection.url.startsWith('blob:')) return openPreview(selection);
      const download = await downloadPdf(selection.url);
      if (selection.url.startsWith('blob:')) {
        const title = prompt('Save this PDF to Papers? Leave the title blank to use PDF metadata.', selection.title || '');
        if (title === null) return;
        selection.title = title.trim();
      }
      alert(receiptMessage(await savePdf(download, selection.title, token)));
    } catch (error) {
      alert(error.message);
    } finally {
      active = false;
    }
  }

  let hideTimer;
  let button;
  function hideSoon() {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => button?.remove(), 450);
  }
  document.addEventListener('mouseover', event => {
    if (!event.isTrusted) return;
    const link = event.target.closest?.('a[href]');
    if (!link || link.contains(event.relatedTarget) || !pdfLink(link)) return;
    let url;
    try { url = pdfUrl(link.href); } catch { return; }
    clearTimeout(hideTimer);
    button?.remove();
    button = document.createElement('button');
    button.type = 'button';
    button.textContent = url.startsWith('blob:') ? 'Save to Papers' : 'Preview in Papers';
    button.style.cssText = 'all:initial;position:fixed;z-index:2147483647;background:#21523c;color:white;font:600 15px/22px "Google Sans",system-ui,sans-serif;padding:9px 16px;border-radius:30px;cursor:pointer;box-shadow:0 2px 8px #0003';
    document.body.append(button);
    const rect = link.getBoundingClientRect();
    button.style.left = Math.max(0, Math.min(rect.left, innerWidth - button.offsetWidth)) + 'px';
    button.style.top = (rect.bottom + button.offsetHeight + 6 < innerHeight ?
      rect.bottom + 4 : Math.max(0, rect.top - button.offsetHeight - 4)) + 'px';
    link.addEventListener('mouseleave', hideSoon, {once: true});
    button.addEventListener('mouseenter', () => clearTimeout(hideTimer));
    button.addEventListener('mouseleave', hideSoon);
    button.addEventListener('click', click => {
      if (!click.isTrusted) return;
      button.remove();
      if (url.startsWith('blob:')) save(false, {url, title: ''});
      else {
        const title = document.querySelector('meta[name="citation_title" i]')?.content.trim();
        const articlePdf = title && [...document.querySelectorAll('meta[name="citation_pdf_url" i]')]
          .some(meta => {
            try { return pdfUrl(meta.content, document.baseURI) === url; }
            catch { return false; }
          });
        openPreview({url, title: articlePdf ? title : ''});
      }
    });
  });
  GM_registerMenuCommand('Preview PDF in Papers', () => save(true));
  GM_registerMenuCommand('Save PDF from blob URL', () => {
    const value = prompt('Paste the blob URL created by this website.');
    if (!value) return;
    try {
      const url = pdfUrl(value.trim());
      if (!url.startsWith('blob:')) throw new Error('Enter a blob: URL.');
      save(false, {url, title: ''});
    } catch (error) {
      alert(error.message);
    }
  });
  GM_registerMenuCommand('Save PDF to Papers', () => save());
  GM_registerMenuCommand('Open PDF import', openImport);
})();
