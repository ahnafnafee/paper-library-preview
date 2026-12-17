# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#     "torch==2.14.1",
#     "torchvision==0.29.1",
#     "transformers==5.19.0",
#     "sentence-transformers==6.1.0",
#     "pymupdf==1.28.2",
#     "pillow==12.3.0",
#     "numpy==2.5.3",
#     "markdown-it-py==4.2.0",
#     "rapidocr-onnxruntime==1.4.4",
#     "onnxruntime==1.30.0",
# ]
#
# [[tool.uv.index]]
# name = "pytorch-cu130"
# url = "https://download.pytorch.org/whl/cu130"
# explicit = true
#
# [tool.uv.sources]
# torch = { index = "pytorch-cu130" }
# torchvision = { index = "pytorch-cu130" }
# ///
"""Semantic search over the PDFs in the library folder with google/embeddinggemma-2.

Run from any working directory (uv builds the pinned environment outside OneDrive):

    uv run "<Papers>/_kb_build/embed_index/paper_index.py" update
    uv run "<Papers>/_kb_build/embed_index/paper_index.py" query "heart rate variability during cycling" --k 5
    uv run "<Papers>/_kb_build/embed_index/paper_index.py" status

The corpus is every PDF under the Papers folder (two levels above this script) except folders
whose names start with "_" or "." and the wiki and quality_reports folders. Each PDF is keyed
by the sha256 of its bytes, so `update` embeds only new or changed contents, re-keys renamed
files without embedding, and drops removed files. `--root DIR` points any command at another
corpus folder; its index then lives in DIR/_kb_build/embed_index/index/.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import math
import os
import re
import shutil
import errno
import socket
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import local

import numpy as np

MODEL_ID = "google/embeddinggemma-2"
MODEL_REVISION = "914f7f89142e33e77833254d9c9b90c3cef7303b"  # Hugging Face commit, 2026-10-06
EMBED_DIM = 768
INDEX_FORMAT = 2           # native text=0, page image=1, local OCR text=2
CHUNK_WORDS = 220          # words per text chunk; a chunk never spans two pages
CHUNK_OVERLAP = 40         # minimum words shared by neighboring chunks on one page
MAX_SEQ_TOKENS = 1536      # truncation bound; must exceed IMAGE_SOFT_TOKENS or page images lose tokens
MIN_PAGE_CHARS = 20        # less text than this is treated as no text
SCAN_MAX_CHARS = 150       # a page with less text than this and at least
SCAN_MIN_IMAGE = 0.8       # this image coverage is embedded as a page image
IMAGE_DPI = 150
IMAGE_SOFT_TOKENS = 1120   # vision token budget per page image (model allows 70 to 1120)
QUERY_PROMPT = "task: search result | query: "
DOC_PROMPT = "title: {title} | text: "
NEAR_DUP_COS = 0.97        # same page, different file, near-identical embedding: shown once
EXCLUDED_DIRS = {"_incoming", "_kb_build", "wiki", "quality_reports", ".understand-anything"}
BANNER = re.compile(r"(?im)^[ \t]*(brought to you by\b|downloaded (from|by|on)\b|this content downloaded\b).*$")
NUMBERED = re.compile(r"^(\d+)\.\s*(.+)$")
LOCK_STALE_SECONDS = 6 * 3600
HISTORY_KEEP = 200
PAGE_POLICY = "render-visible-low-text-v2-local-ocr-v1"
OCR_MODEL_HASHES = {
    "ch_PP-OCRv4_det_infer.onnx": "d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9",
    "ch_PP-OCRv4_rec_infer.onnx": "48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b",
    "ch_ppocr_mobile_v2.0_cls_infer.onnx": "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c",
}
OCR_SETTINGS = {"package": "rapidocr-onnxruntime==1.4.4", "runtime": "onnxruntime==1.30.0",
                "models": OCR_MODEL_HASHES, "dpi": IMAGE_DPI, "reading_order": "two-column-boxes-v1",
                "text_score": 0.5, "intra_op_threads": 2, "inter_op_threads": 1}

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ROOT = SCRIPT_DIR.parents[1]


def fingerprint() -> dict:
    """Everything that changes stored vectors. A different fingerprint means a full rebuild."""
    return {
        "model_id": MODEL_ID, "model_revision": MODEL_REVISION, "dim": EMBED_DIM,
        "index_format": INDEX_FORMAT, "chunk_words": CHUNK_WORDS, "chunk_overlap": CHUNK_OVERLAP,
        "max_seq_tokens": MAX_SEQ_TOKENS, "min_page_chars": MIN_PAGE_CHARS,
        "scan_max_chars": SCAN_MAX_CHARS, "scan_min_image": SCAN_MIN_IMAGE,
        "image_dpi": IMAGE_DPI, "image_soft_tokens": IMAGE_SOFT_TOKENS,
        "query_prompt": QUERY_PROMPT, "doc_prompt": DOC_PROMPT,
        "page_policy": PAGE_POLICY, "ocr": OCR_SETTINGS,
    }


def fingerprint_id(fp: dict) -> str:
    return hashlib.sha256(json.dumps(fp, sort_keys=True).encode()).hexdigest()[:12]


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


class Paths:
    def __init__(self, root: Path):
        self.root = root
        self.index = root / "_kb_build" / "embed_index" / "index"
        self.manifest = self.index / "manifest.json"
        self.lock = self.index / "update.lock"
        self.shards = self.index / "shards"

    def shard(self, fid: str, sha: str) -> Path:
        return self.shards / fid / f"{sha}.npz"


# ---------------------------------------------------------------- files and corpus scan

def excluded_dir(name: str) -> bool:
    return name in EXCLUDED_DIRS or name.startswith(("_", "."))


def discover(root: Path) -> tuple[list[str], Counter]:
    """Relative POSIX paths of in-scope PDFs, plus PDF counts per excluded top-level folder."""
    found, skipped = [], Counter()
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        keep = []
        for d in sorted(dirnames):
            if excluded_dir(d):
                if here == root:
                    skipped[d] = sum(1 for _, _, fs in os.walk(here / d) for f in fs if f.lower().endswith(".pdf"))
            else:
                keep.append(d)
        dirnames[:] = keep
        for f in sorted(filenames):
            if f.lower().endswith(".pdf") and not f.startswith(("~$", ".")):
                found.append((here / f).relative_to(root).as_posix())
    return found, skipped


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def scan(root: Path) -> tuple[dict, dict, Counter]:
    files, errors = {}, {}
    rels, skipped = discover(root)
    for rel in rels:
        p = root / rel
        try:
            st = p.stat()
            files[rel] = {"sha256": sha256_file(p), "size": st.st_size, "mtime_ns": st.st_mtime_ns}
        except OSError as e:
            errors[rel] = f"cannot read file: {e}"
    return files, errors, skipped


def parse_name(rel: str) -> tuple[int | None, str]:
    stem = Path(rel).stem
    m = NUMBERED.match(stem)
    number, title = (int(m.group(1)), m.group(2)) if m else (None, stem)
    return number, re.sub(r"\s+", " ", title.replace("_", " ")).strip()


def file_label(rel: str, number: int | None) -> str:
    return f"[{number}]" if number is not None else f"[{Path(rel).parent.as_posix()}]" if "/" in rel else "[-]"


# ---------------------------------------------------------------- PDF content

def open_pdf(path: Path):
    import pymupdf
    doc = pymupdf.open(path)
    if doc.is_encrypted and not doc.authenticate(""):
        doc.close()
        raise ValueError("needs a user password")
    return doc


def read_pages(path: Path) -> list[dict]:
    """Per page: 1-based number, cleaned text, and the fraction of the page covered by images."""
    import pymupdf
    flags = pymupdf.TEXTFLAGS_TEXT | pymupdf.TEXT_DEHYPHENATE
    doc = open_pdf(path)
    pages = []
    try:
        for i, page in enumerate(doc):
            extraction_error = None
            try:
                raw = page.get_text("text", flags=flags)
            except Exception as e:  # a broken stream must not silently lose the page
                raw = ""
                extraction_error = f"{type(e).__name__}: {e}"
            text = BANNER.sub(" ", unicodedata.normalize("NFKC", raw))
            text = re.sub(r"\s+", " ", text).strip()
            area = abs(page.rect) or 1.0
            covered = sum(abs(pymupdf.Rect(info["bbox"]) & page.rect) for info in page.get_image_info())
            # Partial-page figures, vector drawings, and annotations are visible even when
            # their text layer is short. A small render also distinguishes truly empty pages.
            visible = False
            if len(text) < MIN_PAGE_CHARS:
                pix = page.get_pixmap(matrix=pymupdf.Matrix(0.5, 0.5),
                                       colorspace=pymupdf.csGRAY, alpha=False)
                visible = bool(np.any(np.frombuffer(pix.samples, np.uint8) < 255))
            pages.append({"page": i + 1, "text": text, "img_frac": min(covered / area, 1.0),
                          "visible": visible, "extraction_error": extraction_error})
    finally:
        doc.close()
    return pages


def chunk_words(text: str) -> list[str]:
    words = text.split()
    if len(words) <= CHUNK_WORDS + CHUNK_OVERLAP:
        return [" ".join(words)]
    n = math.ceil((len(words) - CHUNK_OVERLAP) / (CHUNK_WORDS - CHUNK_OVERLAP))
    span = len(words) - CHUNK_WORDS
    starts = [round(i * span / (n - 1)) for i in range(n)]
    return [" ".join(words[s:s + CHUNK_WORDS]) for s in starts]


def ocr_reading_order(rows: list, width: int) -> tuple[str, int]:
    """Use column order when both sides contain many narrow text lines; otherwise use rows."""
    boxes = []
    for points, text, score in rows:
        if score < OCR_SETTINGS["text_score"]:
            continue
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        boxes.append((min(xs), min(ys), max(xs), max(ys), text))
    left = [b for b in boxes if b[2] <= width * 0.535 and b[2] - b[0] < width * 0.5]
    right = [b for b in boxes if b[0] >= width * 0.465 and b[2] - b[0] < width * 0.5]
    columns = 2 if len(left) >= 8 and len(right) >= 8 else 1
    if columns == 2:
        others = [b for b in boxes if b not in left and b not in right]
        first_y = min(b[1] for b in left + right)
        header = [b for b in others if b[3] <= first_y]
        tail = [b for b in others if b not in header]
        ordered = sorted(header, key=lambda b: (b[1], b[0]))
        ordered += sorted(left, key=lambda b: (b[1], b[0]))
        ordered += sorted(right, key=lambda b: (b[1], b[0]))
        ordered += sorted(tail, key=lambda b: (b[1], b[0]))
    else:
        ordered = sorted(boxes, key=lambda b: (b[1], b[0]))
    text = "\n".join(b[4] for b in ordered)
    text = re.sub(r"(?<=\w)-\n(?=\w)", "", text)
    text = BANNER.sub(" ", unicodedata.normalize("NFKC", text))
    return re.sub(r"\s+", " ", text).strip(), columns


class OCRCache:
    """Local, pinned OCR. Cached page text is derived data and never alters a PDF."""
    def __init__(self, path: Path | None):
        self.path, self.data, self.worker = path, {}, local()
        if path and path.exists():
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                if saved.get("settings") == OCR_SETTINGS:
                    self.data = saved["contents"]
            except (OSError, ValueError, KeyError):
                pass

    def engine(self):
        if not hasattr(self.worker, "engine"):
            import rapidocr_onnxruntime
            from rapidocr_onnxruntime import RapidOCR
            package = Path(rapidocr_onnxruntime.__file__).parent
            actual = {p.name: sha256_file(p) for p in package.rglob("*.onnx")}
            if actual != OCR_MODEL_HASHES:
                raise RuntimeError("bundled OCR model hashes differ from the pinned preprocessing policy")
            self.worker.engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1,
                                          text_score=OCR_SETTINGS["text_score"])
        return self.worker.engine

    def page(self, item):
        arr, number = item
        ts = time.perf_counter()
        try:
            result, _ = self.engine()(arr)
            text, columns = ocr_reading_order(result or [], arr.shape[1])
            return str(number), {"text": text, "columns": columns,
                                 "seconds": round(time.perf_counter() - ts, 2), "error": None}
        except Exception as e:
            return str(number), {"text": "", "columns": None,
                                 "seconds": round(time.perf_counter() - ts, 2),
                                 "error": f"{type(e).__name__}: {e}"}

    def pages(self, path: Path, sha: str, numbers: list[int]) -> dict:
        saved = self.data.setdefault(sha, {})
        missing = [n for n in numbers if str(n) not in saved or saved[str(n)].get("error")]
        if missing:
            print(f"  local OCR: {path.name}, {len(missing)} pages", flush=True)
            # PyMuPDF rendering stays on the calling thread. Worker threads run only
            # independent ONNX engines over rendered RGB arrays.
            images = []
            doc = open_pdf(path)
            try:
                import pymupdf
                for n in missing:
                    try:
                        pix = doc[n - 1].get_pixmap(dpi=IMAGE_DPI, colorspace=pymupdf.csRGB, alpha=False)
                        images.append((np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3), n))
                    except Exception as e:
                        saved[str(n)] = {"text": "", "columns": None, "seconds": 0,
                                         "error": f"cannot render: {type(e).__name__}: {e}"}
            finally:
                doc.close()
            with ThreadPoolExecutor(max_workers=4) as pool:
                for key, result in pool.map(self.page, images):
                    saved[key] = result
            if self.path:
                atomic_write(self.path, json.dumps({"settings": OCR_SETTINGS, "contents": self.data},
                             ensure_ascii=False).encode("utf-8"))
        return {n: saved[str(n)] for n in numbers}


def plan_content(path: Path, ocr: OCRCache | None = None, sha: str | None = None) -> dict:
    """Native/OCR text chunks plus page images; no original PDF is changed."""
    pages = read_pages(path)
    chunks, image_pages, blank_pages = [], [], []
    extraction_errors = {}
    for p in pages:
        n = len(p["text"])
        scanned = n < SCAN_MAX_CHARS and p["img_frac"] >= SCAN_MIN_IMAGE
        if scanned or (n < MIN_PAGE_CHARS and p["visible"]) or p["extraction_error"]:
            image_pages.append(p["page"])
        if n:
            chunks.extend((p["page"], c) for c in chunk_words(p["text"]))
        elif p["page"] not in image_pages:
            blank_pages.append(p["page"])
        if p["extraction_error"]:
            extraction_errors[str(p["page"])] = p["extraction_error"]
    ocr = ocr or OCRCache(None)
    native_text_chunks = len(chunks)
    ocr_results = ocr.pages(path, sha or sha256_file(path), image_pages) if image_pages else {}
    ocr_pages, ocr_errors, ocr_no_text = [], {}, []
    for number, rec in ocr_results.items():
        if len(rec["text"]) >= MIN_PAGE_CHARS:
            ocr_pages.append(number)
            chunks.extend((number, c) for c in chunk_words(rec["text"]))
        elif rec["error"]:
            ocr_errors[str(number)] = rec["error"]
        else:
            ocr_no_text.append(number)
    return {"n_pages": len(pages), "chunks": chunks, "image_pages": image_pages,
            "blank_pages": blank_pages, "ocr_pages": ocr_pages, "ocr_errors": ocr_errors,
            "native_text_chunks": native_text_chunks,
            "ocr_no_text_pages": ocr_no_text, "text_extraction_errors": extraction_errors}


def render_pages(path: Path, numbers: list[int]):
    import pymupdf
    from PIL import Image
    doc = open_pdf(path)
    try:
        for n in numbers:
            pix = doc[n - 1].get_pixmap(dpi=IMAGE_DPI, colorspace=pymupdf.csRGB, alpha=False)
            yield Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    finally:
        doc.close()


# ---------------------------------------------------------------- model

def l2norm(x: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=np.float32)
    return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-12)


class Embedder:
    def __init__(self, with_images: bool, device: str = "auto"):
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
        os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
        import torch
        import transformers
        from sentence_transformers import SentenceTransformer
        transformers.utils.logging.set_verbosity_error()
        transformers.utils.logging.disable_progress_bar()
        self.device = ("cuda" if torch.cuda.is_available() else "cpu") if device == "auto" else device
        bf16 = self.device == "cuda" and torch.cuda.is_bf16_supported()
        self.compute = f"{self.device} {'bfloat16' if bf16 else 'float32'}"  # never float16 (model card)
        kwargs = {
            "revision": MODEL_REVISION,
            "device": self.device,
            "model_kwargs": {"dtype": torch.bfloat16 if bf16 else torch.float32},
            # Load only the encoders in use; the text path is identical either way.
            "config_kwargs": {"audio_config": None} if with_images else {"vision_config": None, "audio_config": None},
        }
        try:
            self.model = SentenceTransformer(MODEL_ID, local_files_only=True, **kwargs)
        except Exception:  # first run on this machine: download the pinned snapshot
            self.model = SentenceTransformer(MODEL_ID, **kwargs)
        self.model.max_seq_length = MAX_SEQ_TOKENS
        if with_images:
            self.model[0].processor.image_processor.max_soft_tokens = IMAGE_SOFT_TOKENS
        card = self.model.prompts.get("SearchQuery")
        if card != QUERY_PROMPT:
            print(f"warning: model card query prompt {card!r} differs from {QUERY_PROMPT!r}", file=sys.stderr)

    def _encode(self, items, batch_size: int) -> np.ndarray:
        if not items:
            return np.zeros((0, EMBED_DIM), np.float32)
        out = self.model.encode(items, batch_size=batch_size, convert_to_numpy=True,
                                normalize_embeddings=True, show_progress_bar=False)
        return l2norm(out)

    def documents(self, title: str, texts: list[str]) -> np.ndarray:
        prefix = DOC_PROMPT.format(title=title)
        return self._encode([prefix + t for t in texts], batch_size=32)

    def images(self, images: list) -> np.ndarray:
        return self._encode(images, batch_size=4)

    def query(self, text: str) -> np.ndarray:
        return self._encode([QUERY_PROMPT + text], batch_size=1)[0]

    def queries(self, texts: tuple[str, ...]) -> np.ndarray:
        return self._encode([QUERY_PROMPT + text for text in texts], batch_size=16)


# ---------------------------------------------------------------- storage

def atomic_write(path: Path, data: bytes) -> None:
    """Write to a temp file, then replace; retries ride out readers and OneDrive holding the file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    for _ in range(60):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.25)
    os.replace(tmp, path)


