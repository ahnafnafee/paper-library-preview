"""Receive a PDF from a paired browser and file it in the numbered library."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import tempfile
import threading
import unicodedata
from pathlib import Path

import bibliography
import paper_index as papers

PORT = 8879
MAX_BYTES = 256 * 1024 * 1024
PDF_NAME = re.compile(r"^(\d+)\.\s+.+\.pdf$", re.IGNORECASE)
TOKEN_LOCK = threading.Lock()


def downloads_folder():
    if os.name == "nt":
        import winreg
        key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as folders:
                value, _ = winreg.QueryValueEx(folders, "{374DE290-123F-4565-9164-39C4925E467B}")
                return Path(os.path.expandvars(value))
        except OSError:
            pass
    return Path.home() / "Downloads"


def latest_download():
    folder = downloads_folder()
    candidates = []
    if folder.is_dir():
        for path in folder.iterdir():
            if path.suffix.lower() != ".pdf" or path.is_symlink() or not path.is_file():
                continue
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            candidates.append((max(stat.st_mtime_ns, stat.st_ctime_ns), path))
    if not candidates:
        raise ValueError("No PDF found in Downloads. Choose a PDF file below.")
    path = max(candidates)[1]
    if path.with_name(path.name + ".part").exists() or path.is_symlink():
        raise ValueError("Wait for the PDF download to finish and try again.")
    return path


def token(store):
    path = store / "browser-import.token"
    store.mkdir(parents=True, exist_ok=True)
    with TOKEN_LOCK:
        if not path.exists():
            papers.atomic_write(path, secrets.token_urlsafe(32).encode("ascii"))
        value = path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        raise OSError("The browser pairing code could not be read.")
    return value


def filename(root, number, title):
    title = unicodedata.normalize("NFC", title)
    title = re.sub(r"[\x00-\x1f\x7f]", " ", title)
    title = re.sub(r'\s*[:/\\|<>]+\s*', " - ", title)
    title = re.sub(r'["?*]', "", title)
    title = " ".join(title.split()).strip(" .-")
    if not title:
        raise ValueError("The article page did not provide a usable title.")
    prefix, suffix = f"{number}. ", ".pdf"
    path_overhead = len(str(root / (prefix + suffix)).encode("utf-16-le")) // 2
    budget = min(245 - path_overhead, 255 - len(prefix) - len(suffix))
    if budget < 16:
        raise ValueError("The Papers folder path is too long to file this PDF.")
    title = title.encode("utf-16-le")[:budget * 2].decode("utf-16-le", errors="ignore").rstrip(" .-")
    return prefix + title + suffix


def usable_title(candidate):
    value = " ".join((candidate or "").split())
    if not any(character.isalnum() for character in value):
        return ""
    if re.match(r"^(untitled|microsoft word|adobe acrobat)\b", value, re.I):
        return ""
    if re.fullmatch(r"(pdf|download|full[ _-]?text|document|paper|(?:download|view|open|article) pdf)(?:\.pdf)*", value, re.I):
        return ""
    return value


def first_page_title(document):
    """Try a prominent, multiword heading when the PDF has no usable name."""
    page = document[0]
    try:
        blocks = page.get_text("dict", flags=0)["blocks"]
    except (RuntimeError, ValueError):
        return ""
    headings = []
    for block in blocks:
        if block["bbox"][1] > page.cropbox.height * .55:
            continue
        lines = []
        for line in block.get("lines", []):
            spans = [s for s in line["spans"] if s["text"].strip()]
            if spans:
                lines.append((max(s["size"] for s in spans),
                              "".join(s["text"] for s in line["spans"]).strip()))
        if not lines:
            continue
        size = max(font for font, _ in lines)
        if size < 14:
            continue
        text = usable_title(" ".join(t for font, t in lines if font >= size * .95))
        if 3 <= len(text.split()) <= 60 and len(text) >= 18 and not re.search(r"@|https?://", text, re.I):
            headings.append((size, text))
    return max(headings, key=lambda item: item[0], default=(0, ""))[1]


def suggested_title(document, original_name):
    fallback = re.split(r"[/\\]", original_name)[-1]
    fallback = re.sub(r"^\d+\.\s+", "", fallback)
    fallback = re.sub(r"\.pdf$", "", fallback, flags=re.I)
    info_title = (document.metadata or {}).get("title")
    try:
        xmp = bibliography.xmp_values(document.get_xml_metadata() or "")
    except (RuntimeError, ValueError):
        xmp = {}
    for candidate in (info_title, xmp.get("title"), fallback):
        value = usable_title(candidate)
        if value:
            return value
    return first_page_title(document)


def receive(root, store, stream, size, title, original_name="", *, preview=False, expected_hash=""):
    if not 5 <= size <= MAX_BYTES:
        raise ValueError("Send a PDF no larger than 256 MB.")
    title = usable_title(title)
    inbox = root / "_incoming"
    inbox.mkdir(exist_ok=True)
    temporary = None
    try:
        digest = hashlib.sha256()
        with tempfile.NamedTemporaryFile(dir=inbox, prefix="browser-", suffix=".part", delete=False) as staging:
            temporary = Path(staging.name)
            first = stream.read(5)
            if first != b"%PDF-":
                raise ValueError("The selected content is not a PDF.")
            staging.write(first)
            digest.update(first)
            remaining = size - len(first)
            while remaining:
                chunk = stream.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ValueError("The PDF transfer ended early.")
                staging.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
        if expected_hash and expected_hash != digest.hexdigest():
            raise ValueError("The PDF changed. Preview details again before saving.")
        try:
            with papers.open_pdf(temporary) as document:
                if not document.is_pdf or not len(document):
                    raise ValueError("The downloaded PDF has no pages.")
                pages = len(document)
                if not title:
                    title = suggested_title(document, original_name)
        except (RuntimeError, ValueError) as exc:
            raise ValueError("The downloaded PDF could not be opened.") from exc

        if preview:
            citation = bibliography.lookup(inbox, temporary.name, title, {}) if title else {}
            details = {"citation": citation, "pages": pages, "sha256": digest.hexdigest()}
        with papers.LocalUpdateLock(store / "browser-import.lock"):
            last_number = 0
            for path in root.iterdir():
                match = PDF_NAME.fullmatch(path.name)
                if not match or not path.is_file():
                    continue
                last_number = max(last_number, int(match[1]))
                if path.stat().st_size == size and papers.sha256_file(path) == digest.hexdigest():
                    if preview:
                        cached = bibliography.read(store / "citations.json", {}).get("papers", {}).get(path.name)
                        if cached:
                            details["citation"] = cached
                        return details | {"file": path.name, "duplicate": True}
                    return {"file": path.name, "duplicate": True}
            if preview:
                name = filename(root, last_number + 1, title) if title else None
                return details | {"file": name, "duplicate": False}
            if not title:
                raise ValueError("Could not identify the paper title. Enter the paper title and save again.")
            while True:
                last_number += 1
                target = root / filename(root, last_number, title)
                try:
                    if os.name == "nt":
                        temporary.rename(target)
                    else:
                        os.link(temporary, target)
                    return {"file": target.name, "duplicate": False}
                except FileExistsError:
                    # A file may have arrived since enumeration. Never replace an existing PDF.
                    continue
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
