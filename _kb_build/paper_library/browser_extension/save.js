const api = globalThis.browser ?? globalThis.chrome;
const library = "http://127.0.0.1:8879";
const maxSize = 256 * 1024 * 1024;
const source = document.querySelector("#source");
const status = document.querySelector("#status");
const title = document.querySelector("#title");
const save = document.querySelector("#save");
const choose = document.querySelector("#choose");
const file = document.querySelector("#file");
let pdfUrl;

async function loadSource() {
  const ticket = location.hash.slice(1);
  if (!/^[\da-f-]{36}$/.test(ticket)) throw new Error("Missing tab selection");
  const {[ticket]: tab} = await api.storage.session.get(ticket);
  await api.storage.session.remove(ticket);
  if (!tab || Date.now() - tab.created > 60_000 || !tab.url) {
    throw new Error("No readable PDF URL");
  }
  const url = new URL(tab.url);
  if (!["http:", "https:", "file:"].includes(url.protocol) || url.username || url.password) {
    throw new Error("Unsupported PDF URL");
  }
  url.hash = "";
  const host = url.hostname || "Local PDF";
  const tabTitle = tab.title && !/^(https?|file):/i.test(tab.title) ? tab.title : "";
  source.textContent = tabTitle && tabTitle !== host ? `${tabTitle} · ${host}` : host;
  pdfUrl = url;
  save.disabled = false;
}

async function readPdf(response) {
  const reader = response.body?.getReader();
  if (!reader) throw new Error("The PDF response was empty.");
  const chunks = [];
  let received = 0;
  try {
    while (true) {
      const {done, value} = await reader.read();
      if (done) break;
      received += value.byteLength;
      if (received > maxSize) throw new Error("Choose a PDF no larger than 256 MB.");
      chunks.push(value);
    }
  } catch (error) {
    await reader.cancel().catch(() => {});
    throw error;
  } finally {
    reader.releaseLock();
  }
  return new Blob(chunks, {type: "application/pdf"});
}

function filename(response, url) {
  const disposition = response.headers.get("content-disposition") ?? "";
  const encoded = disposition.match(/filename\*\s*=\s*UTF-8'[^']*'([^;]+)/i)?.[1];
  const plain = disposition.match(/filename\s*=\s*(?:"([^"]+)"|([^;]+))/i);
  const pathName = url.pathname.split("/").pop();
  const candidate = (encoded || plain?.[1] || plain?.[2] || pathName || "").trim();
  try {
    return decodeURIComponent(candidate);
  } catch {
    return candidate;
  }
}

async function importPdf(pdf, name) {
  if (pdf.size > maxSize) throw new Error("Choose a PDF no larger than 256 MB.");
  if (await pdf.slice(0, 5).text() !== "%PDF-") {
    throw new Error("The tab did not return a PDF. If you can download it in the viewer, choose the saved file here.");
  }
  const options = {credentials: "omit", redirect: "error", cache: "no-store"};
  const page = await fetch(`${library}/import`, {...options, signal: AbortSignal.timeout(8000)}).catch(() => null);
  if (!page?.ok) throw new Error("Open Paper Library on this computer, then try again.");
  const html = new DOMParser().parseFromString(await page.text(), "text/html");
  const code = html.querySelector("#pairing-code")?.value;
  if (!/^[A-Za-z0-9_-]{43}$/.test(code ?? "")) {
    throw new Error("The local Paper Library could not authorize the import.");
  }
  const response = await fetch(`${library}/api/import`, {
    ...options,
    method: "POST",
    headers: {
      Authorization: `Bearer ${code}`,
      "Content-Type": "application/pdf",
      "X-Paper-Title": encodeURIComponent(title.value.trim().toWellFormed()),
      "X-Paper-Filename": encodeURIComponent(name.slice(0, 500).toWellFormed()),
    },
    body: pdf,
    signal: AbortSignal.timeout(120_000),
  }).catch(() => null);
  if (!response) throw new Error("Could not reach Paper Library to save the PDF. Try again with the library open.");
  const receipt = await response.json().catch(() => ({}));
  if (!response.ok || typeof receipt.file !== "string") {
    throw new Error(receipt.error || "Paper Library could not save this PDF.");
  }
  status.textContent = receipt.duplicate ? `Already in Papers · ${receipt.file}` : `Saved · ${receipt.file}`;
}

async function run(action, working) {
  save.disabled = choose.disabled = title.disabled = true;
  status.textContent = working;
  try {
    await action();
  } catch (error) {
    status.textContent = error.message;
  } finally {
    save.disabled = !pdfUrl;
    choose.disabled = title.disabled = false;
  }
}

document.querySelector("form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!pdfUrl || save.disabled) return;
  run(async () => {
    const origin = pdfUrl.protocol === "file:" ? "file:///*" : `${pdfUrl.protocol}//${pdfUrl.hostname}/*`;
    const allowed = await api.permissions.request({origins: [origin]}).catch(() => false);
    if (!allowed) throw new Error("Allow access to the PDF’s site, or choose the downloaded file.");
    const response = await fetch(pdfUrl, {
      credentials: "include",
      cache: "no-store",
      signal: AbortSignal.timeout(120_000),
    }).catch(() => null);
    if (!response?.ok || response.status === 206 || response.headers.get("content-type")?.includes("text/html")) {
      throw new Error("The tab’s PDF could not be read. Download it in the viewer, then choose the file here.");
    }
    if (Number(response.headers.get("content-length")) > maxSize) {
      throw new Error("Choose a PDF no larger than 256 MB.");
    }
    const pdf = await readPdf(response);
    status.textContent = "Saving to Paper Library…";
    await importPdf(pdf, filename(response, new URL(response.url || pdfUrl)));
  }, "Reading PDF from the tab…");
});

choose.addEventListener("click", () => file.click());
file.addEventListener("change", () => {
  const [selected] = file.files;
  file.value = "";
  if (selected) run(() => importPdf(selected, selected.name), "Saving to Paper Library…");
});

loadSource().catch(() => {
  source.textContent = "This tab’s PDF URL is unavailable. You can still choose a downloaded PDF.";
});
