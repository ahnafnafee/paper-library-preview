"""Local browser and command-line search across papers and their context."""
from __future__ import annotations

import argparse
import errno
import html
import hmac
import io
import json
import mimetypes
import os
import re
import shutil
import sys
import threading
import time
import webbrowser
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
from http.client import HTTPConnection, HTTPException
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from markdown_it import MarkdownIt
import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / "embed_index"))
import paper_index as papers
import bibliography
import browser_import
import preview_highlights
from reading_copies import ReadingCopies
import search_syntax

SHARED_STORE = HERE / "index"
PAIRING_STORE = (Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local/state")
                 / "Paper Library Preview" / papers.fingerprint_id({"root": str(ROOT.resolve())}))
STORE = PAIRING_STORE / "index"
MANIFEST = STORE / "manifest.json"
PROGRESS = STORE / "progress.json"
LOCK = STORE / "update.lock"
CITATIONS = STORE / "citations.json"
CITATION_LOCK = STORE / "citations.lock"
COPY_SETTLE_SECONDS = 60
COPY_SETTLE_CHECKS = 3
LIVE_SCAN_SECONDS = 3
LIVE_SETTLE_SECONDS = 8
PAGE_SIZE = 24
CATALOG_REFRESH_SECONDS = 30
VERSION = {"format": 1, "embedding": papers.fingerprint_id(papers.fingerprint()), "visual_tokens": 280}
CAPTION = re.compile(r"^\s*((?:extended data |supplementary )?(?:fig(?:ure)?\.?|table|scheme|plate)\s+[A-Z]?\d+[a-z]?)\s*[:.\s]", re.I)
IMAGE_SUFFIXES = {".png", ".jpeg", ".jpg", ".webp", ".gif", ".tif", ".tiff", ".bmp"}
TEXT_SUFFIXES = {".md", ".txt", ".srt", ".vtt"}
GROUPS = {"text": "Text", "ocr": "OCR text", "visual": "Figure / table", "scan": "Scanned page", "context": "Context"}
GRAPH = ".understand-anything/knowledge-graph.json"
CATALOG = "_kb_build/master_papers.md"
WIKI_LINK = re.compile(r"\[\[([\w.-]+)(?:\|([^\]\n]+))?\]\]")


def wiki_link(state, silent):
    match = WIKI_LINK.match(state.src, state.pos, state.posMax)
    if not match:
        return False
    if not silent:
        slug, label = match.groups()
        target = f"wiki/{slug}.md"
        linked = target in state.env["files"] and not state.linkLevel
        if linked:
            state.push("link_open", "a", 1).attrSet("href", "/source?" + urlencode({"file": target}))
        state.push("text", "", 0).content = label or slug
        if linked:
            state.push("link_close", "a", -1)
    state.pos = match.end()
    return True


MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable("table")
MARKDOWN.inline.ruler.before("link", "wiki_link", wiki_link)


def context_page(path, rel, record, files, raw=False):
    text = context_text(path)
    title = html.escape(record["title"])
    heading = f"<h1>{title}</h1>"
    body = f"<pre class='source'>{html.escape(text)}</pre>"
    switch = ""
    if path.suffix.lower() == ".md":
        fields = {"file": rel} if raw else {"file": rel, "view": "markdown"}
        label = "Read formatted note" if raw else "View Markdown source"
        switch = f'<a href="/source?{html.escape(urlencode(fields))}">{label}</a>'
        if not raw:
            text = bibliography.FRONT_MATTER.sub("", text, count=1).lstrip("\n")
            env = {"files": files}
            tokens = MARKDOWN.parse(text, env)
            if tokens and tokens[0].type == "heading_open" and tokens[0].tag == "h1":
                heading = ""
            body = MARKDOWN.renderer.render(tokens, MARKDOWN.options, env)
    return f'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<script src="/assets/theme.js"></script><link rel="stylesheet" href="/assets/theme.css">