def write_shard(path: Path, sha: str, emb: np.ndarray, pages: list[int], kinds: list[int],
                texts: list[str], content: dict) -> None:
    meta = {"fingerprint": fingerprint(), "sha256": sha, "texts": texts, "content": content}
    buf = io.BytesIO()
    np.savez_compressed(
        buf,
        emb=emb.astype(np.float32),
        page=np.asarray(pages, dtype=np.int32),
        kind=np.asarray(kinds, dtype=np.uint8),
        meta=np.frombuffer(json.dumps(meta, ensure_ascii=False).encode("utf-8"), dtype=np.uint8),
    )
    atomic_write(path, buf.getvalue())


def read_shard(path: Path) -> tuple[np.ndarray, np.ndarray, np.ndarray, dict]:
    with np.load(path, allow_pickle=False) as z:
        meta = json.loads(z["meta"].tobytes().decode("utf-8"))
        return z["emb"], z["page"], z["kind"], meta


def load_manifest(paths: Paths) -> dict | None:
    for _ in range(40):
        try:
            return json.loads(paths.manifest.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (PermissionError, json.JSONDecodeError):
            time.sleep(0.25)
    raise SystemExit(f"cannot read {paths.manifest}: locked or corrupt")


def pid_alive(pid: int) -> bool:
    if os.name == "nt":  # os.kill(pid, 0) would terminate the process on Windows
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return k32.GetLastError() == 5  # access denied: the process exists
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
        k32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class LocalLockBusy(Exception):
    pass


class LocalUpdateLock:
    """An OS lock on a local file, released automatically when a process exits."""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.handle.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise LocalLockBusy(f"Another local operation is using {self.path.name}.") from exc
            raise
        return self

    def __exit__(self, *exc):
        self.handle.close()


class UpdateLock:
    """Exclusive lock file held for the whole update; a dead holder's lock is reclaimed."""

    def __init__(self, path: Path):
        self.path = path

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                holder = self._holder()
                if attempt == 0 and self._stale(holder):
                    print(f"note: removing stale lock {self.path} ({holder})")
                    self.path.unlink(missing_ok=True)
                    continue
                raise SystemExit(f"update: another update holds {self.path} ({holder}). "
                                 "If no update is running, delete that file and retry.")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"pid": os.getpid(), "host": socket.gethostname(), "started": now_iso(),
                           "epoch": time.time()}, f)
            return self
        raise SystemExit(f"update: cannot take {self.path}")

    def _holder(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _stale(self, holder: dict) -> bool:
        try:
            age = time.time() - (holder.get("epoch") or self.path.stat().st_mtime)
        except OSError:
            return True
        if not holder:
            return age > 60
        if age > LOCK_STALE_SECONDS:
            return True
        return holder.get("host") == socket.gethostname() and not pid_alive(int(holder.get("pid", -1)))

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)
        return False


