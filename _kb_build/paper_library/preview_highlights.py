"""Locate exact terms and related passages on an original PDF page."""
from __future__ import annotations

import re
import threading
from collections import defaultdict
from functools import lru_cache

import numpy as np

import paper_index as papers
from search_syntax import literal_pattern, normalize

OCR_LOCK = threading.Lock()
OCR = None
WINDOW_WORDS = 12
MAX_WINDOWS = 72


def ocr_blocks(pix, visible_words):
    """Return OCR line boxes for text omitted from the PDF text layer."""
    global OCR
    with OCR_LOCK:
        if OCR is None:
            OCR = papers.OCRCache(None).engine()
        array = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
        detected, _ = OCR(array)
    blocks = []
    for corners, text, confidence in detected or ():
        if confidence < 0.65:
            continue
        xs, ys = zip(*corners)
        left, top, right, bottom = min(xs) / pix.width, min(ys) / pix.height, max(xs) / pix.width, max(ys) / pix.height
        if not text.strip() or right <= left:
            continue
        already_read = sum(
            1 for _, (x0, y0, x1, y1), _ in visible_words
            if left <= (x0 + x1) / 2 <= right and top <= (y0 + y1) / 2 <= bottom
        )
        matches = list(re.finditer(r"\S+", text))
        if already_read >= max(1, len(matches) // 2):
            continue
        # RapidOCR measures the line. Estimate its word extents within that line.
        scale = (right - left) / len(text)
        blocks.append([(m.group(), (left + m.start() * scale, top, left + m.end() * scale, bottom), 0)
                       for m in matches])
    return blocks


@lru_cache(maxsize=64)
def page_words(path, page_number, revision, include_artwork, use_ocr):
    import pymupdf

    with papers.open_pdf(path) as document:
        if not 1 <= page_number <= len(document):
            raise ValueError("Page is out of range")
        page = document[page_number - 1]
        frame = page.rect
        blocks = defaultdict(list)
        for x0, y0, x1, y1, text, block, line, _ in page.get_text("words"):
            rect = (pymupdf.Rect(x0, y0, x1, y1) * page.rotation_matrix) & frame
            if not rect.is_empty and normalize(text):
                box = (rect.x0 / frame.width, rect.y0 / frame.height,
                       rect.x1 / frame.width, rect.y1 / frame.height)
                blocks[block].append((text, box, line))
        native = list(blocks.values())
        visible_words = [word for block in native for word in block]
        has_raster = include_artwork and any(
            abs(pymupdf.Rect(image["bbox"])) >= abs(frame) * 0.025 for image in page.get_image_info()
        )
        needs_ocr = len(visible_words) < 12 or has_raster
        if use_ocr and needs_ocr:
            try:
                pix = page.get_pixmap(dpi=papers.IMAGE_DPI, colorspace=pymupdf.csRGB, alpha=False)
                native.extend(ocr_blocks(pix, visible_words))
            except (OSError, RuntimeError, ImportError, ValueError) as exc:
                print(f"Preview OCR unavailable: {exc}", flush=True)
    return native, needs_ocr


def exact_words(block, patterns):
    tokens = [normalize(word[0]) for word in block]
    ranges = []
    position = 0
    for token in tokens:
        ranges.append((position, position + len(token)))
        position += len(token) + 1
    text = " ".join(tokens)
    spans = [match.span() for pattern in patterns for match in pattern.finditer(text)]
    return {i for i, (left, right) in enumerate(ranges) if any(a < right and b > left for a, b in spans)}


def rectangles(block, indices, kind):
    groups = []
    for index in sorted(indices):
        _, box, line = block[index]
        if groups and groups[-1][0] == line and groups[-1][1] == index - 1:
            _, _, last = groups[-1]
            merged = (min(last[0], box[0]), min(last[1], box[1]), max(last[2], box[2]), max(last[3], box[3]))
            groups[-1] = (line, index, merged)
        else:
            groups.append((line, index, box))
    return [{"kind": kind, "x": round(x0, 5), "y": round(y0, 5),
             "width": round(x1 - x0, 5), "height": round(y1 - y0, 5)}
            for _, _, (x0, y0, x1, y1) in groups]


def evidence(blocks, terms):
    patterns = [literal_pattern(term) for term in terms]
    literal, candidates = [], []
    for block_index, block in enumerate(blocks):
        exact = exact_words(block, patterns)
        literal.extend(rectangles(block, exact, "exact"))
        for start in range(0, len(block), WINDOW_WORDS):
            stop = min(start + WINDOW_WORDS, len(block))
            indices = set(range(start, stop)) - exact
            if stop - start < 3 or len(indices) < 3:
                continue
            text = " ".join(block[i][0] for i in range(start, stop))
            candidates.append((block_index, indices, text))
    if len(candidates) > MAX_WINDOWS:
        candidates = [candidates[i] for i in np.linspace(0, len(candidates) - 1, MAX_WINDOWS, dtype=int)]
    return literal, candidates


def related_rectangles(blocks, candidates, similarities):
    if not len(similarities):
        return []
    scores = similarities.max(axis=1)
    threshold = max(0.60, float(scores.max()) - 0.035)
    marks, chosen = [], 0
    for index in np.argsort(-scores, kind="stable"):
        if scores[index] < threshold or chosen >= 3:
            break
        block, positions, _ = candidates[index]
        marks.extend(rectangles(blocks[block], positions, "related"))
        chosen += 1
    return marks