<style>
body{{font:16px/1.7 Verdana,sans-serif;max-width:72ch;margin:2rem auto;padding:0 1rem;
background:var(--paper);color:var(--ink);overflow-wrap:anywhere}}
nav{{display:flex;flex-wrap:wrap;gap:.5rem 1.25rem;font-size:.875rem;border-bottom:1px solid var(--line);padding-bottom:.75rem}}
a{{color:var(--accent);text-underline-offset:.15em}}
h1,h2,h3,h4,h5,h6{{line-height:1.3;margin:1.5em 0 .5em}}
p,ul,ol,blockquote,pre,table{{margin:0 0 1em}}
blockquote{{border-inline-start:3px solid var(--line);padding-inline-start:1rem}}
img{{max-width:100%;height:auto}}
table{{display:block;overflow-x:auto;border-collapse:collapse}}
th,td{{border:1px solid var(--line);padding:.35rem .65rem;text-align:start}}
pre{{overflow:auto;background:var(--container);padding:1rem}} pre.source{{white-space:pre-wrap}}
</style><body><nav aria-label="Reading options"><a href="/">Paper Library</a>{switch}</nav>
<main><article>{heading}{body}</article></main></body></html>'''.encode()


def read_json(path, default):
    for _ in range(5):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except PermissionError:
            time.sleep(0.1)
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path, data):
    papers.atomic_write(path, json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))


def cached_path(path):
    return path if path.is_file() else SHARED_STORE / path.relative_to(STORE)


def overlay_manifest():
    manifest = read_json(cached_path(MANIFEST), {})
    return manifest if manifest.get("version") == VERSION else {}


def kind_of(path):
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    if suffix in IMAGE_SUFFIXES:
        return "image"
    if suffix in TEXT_SUFFIXES or (suffix == ".html" and "Review notes" in path.parts):
        return "context"
    return None


def sources():
    for directory, folders, filenames in os.walk(ROOT):
        parent = Path(directory)
        folders[:] = sorted(
            name for name in folders if not name.startswith((".", "_"))
            and name not in {"frontier-advisor", "EPUBs", "PDFs"}
            and not (parent.name == "Reading Copies" and "Library" not in name)
        )
        for name in sorted(filenames):
            path = parent / name
            if name.casefold() in {"skill.md", "agents.md", "claude.md"} or name.startswith(("~$", ".")):
                continue
            kind = kind_of(path)
            if kind and (parent.name != "Reading Copies" or kind != "pdf"):
                yield path.relative_to(ROOT).as_posix(), kind
    for rel in (GRAPH, CATALOG):
        if (ROOT / rel).is_file():
            yield rel, "context"


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.omit = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"style", "script", "head"} and self.omit is None:
            self.omit = tag

    def handle_endtag(self, tag):
        if tag == self.omit:
            self.omit = None

    def handle_data(self, data):
        if self.omit is None and data.strip():
            self.parts.append(data.strip())


def context_text(path):
    if path == ROOT / GRAPH:
        graph = read_json(path, {})
        nodes = {node["id"]: node for node in graph["nodes"]}
        links = defaultdict(list)
        for edge in graph["edges"]:
            other = nodes.get(edge["target"])
            if other and other["type"] in {"article", "topic"}:
                links[edge["source"]].append(f"{edge['type'].replace('_', ' ')} {other['name']}")
        sections = ["# Flow and exergaming knowledge graph"]
        for node in nodes.values():
            if node["type"] == "article":
                related = "; ".join(links[node["id"]])
                sections.append(f"## {node['name']}\n{node['summary']}\n{related}")
        return "\n\n".join(sections)
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    if path.suffix.lower() == ".html":
        parser = VisibleText()
        parser.feed(raw)
        return "\n".join(parser.parts)
    return raw


def context_title(path, content, fallback):
    heading = re.search(r"(?m)^#\s+(.+)$", content)
    if heading:
        return heading.group(1).strip()
    if path.suffix.lower() == ".html" and content.strip():
        heading_text = content.splitlines()[0].strip()
        if heading_text.casefold() != "review notes":
            return heading_text
        title = re.sub(r"--[0-9a-f]{8}$", "", fallback)
        return f"Review notes for {title}"
    return fallback.replace("-", " ")


def describe_pdf(path, reused, ocr, sha):
    import pymupdf

    fresh = papers.plan_content(path, ocr, sha) if not reused else None
    entries = []
    preserved_images = set(reused["image_pages"]) if reused else set()
    if fresh:
        chunks = fresh["chunks"]
        entries.extend(
            {"kind": "text" if i < fresh["native_text_chunks"] else "ocr", "page": page, "text": text}
            for i, (page, text) in enumerate(chunks)
        )
        entries.extend({"kind": "scan", "page": page, "text": ""} for page in fresh["image_pages"])
        preserved_images.update(fresh["image_pages"])
    with papers.open_pdf(path) as doc:
        page_count = len(doc)
        for page in doc:
            number = page.number + 1
            blocks = page.get_text("blocks", sort=True)
            captions = []
            for block in blocks:
                raw = block[4].strip()
                if block[6] == 0 and CAPTION.match(raw):
                    captions.append(" ".join(raw.split()))
            if number in preserved_images or not blocks:
                continue
            # A caption finds vector graphics and tables. Significant raster artwork can
            # also be found without a caption. Whole-page renders preserve axes and legends.
            page_area = abs(page.rect) or 1
            has_artwork = any(
                abs(pymupdf.Rect(image["bbox"]) & page.rect) / page_area >= 0.06
                for image in page.get_image_info()
            )
            if captions or has_artwork:
                label = " · ".join(captions)[:1000]
                entries.append({"kind": "visual", "page": number, "text": label})
                if label:
                    entries.append({"kind": "caption", "page": number, "text": label})
    details = fresh or reused or {}
    warnings = {"ocr": details.get("ocr_errors", {}), "text": details.get("text_extraction_errors", {})}
    return entries, page_count, warnings


def shard_path(key):
    return STORE / "shards" / f"{key}.npz"


def save_shard(path, entries, vectors, pages, warnings, title):
    data = io.BytesIO()
    meta = json.dumps({"entries": entries, "pages": pages, "warnings": warnings, "title": title}, ensure_ascii=False)
    np.savez_compressed(data, vectors=vectors, meta=np.frombuffer(meta.encode(), np.uint8))
    papers.atomic_write(path, data.getvalue())


def load_shard(path):
    with np.load(path, allow_pickle=False) as data:
        return json.loads(data["meta"].tobytes()), data["vectors"]


class Model:
    def __init__(self, device):
        self.device = device
        self.embedder = None

    def get(self, visual):
        if self.embedder is None:
            self.embedder = papers.Embedder(with_images=visual, device=self.device)
            if visual:
                self.embedder.model[0].processor.image_processor.max_soft_tokens = VERSION["visual_tokens"]
        return self.embedder


def embed_entries(path, kind, entries, model, title):
    from PIL import Image, ImageOps

    vectors = np.empty((len(entries), papers.EMBED_DIM), dtype=np.float32)
    visual = [i for i, item in enumerate(entries) if item["kind"] in {"visual", "scan"}]
    visual_ids = set(visual)
    words = [i for i in range(len(entries)) if i not in visual_ids]
    for start in range(0, len(words), 8):
        batch = words[start:start + 8]
        vectors[batch] = model.documents(title, [entries[i]["text"] for i in batch])
    if kind == "image" and visual:
        with Image.open(path) as photo:
            picture = ImageOps.exif_transpose(photo).convert("RGB")
            vectors[visual] = model.images([picture])
    elif visual:
        for start in range(0, len(visual), 2):
            batch = visual[start:start + 2]
            pictures = list(papers.render_pages(path, [entries[i]["page"] for i in batch]))
            vectors[batch] = model.images(pictures)
    return vectors


def index_context(device):
    with papers.LocalUpdateLock(LOCK):
        base_paths = papers.Paths(ROOT)
        base = papers.load_manifest(base_paths) or {}
        if base.get("fingerprint") != papers.fingerprint():
            base = {}
        ocr = papers.OCRCache(STORE / "ocr.json")
        previous = overlay_manifest().get("files", {})
        model = Model(device)
        records, problems, completed = {}, {}, {}
        jobs = sorted(sources(), key=lambda job: job[1] == "pdf")
        progress = {"state": "Indexing", "total": len(jobs), "done": 0, "file": "", "errors": 0}
        save_json(PROGRESS, progress)
        try:
            for i, (rel, kind) in enumerate(jobs, 1):
                progress.update(done=i - 1, file=rel, errors=len(problems))
                path = ROOT / rel
                try:
                    st = path.stat()
                    old = previous.get(rel, {})
                    stamp = [st.st_size, st.st_mtime_ns]
                    sha = old["sha"] if old.get("stamp") == stamp else papers.sha256_file(path)
                    reused = base.get("contents", {}).get(sha) if kind == "pdf" else None
                    reuse_id = base.get("fingerprint_id") if reused is not None else None
                    key = papers.fingerprint_id({**VERSION, "sha": sha, "kind": kind, "base": reuse_id})
                    number, title = papers.parse_name(rel)
                    shard = shard_path(key)
                    cached_shard = cached_path(shard)
                    if old.get("stamp") == stamp and old.get("key") == key and cached_shard.is_file():
                        records[rel] = old
                        continue
                    save_json(PROGRESS, progress)
                    if key not in completed:
                        if cached_shard.is_file():
                            meta, _ = load_shard(cached_shard)
                        else:
                            warnings = {}
                            if kind == "pdf":
                                try:
                                    entries, pages, warnings = describe_pdf(path, reused, ocr, sha)
                                except (OSError, ValueError, RuntimeError) as exc:
                                    problems[rel] = f"Cannot extract PDF: {exc}"
                                    continue
                            elif kind == "image":
                                entries, pages = [{"kind": "visual", "page": None, "text": title}], 0
                            else:
                                content = context_text(path)
                                title = context_title(path, content, title)
                                entries = [{"kind": "context", "page": None, "text": text}
                                           for text in papers.chunk_words(content) if text]
                                pages = 0
                            vectors = (embed_entries(path, kind, entries, model.get(visual=True), title)
                                       if entries else np.empty((0, papers.EMBED_DIM), np.float32))
                            save_shard(shard, entries, vectors, pages, warnings, title)
                            meta = {"pages": pages, "entries": entries, "warnings": warnings, "title": title}
                        completed[key] = {"pages": meta["pages"], "counts": dict(Counter(
                            item["kind"] for item in meta["entries"])), "warnings": meta["warnings"],
                                          "indexed_title": meta.get("title")}
                    records[rel] = {"stamp": stamp, "sha": sha, "key": key, "type": kind,
                                    "base": reuse_id, "number": number, **completed[key]}
                    records[rel]["title"] = completed[key]["indexed_title"] or title
                except OSError as exc:
                    problems[rel] = str(exc)
                if i % 25 == 0:
                    save_json(MANIFEST, {"version": VERSION, "updated": papers.now_iso(),
                                         "files": previous | records, "errors": problems})
                    print(f"Indexed {i}/{len(jobs)} files", flush=True)
            save_json(MANIFEST, {"version": VERSION, "updated": papers.now_iso(), "files": records, "errors": problems})
            save_json(PROGRESS, {**progress, "state": "Ready", "done": len(jobs), "file": "", "errors": len(problems)})
        except BaseException as exc:
            save_json(PROGRESS, {**progress, "state": "Paused", "message": str(exc)})
            raise


@lru_cache(maxsize=4096)
def source_hash(rel, size, mtime):
    return papers.sha256_file(ROOT / rel)


def overlay_matches(rel, record, stamp):
    recorded = record.get("stamp", ())
    if not recorded or recorded[0] != stamp[0]:
        return False
    if not cached_path(shard_path(record["key"])).is_file():
        return False
    try:
        return list(stamp) == recorded or source_hash(rel, *stamp) == record["sha"]
    except OSError:
        return False


def pdf_stamps():
    stamps = {}
    for rel, kind in sources():
        if kind == "pdf":
            try:
                stamp = file_stamp(ROOT / rel)
            except OSError:
                continue
            if stamp and stamp[0] > 0:
                stamps[rel] = stamp
    return stamps


def sync_new_pdfs(device, settle_seconds=COPY_SETTLE_SECONDS, stop=None, force=False):
    """Reconcile new or changed PDFs after observing a stable size and timestamp."""
    indexed = overlay_manifest().get("files", {})

    def pending_pdfs():
        return {rel: stamp for rel, stamp in pdf_stamps().items()
                if not overlay_matches(rel, indexed.get(rel, {}), stamp)}

    # Observe stability within this run so a new file does not wait another 12 hours.
    pending = pending_pdfs()
    for _ in range(COPY_SETTLE_CHECKS):
        if not pending:
            if not force:
                return
            break
        if stop is None:
            time.sleep(settle_seconds)
        elif stop.wait(settle_seconds):
            return
        current = pending_pdfs()
        if current == pending:
            break
        pending = current
    else:
        print("Some PDFs are still changing. The next scheduled run will check again.", flush=True)
        return
    print(f"Checking the index with {len(pending)} new or changed PDF files.", flush=True)
    try:
        index_context(device)
    except papers.LocalLockBusy:
        return
    refresh_citations_background()


def inventory():
    overlay = overlay_manifest()
    base = papers.load_manifest(papers.Paths(ROOT)) or {}
    if base.get("fingerprint") != papers.fingerprint():
        base = {}
    candidates = {}
    for rel, record in base.get("files", {}).items():
        if rel.startswith("Reading Copies/"):
            continue
        try:
            stat = (ROOT / rel).stat()
        except OSError:
            continue
        same_content = stat.st_size == record["size"]
        if same_content and stat.st_mtime_ns != record["mtime_ns"]:
            try:
                same_content = source_hash(rel, stat.st_size, stat.st_mtime_ns) == record["sha256"]
            except OSError:
                same_content = False
        if same_content:
            candidates[rel] = {**record, "type": "pdf", "sha": record["sha256"],
                               "pages": base["contents"][record["sha256"]]["pages"]}
    if overlay.get("version") == VERSION:
        for rel, record in overlay["files"].items():
            path = ROOT / rel
            try:
                stat = path.stat()
            except OSError:
                continue
            if overlay_matches(rel, record, (stat.st_size, stat.st_mtime_ns)):
                candidates[rel] = record
    return base, overlay, candidates


def list_documents(candidates):
    grouped = defaultdict(list)
    for rel, rec in candidates.items():
        grouped[(rec["type"], rec["sha"])].append(rel)
    result = []
    for files in grouped.values():
        files.sort(key=lambda rel: ("/" in rel, candidates[rel]["number"] or float("inf"), rel.casefold()))
        rel, *aliases = files
        rec = candidates[rel]
        result.append({key: rec[key] for key in ("number", "title", "type", "pages")}
                      | {"file": rel, "aliases": aliases, "revision": rec["sha"][:12]})
        if rec.get("pending"):
            result[-1]["pending"] = True
    return sorted(result, key=lambda rec: (rec["type"] != "pdf", rec["number"] or float("inf"),
                                           rec["title"].casefold()))


def with_citations(documents, citations=None):
    citations = citations if citations is not None else bibliography.read(cached_path(CITATIONS), {}).get("papers", {})
    enriched = []
    for doc in documents:
        citation = next((citations[rel] for rel in [doc["file"], *doc["aliases"]] if rel in citations), {})
        fields = {key: citation[key] for key in ("author", "year", "venue", "source", "held_version")
                  if citation.get(key)}
        enriched.append(doc | fields | {"title": citation.get("title") or doc["title"]})
    return enriched


@dataclass(frozen=True)
class Catalogue:
    base: dict
    overlay: dict
    candidates: dict
    browse_files: dict
    documents: list
    by_file: dict
    citations_updated: str | None
    revision: str
    search_revision: str
    search_signature: tuple
    pending: dict


def file_stamp(path):
    try:
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns
    except FileNotFoundError:
        return None


def build_catalogue(live=None):
    base, overlay, candidates = inventory()
    citation_path = cached_path(CITATIONS)
    citations = bibliography.read(citation_path, {})
    browse_files = dict(candidates)
    pending = {}
    if live is not None:
        indexed = overlay.get("files", {})
        for rel, stamp in live.items():
            if not overlay_matches(rel, indexed.get(rel, {}), stamp):
                pending[rel] = stamp
            if rel not in candidates:
                number, title = papers.parse_name(rel)
                browse_files[rel] = {"type": "pdf", "sha": papers.fingerprint_id({"file": rel, "stamp": stamp}),
                                     "stamp": stamp, "pages": None, "number": number, "title": title, "pending": True}
    documents = with_citations(list_documents(browse_files), citations.get("papers", {}))
    notes = {source: note for source, note, _ in bibliography.wiki_sources(ROOT) if note in browse_files}
    for doc in documents:
        if doc["type"] == "pdf":
            note = next((notes[rel] for rel in (doc["file"], *doc["aliases"]) if rel in notes), None)
            if note:
                doc["note"] = note
    signature = (base.get("fingerprint_id"),
                 tuple((rel, record["sha"], record.get("key")) for rel, record in candidates.items()))
    search_revision = papers.fingerprint_id({"index": signature, "citations": file_stamp(citation_path), "notes": notes})
    revision = papers.fingerprint_id({"search": search_revision, "pending": pending})
    return Catalogue(base, overlay, candidates, browse_files, documents, {row["file"]: row for row in documents},
                     citations.get("updated"), revision, search_revision, signature, pending)


GROUP_KINDS = {"text": {"ocr", "text"}, "visual": {"caption", "visual", "scan"}, "context": {"context"}}
GROUP_TYPES = {"text": "pdf", "visual": "image", "context": "context"}


def page_records(rows, params, revision, default_sort):
    field = params.get("sort", default_sort)
    order = params.get("order", "desc")
    page = int(params.get("page", "1"))
    if page < 1 or order not in {"asc", "desc"} or field not in {
            "number", "title", "author", "year", "venue", default_sort}:
        raise ValueError("Choose a valid page or sort order.")
    if field == "relevance":
        ordered = rows if order == "desc" else rows[::-1]
    else:
        def value(row):
            field_value = row.get(field) if field != "number" or row["type"] == "pdf" else None
            return field_value.casefold() if isinstance(field_value, str) else field_value

        known, unknown = [], []
        for row in rows:
            key = value(row)
            if key is None:
                unknown.append(row)
            else:
                known.append((key, row))
        known.sort(key=lambda item: item[0], reverse=order == "desc")
        ordered = [row for _, row in known] + unknown
    pages = max(1, (len(ordered) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    start = (page - 1) * PAGE_SIZE
    return {"rows": ordered[start:start + PAGE_SIZE], "total": len(ordered), "page": page,
            "pages": pages, "page_size": PAGE_SIZE, "revision": revision}


class Library:
    def __init__(self, device):
        self.model = Model(device)
        self.reading = ReadingCopies(ROOT, STORE / "reading-copies")
        self.signature = None
        self.lock = threading.Lock()
        self.catalogue_lock = threading.Lock()
        self.cached_catalogue = None
        self.cached_stamps = None
        self.catalogue_checked = 0
        self.live_checked = float("-inf")
        self.live_pdfs = None
        self.last_query = None
        self.ranked_revision = None
        self.ranked_groups = {}
        self.search_readiness = "starting"
        self.index_job_lock = threading.Lock()
        self.index_requested = threading.Event()
        self.index_running = False

    def catalogue(self):
        with self.catalogue_lock:
            stamps = tuple(file_stamp(path) for path in (
                papers.Paths(ROOT).manifest, cached_path(MANIFEST), cached_path(CITATIONS)))
            now = time.monotonic()
            changed = False
            if now - self.live_checked >= LIVE_SCAN_SECONDS:
                current = pdf_stamps()
                changed = current != self.live_pdfs
                self.live_pdfs, self.live_checked = current, now
            if changed or self.cached_stamps != stamps or now - self.catalogue_checked >= CATALOG_REFRESH_SECONDS:
                self.cached_catalogue = build_catalogue(self.live_pdfs)
                self.cached_stamps = stamps
                self.catalogue_checked = now
            return self.cached_catalogue

    def watch_pdfs(self, stop):
        attempted = {}
        last_attempt = float("-inf")
        while not stop.is_set():
            try:
                pending = self.catalogue().pending
                now = time.monotonic()
                due = (pending and self.search_readiness not in {"starting", "loading"}
                       and (pending != attempted or now - last_attempt >= 300))
                with self.index_job_lock:
                    manual = self.index_requested.is_set()
                    if manual or due:
                        self.index_running = True
                        self.index_requested.clear()
                if manual or due:
                    attempted, last_attempt = pending, now
                    try:
                        sync_new_pdfs(self.model.device, settle_seconds=LIVE_SETTLE_SECONDS, stop=stop, force=manual)
                    finally:
                        with self.index_job_lock:
                            self.index_running = False
            except (Exception, SystemExit) as exc:
                print(f"Live paper indexing: {exc}", file=sys.stderr, flush=True)
            self.index_requested.wait(LIVE_SCAN_SECONDS)

    def request_index(self):
        self.reading.retry()
        with self.index_job_lock:
            if self.index_running or self.index_requested.is_set():
                return False
            self.index_requested.set()
            return True

    def index_activity(self):
        with self.index_job_lock:
            if self.index_running:
                return "checking"
            return "queued" if self.index_requested.is_set() else "idle"

    def prepare_search(self, catalogue):
        if catalogue.search_signature != self.signature:
            self.load(catalogue.base, catalogue.candidates)
            self.signature = catalogue.search_signature
            self.last_query = None
            self.search_passages = None

    def warm_search(self):
        start = time.perf_counter()
        self.search_readiness = "loading"
        try:
            catalogue = self.catalogue()
            with self.lock:
                self.prepare_search(catalogue)
                assembled = time.perf_counter()
                if not self.entries:
                    self.search_readiness = "empty"
                    return
                if self.search_readiness != "ready":
                    self.model.get(visual=False).query("Search the paper library")
                    self.search_readiness = "ready"
                end = time.perf_counter()
            print(f"Search ready in {end - start:.1f}s (index {assembled - start:.1f}s, "
                  f"model and warmup {end - assembled:.1f}s).", flush=True)
        except (Exception, SystemExit) as exc:
            self.search_readiness = "unavailable"
            print(f"Search warmup: {exc}", file=sys.stderr, flush=True)

    def search(self, query, group, limit=None, catalogue=None):
        plan = search_syntax.parse_query(query)
        catalogue = catalogue if catalogue is not None else self.catalogue()
        with self.lock:
            self.prepare_search(catalogue)
            if not self.entries:
                return []
            if self.last_query != query:
                similarities = self.matrix @ self.query_vectors(plan.semantic_texts).T
                if plan.advanced and self.search_passages is None:
                    self.search_passages = search_syntax.indexed_passages(self.entries)
                passages, locations = self.search_passages if plan.advanced else (None, None)
                self.scores = plan.score(similarities, passages, locations)
                self.search_readiness = "ready"
                self.ranks = np.argsort(-self.scores, kind="stable")
                self.ranks = self.ranks[np.isfinite(self.scores[self.ranks])]
                self.last_query = query
                self.ranked_groups.clear()
            if self.ranked_revision != catalogue.search_revision:
                self.ranked_groups.clear()
                self.ranked_revision = catalogue.search_revision
            if group not in self.ranked_groups:
                self.ranked_groups[group] = self.rank_group(group, catalogue.by_file)
            hits = self.ranked_groups[group]
            return hits if limit is None else hits[:limit]

    @lru_cache(maxsize=12)
    def query_vectors(self, texts):
        return self.model.get(visual=False).queries(texts)

    @lru_cache(maxsize=64)
    def highlights(self, path, number, stamp, query, artwork, use_ocr=True):
        plan = search_syntax.parse_query(query)
        blocks, needs_ocr = preview_highlights.page_words(path, number, stamp, artwork, use_ocr)
        exact, candidates = preview_highlights.evidence(blocks, plan.highlight_terms)
        related = []
        if candidates:
            with self.lock:
                model = self.model.get(visual=False)
                vectors = model.documents("", [text for _, _, text in candidates])
                scores = vectors @ self.query_vectors(plan.semantic_texts).T
            related = preview_highlights.related_rectangles(blocks, candidates, scores)
        return {"marks": related + exact, "needs_ocr": needs_ocr and not use_ocr}

    def rank_group(self, group, documents):
        hits, seen = [], set()
        allowed = GROUP_KINDS.get(group)
        for index in self.ranks:
            record, entry = self.entries[index]
            kind = entry["kind"]
            if allowed is not None and kind not in allowed:
                continue
            displayed = "visual" if kind == "caption" else kind
            key = (record["file"], entry["page"], displayed if group == "all" else group)
            if key in seen:
                continue
            seen.add(key)
            hits.append(documents[record["file"]] | entry | {"kind": displayed, "label": GROUPS[displayed],
                                                              "score": round(float(self.scores[index]), 4)})
        return hits

    def load(self, base, candidates):
        entries, matrices = [], []
        base_path = papers.Paths(ROOT)
        for record in list_documents(candidates):
            rec = candidates[record["file"]]
            sha = rec["sha"]
            if sha in base.get("contents", {}) and rec["type"] == "pdf":
                path = base_path.shard(base["fingerprint_id"], sha)
                try:
                    vectors, pages, kinds, meta = papers.read_shard(path)
                except FileNotFoundError:
                    pass
                else:
                    matrices.append(vectors)
                    entries.extend((record, {"kind": ["text", "scan", "ocr"][int(kind)],
                                             "page": int(page), "text": text})
                                   for page, kind, text in zip(pages, kinds, meta["texts"], strict=True))
            if "key" in rec:
                meta, vectors = load_shard(cached_path(shard_path(rec["key"])))
                matrices.append(vectors)
                entries.extend((record, entry) for entry in meta["entries"])
        self.entries = entries
        self.matrix = np.vstack(matrices) if matrices else np.empty((0, papers.EMBED_DIM), np.float32)


def status(catalogue=None, include_documents=True):
    catalogue = catalogue if catalogue is not None else build_catalogue()
    base, overlay, candidates = catalogue.base, catalogue.overlay, catalogue.candidates
    docs = catalogue.documents
    counts = Counter(doc["type"] for doc in docs)
    progress = read_json(PROGRESS, {"state": "Index available" if base or overlay else "Build the index"})
    if progress["state"] == "Indexing":
        try:
            with papers.LocalUpdateLock(LOCK):
                progress = read_json(PROGRESS, progress)
                if progress["state"] == "Indexing":
                    progress["state"] = "Paused"
        except papers.LocalLockBusy:
            pass
    figures = sum(candidates.get(doc["file"], {}).get("counts", {}).get("visual", 0)
                  for doc in docs if doc["type"] == "pdf")
    scans = sum(len(meta["image_pages"]) for meta in base.get("contents", {}).values())
    scans += sum(candidates.get(doc["file"], {}).get("counts", {}).get("scan", 0) for doc in docs)
    report = {"citations_updated": catalogue.citations_updated, "counts": counts,
              "figures": figures, "scans": scans, "updated": overlay.get("updated"),
              "base_updated": base.get("updated"), "progress": progress, "revision": catalogue.revision,
              "search_revision": catalogue.search_revision, "pending_pdfs": len(catalogue.pending),
              "errors": overlay.get("errors", {}), "model": papers.MODEL_ID}
    if include_documents:
        report["documents"] = docs
    return report


def render_preview(path, page, thumbnail=False, reader=False):
    import pymupdf

    with papers.open_pdf(path) as doc:
        if not 1 <= page <= len(doc):
            raise ValueError("Page is out of range")
        sheet = doc[page - 1]
        if thumbnail or reader:
            scale = (min(4, 3200 / max(1, sheet.rect.width, sheet.rect.height)) if reader else
                     min(0.65, 180 / max(1, sheet.rect.width), 240 / max(1, sheet.rect.height)))
            pixels = sheet.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        else:
            pixels = sheet.get_pixmap(dpi=100, colorspace=pymupdf.csRGB, alpha=False)
        return pixels.tobytes("png")


@lru_cache(maxsize=256)
def render_thumbnail(path, stamp):
    return render_preview(path, 1, thumbnail=True)


def refresh_citations(force=False, retry_missing=False):
    with papers.LocalUpdateLock(CITATION_LOCK):
        if not CITATIONS.is_file():
            seed = bibliography.read(cached_path(CITATIONS), {})
            if seed:
                save_json(CITATIONS, seed)
        return bibliography.build(ROOT, CITATIONS, [rel for rel, kind in sources() if kind == "pdf"],
                                  force, retry_missing)


def refresh_citations_background():
    try:
        refresh_citations()
    except papers.LocalLockBusy:
        pass
    except (Exception, SystemExit) as exc:
        print(f"Citation refresh: {exc}", file=sys.stderr, flush=True)


def serve(library, port, open_browser):
    instance = papers.fingerprint_id({"root": str(ROOT.resolve())})
    reading = library.reading

    class Handler(BaseHTTPRequestHandler):
        def send_bytes(self, content, mime, code=200, cache="no-store"):
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(content)

        def send_json(self, data, code=200):
            self.send_bytes(json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8", code)

        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                self.send_error(403)
                return
            route = urlsplit(self.path)
            params = {key: values[0] for key, values in parse_qs(route.query).items()}
            try:
                self.dispatch(route.path, params)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except ValueError as exc:
                self.send_json({"error": str(exc)}, 400)
            except (Exception, SystemExit) as exc:
                print(f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                self.send_json({"error": str(exc)}, 500)

        def do_POST(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                self.send_error(403)
                return
            if self.path == "/api/index":
                if self.headers.get("Origin") != f"http://127.0.0.1:{self.server.server_port}":
                    self.send_json({"error": "Start indexing from the local Paper Library."}, 403)
                    return
                self.send_json({"queued": library.request_index()}, 202)
                return
            if self.path not in {"/api/import", "/api/import/latest", "/api/import/preview"}:
                self.send_error(404)
                return
            try:
                supplied = self.headers.get("Authorization", "")
                expected = f"Bearer {browser_import.token(PAIRING_STORE)}"
                if not supplied.isascii() or not hmac.compare_digest(supplied, expected):
                    self.send_json({"error": "Pair Tampermonkey on the Paper Library import page."}, 403)
                    return
                if self.path == "/api/import/latest":
                    if self.headers.get("Origin") != f"http://127.0.0.1:{self.server.server_port}":
                        self.send_error(403)
                        return
                    path = browser_import.latest_download()
                    with path.open("rb") as stream:
                        size = os.fstat(stream.fileno()).st_size
                        if size > browser_import.MAX_BYTES:
                            raise ValueError("Choose a PDF no larger than 256 MB.")
                        if stream.read(5) != b"%PDF-":
                            raise ValueError("The latest PDF is incomplete or unreadable. Choose a file below.")
                        stream.seek(0)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/pdf")
                        self.send_header("Content-Length", str(size))
                        self.send_header("X-Paper-Filename", quote(path.name))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        shutil.copyfileobj(stream, self.wfile)
                    return
                if self.headers.get_content_type() != "application/pdf" or self.headers.get("Transfer-Encoding"):
                    raise ValueError("Send the original PDF as application/pdf with a known size.")
                title = unquote(self.headers.get("X-Paper-Title", ""), errors="strict")
                original_name = unquote(self.headers.get("X-Paper-Filename", ""), errors="strict")
                self.connection.settimeout(60)
                preview = self.path == "/api/import/preview"
                receipt = browser_import.receive(ROOT, STORE, self.rfile, int(self.headers.get("Content-Length", "")),
                                                 title, original_name, preview=preview,
                                                 expected_hash=self.headers.get("X-Paper-Hash", ""))
                if preview:
                    self.send_json(receipt)
                    return
                if not receipt["duplicate"]:
                    with library.catalogue_lock:
                        library.live_checked = float("-inf")
                self.send_json(receipt, 200 if receipt["duplicate"] else 201)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except (ValueError, TimeoutError) as exc:
                self.send_json({"error": str(exc)}, 400)
            except papers.LocalLockBusy:
                self.send_json({"error": "Another import is in progress on this PC. Try again shortly."}, 409)
            except (Exception, SystemExit) as exc:
                print(f"PDF import: {exc}", file=sys.stderr, flush=True)
                self.send_json({"error": "The PDF could not be filed. Check the local library console."}, 500)

        def dispatch(self, route, params):
            if route == "/":
                self.send_bytes((HERE / "library.html").read_bytes(), "text/html; charset=utf-8")
            elif route == "/api/instance":
                self.send_json({"paper_library": instance})
            elif route == "/assets/google-sans.ttf":
                self.send_bytes((HERE / "assets" / "google-sans.ttf").read_bytes(), "font/ttf",
                                cache="private, max-age=86400")
            elif route in {"/assets/google-sans.woff2", "/assets/header-icons.woff2"}:
                self.send_bytes((HERE / "assets" / route.rsplit("/", 1)[1]).read_bytes(), "font/woff2",
                                cache="private, max-age=604800")
            elif route in {"/assets/theme.css", "/assets/theme.js", "/assets/import-pairing.js"}:
                name = route.rsplit("/", 1)[1]
                mime = "text/css" if name.endswith(".css") else "application/javascript"
                self.send_bytes((HERE / "assets" / name).read_bytes(), f"{mime}; charset=utf-8")
            elif route in {"/import", "/import/probe"}:
                if route == "/import":
                    page = (HERE / "browser-import.html").read_text(encoding="utf-8")
                    body = page.replace("{{PAIRING_CODE}}", html.escape(browser_import.token(PAIRING_STORE), quote=True)).encode()
                    frame_ancestors = "'none'"
                else:
                    body = b'<!doctype html><meta charset="utf-8"><title>Paper Library userscript check</title>'
                    frame_ancestors = "'self'"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Security-Policy",
                                 f"frame-ancestors {frame_ancestors}; default-src 'self'; frame-src 'self' blob:; style-src 'self' 'unsafe-inline'")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif route == "/import/paper-library.user.js":
                self.send_bytes((HERE / "paper-library.user.js").read_bytes(), "application/javascript; charset=utf-8")
            elif route == "/api/status":
                report = status(library.catalogue(), include_documents=params.get("summary") != "1")
                self.send_json(report | {"search_readiness": library.search_readiness,
                                         "index_activity": library.index_activity()})
            elif route == "/api/search-readiness":
                self.send_json({"state": library.search_readiness})
            elif route == "/api/catalog":
                group = params.get("group", "all")
                if group != "all" and group not in GROUP_TYPES:
                    raise ValueError("Choose a valid filter.")
                catalogue = library.catalogue()
                rows = catalogue.documents if group == "all" else [
                    row for row in catalogue.documents if row["type"] == GROUP_TYPES[group]]
                self.send_json(page_records(rows, params, catalogue.revision, "number"))
            elif route == "/api/search":
                query = params.get("q", "").strip()
                group = params.get("group", "all")
                if not query or len(query) > 1000 or group not in {"all", "text", "visual", "context"}:
                    raise ValueError("Enter a search of 1–1,000 characters and choose a valid filter.")
                catalogue = library.catalogue()
                if "page" in params:
                    rows = library.search(query, group, catalogue=catalogue)
                    self.send_json(page_records(rows, {"order": "desc", **params}, catalogue.search_revision, "relevance"))
                else:
                    self.send_json(library.search(query, group, PAGE_SIZE, catalogue))
            elif route in {"/source", "/preview", "/thumbnail", "/api/highlights", "/reading-copy"}:
                rel = params.get("file")
                candidates = library.catalogue().browse_files
                if rel not in candidates:
                    self.send_error(404)
                    return
                path = (ROOT / rel).resolve()
                if not path.is_relative_to(ROOT.resolve()):
                    self.send_error(403)
                    return
                record = candidates[rel]
                stamp = file_stamp(path)
                if stamp is None or (stamp != tuple(record.get("stamp", (record.get("size"), record.get("mtime_ns"))))
                                     and source_hash(rel, *stamp) != record["sha"]):
                    self.send_error(404)
                    return
                source_type = record["type"]
                if route == "/reading-copy":
                    if source_type != "pdf":
                        self.send_error(404)
                        return
                    sha = source_hash(rel, *stamp) if record.get("pending") else record["sha"]
                    copy = reading.find(sha)
                    if copy is not None:
                        self.send_file(copy, "application/pdf", f"{path.stem}.reading.pdf")
                        return
                    failed = reading.request(rel, sha)
                    title = html.escape(record["title"])
                    original = html.escape("/source?" + urlencode({"file": rel}))
                    refresh = '' if failed else '<meta http-equiv="refresh" content="8">'
                    message = ("The conversion failed. The library will retry in the background. Reload to check again."
                               if failed else "Your reading copy is being prepared. This tab will open it when it is ready.")
                    self.send_bytes(f'''<!doctype html><html lang="en"><meta charset="utf-8">{refresh}