def collect_garbage(paths: Paths, fid: str, keep: set[str]) -> int:
    removed = 0
    if paths.shards.exists():
        for d in paths.shards.iterdir():
            if d.is_dir() and d.name != fid:
                shutil.rmtree(d, ignore_errors=True)
        live = paths.shards / fid
        if live.exists():
            for f in live.iterdir():
                stale = f.name.endswith(".tmp") or (f.suffix == ".npz" and f.stem not in keep)
                if stale:
                    try:
                        f.unlink()
                        removed += f.suffix == ".npz"
                    except OSError:  # a concurrent query holds it; the next update retries
                        pass
    for f in paths.index.glob("*.tmp"):
        try:
            f.unlink()
        except OSError:
            pass
    return removed


# ---------------------------------------------------------------- update

def classify_changes(old_files: dict, scanned: dict) -> dict:
    added = [r for r in scanned if r not in old_files]
    changed = [r for r in scanned if r in old_files and old_files[r]["sha256"] != scanned[r]["sha256"]]
    unchanged = [r for r in scanned if r in old_files and old_files[r]["sha256"] == scanned[r]["sha256"]]
    gone = [r for r in old_files if r not in scanned]
    gone_by_sha = defaultdict(list)
    for r in gone:
        gone_by_sha[old_files[r]["sha256"]].append(r)
    renamed = []
    for r in list(added):
        src = gone_by_sha.get(scanned[r]["sha256"])
        if src:
            old = src.pop(0)
            renamed.append([old, r])
            added.remove(r)
            gone.remove(old)
    return {"added": sorted(added), "changed": sorted(changed), "removed": sorted(gone),
            "renamed": sorted(renamed), "unchanged": sorted(unchanged)}


def cmd_update(args) -> int:
    t0 = time.time()
    paths = Paths(args.root)
    fp, fid = fingerprint(), fingerprint_id(fingerprint())
    with UpdateLock(paths.lock):
        old = load_manifest(paths)
        if old and old.get("fingerprint") != fp and not args.rebuild:
            was = old.get("fingerprint", {})
            raise SystemExit(
                "update: the index was built with "
                f"{was.get('model_id')}@{was.get('model_revision')} (index format {was.get('index_format')}), "
                f"but this script pins {MODEL_ID}@{MODEL_REVISION} (index format {INDEX_FORMAT}) or other "
                "embedding settings. Vectors from different versions are never mixed: run `update --rebuild`.")
        reuse = bool(old) and old.get("fingerprint") == fp and not args.rebuild
        old_files = old.get("files", {}) if old else {}
        old_contents = old.get("contents", {}) if reuse else {}

        scanned, unindexed, _ = scan(paths.root)
        t_scan = time.time() - t0
        changes = classify_changes(old_files, scanned)

        first_path = {}
        for rel in sorted(scanned, key=lambda r: (parse_name(r)[0] is None, parse_name(r)[0] or 0, r)):
            first_path.setdefault(scanned[rel]["sha256"], rel)
        contents = {sha: old_contents[sha] for sha in first_path if sha in old_contents}
        todo = [sha for sha in first_path if sha not in contents]

        # Resume: complete shards written by an interrupted update are valid as they are.
        resumed = 0
        if not args.rebuild:
            for sha in list(todo):
                path = paths.shard(fid, sha)
                if path.exists():
                    try:
                        _, _, _, meta = read_shard(path)
                        if meta.get("fingerprint") == fp and meta.get("sha256") == sha:
                            contents[sha] = meta["content"]
                            todo.remove(sha)
                            resumed += 1
                    except Exception:
                        pass

        t1 = time.time()
        plans = {}
        ocr = OCRCache(paths.index / "ocr_cache.json")
        for sha in todo:
            rel = first_path[sha]
            try:
                plan = plan_content(paths.root / rel, ocr, sha)
            except Exception as e:
                unindexed[rel] = f"cannot parse PDF: {type(e).__name__}: {e}"
                continue
            if not plan["chunks"] and not plan["image_pages"]:
                unindexed[rel] = f"no extractable text or page images ({plan['n_pages']} pages)"
                continue
            plans[sha] = plan
        t_extract = time.time() - t1

        t2 = time.time()
        embedder = None
        if plans:
            embedder = Embedder(with_images=any(p["image_pages"] for p in plans.values()))
        t_load = time.time() - t2

        t3 = time.time()
        n_chunks = n_images = 0
        for i, (sha, plan) in enumerate(plans.items(), 1):
            rel = first_path[sha]
            _, title = parse_name(rel)
            ts = time.time()
            texts = [c for _, c in plan["chunks"]]
            emb_text = embedder.documents(title, texts)
            emb_img = (embedder.images(list(render_pages(paths.root / rel, plan["image_pages"])))
                       if plan["image_pages"] else np.zeros((0, EMBED_DIM), np.float32))
            pages = [p for p, _ in plan["chunks"]] + plan["image_pages"]
            kinds = ([0] * plan["native_text_chunks"] + [2] * (len(texts) - plan["native_text_chunks"])
                     + [1] * len(plan["image_pages"]))
            content = {
                "pages": plan["n_pages"],
                "text_chunks": len(texts),
                "ocr_text_chunks": len(texts) - plan["native_text_chunks"],
                "image_pages": plan["image_pages"],
                "blank_pages": plan["blank_pages"],
                "ocr_pages": plan["ocr_pages"], "ocr_errors": plan["ocr_errors"],
                "ocr_no_text_pages": plan["ocr_no_text_pages"],
                "text_extraction_errors": plan["text_extraction_errors"],
                "title_embedded": title,
                "embedded_at": now_iso(),
                "embed_seconds": 0.0,
                "compute": embedder.compute,
            }
            content["embed_seconds"] = round(time.time() - ts, 2)
            write_shard(paths.shard(fid, sha), sha, np.vstack([emb_text, emb_img]), pages, kinds,
                        texts + [""] * len(plan["image_pages"]), content)
            contents[sha] = content
            n_chunks += len(texts)
            n_images += len(plan["image_pages"])
            print(f"  embedded {i}/{len(plans)}: {rel} ({len(texts)} chunks"
                  f"{f', {len(plan['image_pages'])} page images' if plan['image_pages'] else ''}, "
                  f"{content['embed_seconds']} s)", flush=True)
        t_embed = time.time() - t3

        files = {}
        for rel, rec in sorted(scanned.items()):
            if rec["sha256"] in contents:
                number, title = parse_name(rel)
                files[rel] = {**rec, "number": number, "title": title}
            else:
                unindexed.setdefault(rel, "not embedded")
        record = {
            "time": now_iso(), "root": str(paths.root), "rebuild": bool(args.rebuild or not reuse),
            **{k: changes[k] for k in ("added", "changed", "removed", "renamed")},
            "unchanged": len(changes["unchanged"]),
            "contents_embedded": len(plans), "contents_resumed": resumed,
            "text_chunks_embedded": n_chunks, "page_images_embedded": n_images,
            "not_indexed": dict(sorted(unindexed.items())),
            "compute": embedder.compute if embedder else None,
            "seconds": {"scan": round(t_scan, 1), "extract": round(t_extract, 1),
                        "load_model": round(t_load, 1), "embed": round(t_embed, 1),
                        "total": round(time.time() - t0, 1)},
        }
        history = (old.get("history", []) if old else []) + [record]
        manifest = {
            "index_format": INDEX_FORMAT,
            "fingerprint": fp,
            "fingerprint_id": fid,
            "created": old.get("created") if reuse else now_iso(),
            "updated": now_iso(),
            "files": files,
            "contents": {sha: contents[sha] for sha in sorted({f["sha256"] for f in files.values()})},
            "not_indexed": dict(sorted(unindexed.items())),
            "history": history[-HISTORY_KEEP:],
        }
        atomic_write(paths.manifest, json.dumps(manifest, indent=1, ensure_ascii=False).encode("utf-8"))
        dropped = collect_garbage(paths, fid, set(manifest["contents"]))
        record["seconds"]["total"] = round(time.time() - t0, 1)

    print(f"update: {paths.root}")
    print(f"  added {len(changes['added'])}, changed {len(changes['changed'])}, removed "
          f"{len(changes['removed'])}, renamed {len(changes['renamed'])}, unchanged {len(changes['unchanged'])}")
    for key in ("added", "changed", "removed"):
        for rel in changes[key]:
            print(f"    {key}: {rel}")
    for src, dst in changes["renamed"]:
        print(f"    renamed: {src} -> {dst}")
    print(f"  embedded {len(plans)} new contents ({n_chunks} text chunks, {n_images} page images); "
          f"resumed {resumed}; dropped {dropped} unused shards")
    print(f"  index: {len(files)} files, {len(manifest['contents'])} distinct contents; "
          f"not indexed: {len(unindexed)}")
    for rel, why in sorted(unindexed.items()):
        print(f"    not indexed: {rel}: {why}")
    s = record["seconds"]
    print(f"  time: {s['total']} s (scan {s['scan']}, extract {s['extract']}, model {s['load_model']}, "
          f"embed {s['embed']}){'; ' + embedder.compute if embedder else ''}")
    return 0