<meta name="viewport" content="width=device-width,initial-scale=1"><title>ADHD Mode</title>
<script src="/assets/theme.js"></script><link rel="stylesheet" href="/assets/theme.css">
<body style="font:16px/1.65 Verdana,sans-serif;max-width:68ch;margin:2rem auto;padding:0 1rem;
background:var(--paper);color:var(--ink)"><main><h1>{title}</h1><p>{message}</p>
<a style="color:var(--accent)" href="{original}">Open original PDF</a></main></body></html>'''.encode(),
                                    "text/html; charset=utf-8")
                elif route == "/api/highlights":
                    query = params.get("q", "").strip()
                    if source_type != "pdf" or not 1 <= len(query) <= 1000:
                        raise ValueError("Choose a PDF page and enter a search of 1–1,000 characters.")
                    self.send_json(library.highlights(path, int(params.get("page", "1")), stamp, query,
                                                      params.get("kind") in {"visual", "scan", "ocr"},
                                                      use_ocr=params.get("stage") != "native"))
                elif route in {"/preview", "/thumbnail"} and source_type == "pdf":
                    thumbnail = route == "/thumbnail"
                    content = render_thumbnail(path, stamp) if thumbnail else render_preview(
                        path, int(params.get("page", "1")), reader=params.get("reader") == "1")
                    cache = "private, max-age=604800, immutable" if thumbnail and params.get("v") == record["sha"][:12] else "no-store"
                    self.send_bytes(content, "image/png", cache=cache)
                elif source_type == "context":
                    self.send_bytes(context_page(path, rel, record, candidates, raw=params.get("view") == "markdown"),
                                    "text/html; charset=utf-8")
                else:
                    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                    self.send_file(path, mime)
            else:
                self.send_error(404)

        def send_file(self, path, mime, filename=None):
            with path.open("rb") as stream:
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("X-Content-Type-Options", "nosniff")
                if filename:
                    self.send_header("Content-Disposition", "inline; filename*=UTF-8''" + quote(filename))
                    self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
                self.end_headers()
                shutil.copyfileobj(stream, self.wfile)

    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        if not open_browser or exc.errno not in {errno.EADDRINUSE, 10048}:
            raise
        connection = HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            connection.request("GET", "/api/instance")
            response = connection.getresponse()
            if response.status == 200 and json.loads(response.read(1024)).get("paper_library") == instance:
                webbrowser.open(f"http://127.0.0.1:{port}/")
                return
        except (OSError, ValueError, HTTPException):
            pass
        finally:
            connection.close()
        raise
    with server:
        stop = threading.Event()
        threading.Thread(target=library.warm_search, name="paper-search-warmup", daemon=True).start()
        threading.Thread(target=library.watch_pdfs, args=(stop,), name="live-paper-index", daemon=True).start()
        threading.Thread(target=reading.watch, args=(pdf_stamps, source_hash, LIVE_SETTLE_SECONDS, stop),
                         name="reading-copy-conversion", daemon=True).start()
        threading.Thread(target=refresh_citations_background, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Paper Library is open at {url}", flush=True)
        if open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("update")
    commands.add_parser("sync", help="check for new or changed PDFs and resume the index when files settle")
    metadata = commands.add_parser("metadata")
    metadata.add_argument("--refresh", action="store_true")
    metadata.add_argument("--missing", action="store_true")
    state = commands.add_parser("status")
    state.add_argument("--json", action="store_true")
    query = commands.add_parser("search")
    query.add_argument("query", nargs="*")
    query.add_argument("--group", choices=("all", "text", "visual", "context"), default="all")
    query.add_argument("--k", type=int, default=10)
    query.add_argument("--json", action="store_true")
    web = commands.add_parser("serve")
    web.add_argument("--port", type=int, default=browser_import.PORT)
    web.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "update":
        index_context(args.device)
        refresh_citations_background()
        ReadingCopies(ROOT, STORE / "reading-copies").watch(pdf_stamps, source_hash, LIVE_SETTLE_SECONDS)
    elif args.command == "sync":
        sync_new_pdfs(args.device)
        ReadingCopies(ROOT, STORE / "reading-copies").watch(pdf_stamps, source_hash, COPY_SETTLE_SECONDS)
    elif args.command == "metadata":
        print(f"Citations checked for {refresh_citations(args.refresh, args.missing)} PDF files.")
    elif args.command == "status":
        report = status()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(report["model"])
            print("Available:", ", ".join(f"{count} {kind}" for kind, count in report["counts"].items()) or "none")
            print("Progress:", json.dumps(report["progress"], ensure_ascii=False))
            for rel, error in report["errors"].items():
                print(f"{rel}: {error}")
    elif args.command == "serve":
        serve(Library(args.device), args.port, not args.no_browser)
    else:
        text = " ".join(args.query).strip() or input("Search papers: ").strip()
        if not text or args.k < 1:
            parser.error("search needs a query and at least one result")
        hits = Library(args.device).search(text, args.group, args.k)
        if args.json:
            print(json.dumps(hits, ensure_ascii=False, indent=2))
        else:
            for hit in hits:
                location = f"p. {hit['page']}" if hit["page"] else ""
                print(f"{hit['score']:.3f}  {hit['label']}  {hit['title']} {location}\n"
                      f"    {hit['file']}\n    {hit['text'][:300]}")
            if not hits:
                print("No results. Check index progress or try another filter.")
    return 0


if __name__ == "__main__":
    main()