# ---------------------------------------------------------------- query

class Index:
    def __init__(self, manifest: dict, emb, page, kind, owner, texts):
        self.manifest, self.emb, self.page, self.kind, self.owner, self.texts = manifest, emb, page, kind, owner, texts
        self.files_by_sha = defaultdict(list)
        for rel, rec in manifest["files"].items():
            self.files_by_sha[rec["sha256"]].append(rel)
        for sha in self.files_by_sha:
            self.files_by_sha[sha].sort(key=lambda r: (manifest["files"][r]["number"] is None,
                                                       manifest["files"][r]["number"] or 0, r))


def require_current(manifest: dict | None, paths: Paths) -> dict:
    if manifest is None:
        raise SystemExit(f"no index at {paths.index}; run `update` first")
    if manifest.get("fingerprint") != fingerprint():
        was = manifest.get("fingerprint", {})
        raise SystemExit(f"the index was built with {was.get('model_id')}@{was.get('model_revision')} "
                         f"(format {was.get('index_format')}); this script pins {MODEL_ID}@{MODEL_REVISION} "
                         f"(format {INDEX_FORMAT}) or other settings. Run `update --rebuild`.")
    return manifest


def load_index(paths: Paths) -> Index:
    for attempt in range(3):  # an update running alongside may replace the manifest mid-read
        manifest = require_current(load_manifest(paths), paths)
        fid = manifest["fingerprint_id"]
        try:
            embs, pages, kinds, owners, texts = [], [], [], [], []
            for sha in manifest["contents"]:
                emb, page, kind, meta = read_shard(paths.shard(fid, sha))
                embs.append(emb)
                pages.append(page)
                kinds.append(kind)
                owners.extend([sha] * len(page))
                texts.extend(meta["texts"])
            break
        except FileNotFoundError:
            if attempt == 2:
                raise
            time.sleep(1.0)
    if not embs:
        raise SystemExit("the index is empty")
    return Index(manifest, np.vstack(embs), np.concatenate(pages), np.concatenate(kinds), owners, texts)


def search(index: Index, qvec: np.ndarray, k: int, per_paper: int) -> list[dict]:
    scores = index.emb @ qvec
    order = np.argsort(-scores)
    files = index.manifest["files"]
    chosen, seen, per_sha = [], set(), Counter()
    for i in order:
        sha, page = index.owner[i], int(index.page[i])
        if (sha, page) in seen:
            continue
        seen.add((sha, page))
        twin = next((h for h in chosen if h["page"] == page and h["_sha"] != sha
                     and float(index.emb[i] @ index.emb[h["_i"]]) >= NEAR_DUP_COS), None)
        if twin is not None:
            twin["near_duplicate_files"].extend(index.files_by_sha[sha])
            continue
        if per_sha[sha] >= per_paper:
            continue
        per_sha[sha] += 1
        rels = index.files_by_sha[sha]
        rec = files[rels[0]]
        text = index.texts[i]
        snippet = (text[:300] + ("..." if len(text) > 300 else "")) if index.kind[i] != 1 else \
            "[page matched as an image; any extracted OCR is indexed separately]"
        chosen.append({
            "rank": len(chosen) + 1, "score": round(float(scores[i]), 4), "number": rec["number"],
            "title": rec["title"], "file": rels[0], "page": page,
            "kind": {0: "text", 1: "page_image", 2: "ocr_text"}[int(index.kind[i])], "snippet": snippet,
            "identical_files": rels[1:], "near_duplicate_files": [], "_sha": sha, "_i": int(i),
        })
        if len(chosen) == k:
            break
    for h in chosen:
        h.pop("_sha"), h.pop("_i")
    return chosen


def cmd_query(args) -> int:
    paths = Paths(args.root)
    text = " ".join(args.text).strip()
    if not text:
        raise SystemExit("query: empty query")
    if args.k < 1 or args.per_paper < 1:
        raise SystemExit("query: --k and --per-paper must be at least 1")
    index = load_index(paths)
    qvec = Embedder(with_images=False).query(text)
    hits = search(index, qvec, args.k, args.per_paper)
    if args.json:
        print(json.dumps({"query": text, "k": args.k, "model": MODEL_ID, "revision": MODEL_REVISION,
                          "files": len(index.manifest["files"]), "results": hits}, indent=1, ensure_ascii=False))
        return 0
    print(f'query: "{text}"  ({len(index.manifest["files"])} files, {len(index.owner)} vectors, '
          f"{MODEL_ID}@{MODEL_REVISION[:7]})")
    for h in hits:
        print(f"{h['rank']:>2}. {h['score']:.3f}  {file_label(h['file'], h['number'])} {h['title']}  p. {h['page']}")
        print(f"       file: {h['file']}")
        for rel in h["identical_files"]:
            print(f"       identical file: {rel}")
        for rel in h["near_duplicate_files"]:
            print(f"       same page content also in: {rel}")
        print(f"       {h['snippet']}")
    return 0


# ---------------------------------------------------------------- status

def cmd_status(args) -> int:
    paths = Paths(args.root)
    manifest = load_manifest(paths)
    scanned, read_errors, skipped = scan(paths.root)
    if manifest is None:
        unindexed = {r: "index not built; run `update`" for r in scanned}
        unindexed.update(read_errors)
        report = {"index": str(paths.index), "built": False, "pdfs_on_disk": len(unindexed),
                  "not_indexed": unindexed}
        if args.json:
            print(json.dumps(report, indent=1, ensure_ascii=False))
        else:
            print(f"no index at {paths.index} ({len(unindexed)} PDFs on disk); run `update`")
            for rel, why in sorted(unindexed.items()):
                print(f"NOT INDEXED: {rel}: {why}")
        return 1
    files, contents = manifest["files"], manifest["contents"]
    stale = classify_changes(files, scanned)
    known_unindexed = manifest.get("not_indexed", {})
    unindexed = {}
    for rel in stale["added"]:
        unindexed[rel] = known_unindexed.get(rel, "new since the last update; run `update`")
    for rel in stale["changed"]:
        unindexed[rel] = "changed since the last update; run `update`"
    for rel, why in read_errors.items():
        unindexed[rel] = why
    removed = stale["removed"]
    dup_groups = defaultdict(list)
    for rel, rec in files.items():
        dup_groups[rec["sha256"]].append(rel)
    dups = [sorted(v) for v in dup_groups.values() if len(v) > 1]
    scanned_pages = {rel: len(contents[rec["sha256"]]["image_pages"]) for rel, rec in files.items()
                     if contents[rec["sha256"]]["image_pages"]}
    page_notes = {}
    for rel, rec in files.items():
        content = contents[rec["sha256"]]
        notes = {k: content.get(k, [] if k.endswith("pages") else {}) for k in
                 ("blank_pages", "ocr_pages", "ocr_errors", "ocr_no_text_pages", "text_extraction_errors")}
        if any(notes.values()):
            page_notes[rel] = notes
    fp = manifest["fingerprint"]
    last = manifest["history"][-1] if manifest.get("history") else {}
    by_folder = Counter(Path(r).parent.as_posix() if "/" in r else "top level" for r in files)
    report = {
        "index": str(paths.index),
        "model": fp["model_id"], "revision": fp["model_revision"], "dim": fp["dim"],
        "current_script": fp == fingerprint(),
        "files_indexed": len(files), "by_folder": dict(by_folder), "distinct_contents": len(contents),
        "text_chunks": sum(c["text_chunks"] for c in contents.values()),
        "ocr_text_chunks": sum(c.get("ocr_text_chunks", 0) for c in contents.values()),
        "page_images": sum(len(c["image_pages"]) for c in contents.values()),
        "pages": sum(c["pages"] for c in contents.values()),
        "last_update": manifest["updated"],
        "last_update_counts": {k: (len(last[k]) if isinstance(last.get(k), list) else last.get(k))
                               for k in ("added", "changed", "removed", "renamed", "unchanged")},
        "compute": last.get("compute"),
        "identical_files": dups,
        "scanned_pages_embedded_as_images": scanned_pages,
        "page_coverage_notes": page_notes,
        "pages_not_embedded": {r: {"pages": n["blank_pages"],
                                  "reason": "no text and no visible ink in grayscale render"}
                               for r, n in page_notes.items() if n["blank_pages"]},
        "not_indexed": dict(sorted(unindexed.items())),
        "removed_since_update": removed,
        "renamed_since_update": stale["renamed"],
        "excluded_folders_pdf_counts": dict(skipped),
    }
    report["up_to_date"] = not (unindexed or removed or stale["renamed"]) and report["current_script"]
    if args.json:
        print(json.dumps(report, indent=1, ensure_ascii=False))
        return 0
    print(f"index: {report['index']}")
    print(f"model: {report['model']}@{report['revision']} ({report['dim']}-d, cosine)"
          f"{'' if report['current_script'] else '  OUTDATED: run update --rebuild'}")
    folders = ", ".join(f"{n} {f}" for f, n in sorted(by_folder.items()))
    print(f"files indexed: {len(files)} ({folders}); {len(contents)} distinct contents; "
          f"{report['pages']} pages")
    print(f"vectors: {report['text_chunks']} text chunks + {report['page_images']} page images")
    c = report["last_update_counts"]
    print(f"last update: {report['last_update']} (added {c['added']}, changed {c['changed']}, removed "
          f"{c['removed']}, renamed {c['renamed']}; {report['compute']})")
    for group in dups:
        print(f"identical files (indexed once): {' = '.join(group)}")
    for rel, n in sorted(scanned_pages.items()):
        print(f"low-text or visual pages embedded as images: {n}: {rel}")
    for rel, notes in sorted(page_notes.items()):
        if notes["ocr_pages"]:
            print(f"local OCR text indexed on pages {notes['ocr_pages']}: {rel}")
        if notes["blank_pages"]:
            print(f"NO VECTOR: empty pages {notes['blank_pages']}: {rel}")
        if notes["ocr_no_text_pages"]:
            print(f"OCR found no usable text; image vectors cover pages {notes['ocr_no_text_pages']}: {rel}")
        for key in ("ocr_errors", "text_extraction_errors"):
            for page, why in notes[key].items():
                print(f"{key} page {page}: {rel}: {why}")
    if unindexed:
        for rel, why in sorted(unindexed.items()):
            print(f"NOT INDEXED: {rel}: {why}")
    else:
        print("not indexed: none")
    for rel in removed:
        print(f"STALE: {rel} was removed from disk; run `update`")
    for src, dst in stale["renamed"]:
        print(f"STALE: {src} was renamed to {dst}; run `update`")
    if skipped:
        print("excluded folders (PDF counts): " + ", ".join(f"{d} {n}" for d, n in sorted(skipped.items())))
    print("up to date" if report["up_to_date"] else "needs `update`")
    return 0


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except AttributeError:
            pass
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["library"]:
        sys.modules.setdefault("paper_index", sys.modules[__name__])
        sys.path.insert(0, str(SCRIPT_DIR.parent / "paper_library"))
        import library
        return library.main(argv[1:])
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", type=Path, default=DEFAULT_ROOT,
                        help=f"corpus folder (default: {DEFAULT_ROOT})")
    ap = argparse.ArgumentParser(prog="paper_index.py", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    u = sub.add_parser("update", parents=[common], help="embed new or changed PDFs, drop removed ones")
    u.add_argument("--rebuild", action="store_true", help="re-embed every PDF from scratch")
    q = sub.add_parser("query", parents=[common], help="search the index")
    q.add_argument("text", nargs="+", help="query text")
    q.add_argument("--k", type=int, default=5, help="number of results (default 5)")
    q.add_argument("--per-paper", type=int, default=2, help="results allowed per paper (default 2)")
    q.add_argument("--json", action="store_true", help="print JSON")
    s = sub.add_parser("status", parents=[common], help="describe the index and what is stale")
    s.add_argument("--json", action="store_true", help="print JSON")
    args = ap.parse_args(argv)
    args.root = args.root.resolve()
    if not args.root.is_dir():
        raise SystemExit(f"--root {args.root} is not a folder")
    return {"update": cmd_update, "query": cmd_query, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
