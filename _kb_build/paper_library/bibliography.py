"""Resolve citation details from local records, PDF metadata, and Crossref."""
from __future__ import annotations

import json
from html import unescape
import os
import re
import shutil
import subprocess
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import quote
from xml.etree import ElementTree

import paper_index as papers

DOI = re.compile(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.I)
YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
VENUE = re.compile(r"conference|symposium|workshop|transactions|proceedings|\bjournal\b|\bTVCG\b|^Proc\.", re.I)
FRONT = re.compile(r"^(title|authors|year|venue|source_pdf):\s*(.+)$", re.M)
FRONT_MATTER = re.compile(r"\A---[ \t]*\n(.*?)^---[ \t]*$(?:\n|\Z)", re.M | re.S)
ARXIV = re.compile(r"\barXiv:(\d{2})\d{2}\.\d{4,5}", re.I)
ARXIV_IDENTIFIER = re.compile(r"\barXiv:(\d{4}\.\d{4,5})", re.I)
COLLECTION = Path("Reading Copies/Library 2026-10-20/conversion-details.json")
CROSSREF = "https://api.crossref.org/works"
DATACITE = "https://api.datacite.org/dois"
VERIFIED = Path(__file__).with_name("verified-citations.json")


def read(path, default):
    for _ in range(5):
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except PermissionError:
            time.sleep(0.1)
        except (OSError, ValueError):
            break
    return default


def clean(value):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", str(value or ""))).split()).strip(" ;")


def year(value):
    match = YEAR.search(str(value or ""))
    return int(match[0]) if match else None


def first_author(value):
    value = clean(value)
    authors = re.split(r"\s*;\s*|\s+and\s+|\s+&\s+|\s*,\s*", value)
    if len(authors) > 1 and re.fullmatch(r"(?:[A-Z]\.\s*)+(?:et al\.?)?", authors[1]):
        initials = re.sub(r"\s*et al\.?$", "", authors[1], flags=re.I)
        first = f"{initials} {authors[0]}"
        multiple = len(authors) > 2
    else:
        first = authors[0]
        multiple = len(authors) > 1
    multiple |= bool(re.search(r"\bet al\.?", value, re.I))
    first = re.sub(r"\s*(?:et al\.?|[*∗†‡¶]+\d*|\d+)$", "", first, flags=re.I).strip(" ,")
    if not re.search(r"[^\W\d_]", first) or len(first) > 85:
        return ""
    return first + (" et al." if multiple else "")


def wiki_sources(root):
    root = root.resolve()
    for path in sorted((root / "wiki").glob("*.md")):
        if path.name.casefold() in {"agents.md", "skill.md"}:
            continue
        try:
            header = FRONT_MATTER.match(path.read_text(encoding="utf-8-sig", errors="replace"))
        except OSError:
            continue
        if not header:
            continue
        fields = {key: value.strip().strip("\"'") for key, value in FRONT.findall(header[1])}
        if "source_pdf" not in fields:
            continue
        source = (path.parent / fields["source_pdf"]).resolve()
        if not source.is_relative_to(root):
            continue
        yield source.relative_to(root).as_posix(), path.relative_to(root).as_posix(), fields


def wiki_records(root):
    records = {}
    for rel, _, fields in wiki_sources(root):
        records[rel] = {"title": fields.get("title"), "author": first_author(fields.get("authors")),
                        "year": year(fields.get("year")), "venue": fields.get("venue"), "origin": "Wiki"}
    return records


def xmp_values(raw):
    try:
        xml = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        return {}
    values = {}
    for node in xml.iter():
        key = node.tag.rsplit("}", 1)[-1]
        if node.tag == "{http://purl.org/dc/elements/1.1/}title":
            titles = [child for child in node.iter() if child.tag.endswith("}li") and clean(child.text)]
            default = next((child for child in titles
                            if child.get("{http://www.w3.org/XML/1998/namespace}lang") == "x-default"), None)
            if default is not None:
                values["title"] = clean(default.text)
            else:
                values["title"] = clean(titles[0].text if titles else node.text)
        elif key == "creator":
            values[key] = "; ".join(clean(child.text) for child in node.iter()
                                    if child.tag.endswith("}li") and child.text)
        elif key in {"publicationName", "journalName", "coverDate", "publicationDate", "doi"} and node.text:
            values[key] = clean(node.text)
    return values


def email_byline(front):
    lines = front.splitlines()
    names = []
    for name, email in zip(lines[:38], lines[1:39]):
        name = name.strip()
        if re.fullmatch(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", email.strip()) and \
                re.fullmatch(r"[^\W\d_][^\W\d_.'’ -]+(?: [^\W\d_][^\W\d_.'’ -]+){1,4}", name):
            names.append(name)
    return first_author("; ".join(names)) if names else ""


def normalized(title):
    text = unicodedata.normalize("NFKC", title).casefold()
    return " ".join(re.findall(r"[^\W_]+", text))


def match_title(expected, returned):
    a, b = normalized(expected), normalized(returned)
    if not a or not b:
        return False
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    if len(short) >= 20 and len(short.split()) >= 4 and long.startswith(short + " "):
        return True
    return SequenceMatcher(None, a, b, autojunk=False).ratio() >= .88


def curl_json(url, args=(), envelope="message"):
    local = Path.home() / ".local/bin/curl-default.exe"
    curl = str(local) if local.is_file() else shutil.which("curl")
    if not curl:
        return None
    try:
        result = subprocess.run([curl, "-fsSL", "--max-time", "12", url, *args],
                                capture_output=True, timeout=16, check=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        response = json.loads(result.stdout)
        return response.get(envelope) if envelope else response
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def citation_from_crossref(row):
    date = next((row.get(key, {}).get("date-parts") for key in
                 ("published-print", "published", "published-online", "issued")
                 if row.get(key, {}).get("date-parts")), [])
    authors = row.get("author", [])
    author = ""
    if authors:
        first = authors[0]
        author = clean(first.get("name") or f"{first.get('given', '')} {first.get('family', '')}")
        if author and len(authors) > 1:
            author += " et al."
    event = row.get("event", {}).get("name")
    container = next(iter(row.get("container-title", [])), "")
    doi = row.get("DOI")
    return {"title": clean(next(iter(row.get("title", [])), "")), "author": author,
            "year": year(date[0][0]) if date and date[0] else None,
            "venue": clean(event or container), "doi": doi, "origin": "Crossref",
            "source": f"https://doi.org/{doi}" if doi else None}


def find_crossref(title, dois):
    fallback = {}
    for doi in dois[:2]:
        row = curl_json(f"{CROSSREF}/{quote(doi, safe='')}")
        if isinstance(row, dict):
            citation = citation_from_crossref(row)
            if match_title(title, citation["title"]):
                if citation["venue"]:
                    return citation
                fallback = fallback or citation
    if len(title.split()) < 4:
        return fallback
    result = curl_json(CROSSREF, ("--get", "--data-urlencode", f"query.bibliographic={title}",
                                 "--data", "rows=3",
                                 "--data", "select=DOI,title,author,published,issued,container-title,event"))
    for row in (result or {}).get("items", []):
        citation = citation_from_crossref(row)
        if match_title(title, citation["title"]):
            if citation["venue"]:
                return citation
            fallback = fallback or citation
    return fallback


def find_datacite(title, identifiers):
    for doi in dict.fromkeys(identifiers[:2]):
        data = curl_json(f"{DATACITE}/{quote(doi, safe='/')}", envelope="data") or {}
        row = data.get("attributes", {})
        returned = clean(next((item.get("title") for item in row.get("titles", [])), ""))
        if not match_title(title, returned):
            continue
        authors = row.get("creators", [])
        first = authors[0] if authors else {}
        name = f"{first.get('givenName', '')} {first.get('familyName', '')}".strip()
        author = clean(name or first.get("name"))
        if author and len(authors) > 1:
            author += " et al."
        publisher = row.get("publisher")
        if isinstance(publisher, dict):
            publisher = publisher.get("name")
        venue = clean((row.get("container") or {}).get("title") or publisher)
        if venue and year(row.get("publicationYear")):
            return {"title": returned, "author": author, "year": year(row["publicationYear"]),
                    "venue": venue, "doi": doi, "origin": "DataCite", "source": f"https://doi.org/{doi}"}
    return {}


def lookup(root, rel, title, curated):
    if all(curated.get(key) for key in ("author", "year", "venue")):
        return curated
    try:
        with papers.open_pdf(root / rel) as doc:
            info = doc.metadata
            markup = xmp_values(doc.get_xml_metadata() or "")
            front = "\n".join(doc[i].get_text()[:5500] for i in range(min(2, len(doc))))
    except (ValueError, OSError, RuntimeError):
        return curated
    pdf_title = clean(info.get("title"))
    if match_title(title, pdf_title):
        title = max(title, pdf_title, key=len)
    subject = clean(info.get("subject"))
    venue = markup.get("publicationName") or markup.get("journalName")
    pub_year = year(markup.get("publicationDate") or markup.get("coverDate"))
    if not venue and VENUE.search(subject):
        venue = re.split(r";|,\s*(?:Vol\.|\b(?:19|20)\d{2}\b)|\s+\d{4}\.\d+:", subject, maxsplit=1)[0]
        pub_year = pub_year or year(subject)
    arxiv = ARXIV.search(front)
    if not venue and arxiv:
        venue = "arXiv"
        pub_year = pub_year or 2000 + int(arxiv[1])
    short_header = front.splitlines()[:12]
    for line in short_header:
        journal = re.match(r"^(Journal of [\w\s&-]+?)\s+\d+\s*\(((?:19|20)\d{2})\)", line)
        if journal and not venue:
            venue, pub_year = journal[1], int(journal[2])
    if not pub_year:
        publication = re.search(r"(?:published(?: online)?\s*[: ]|©\s*)([^\n]{0,45})", front, re.I)
        pub_year = year(publication[1]) if publication else None
    author = first_author(markup.get("creator") or info.get("author")) or email_byline(front)
    local = {"title": title, "author": author,
             "year": pub_year, "venue": venue, "origin": "PDF"}
    dois = list(dict.fromkeys(match.rstrip(".,;])") for match in
                             DOI.findall(" ".join((markup.get("doi", ""), subject, front)))))
    remote = find_crossref(title, dois)
    if not remote.get("venue"):
        arxiv_ids = [f"10.48550/arXiv.{identifier}" for identifier in ARXIV_IDENTIFIER.findall(front)]
        remote = find_datacite(title, arxiv_ids + dois) or remote
    result = dict(local)
    result.update({key: value for key, value in remote.items() if value})
    result.update({key: value for key, value in curated.items() if value and key != "origin"})
    return result


def build(root, cache, sources, force=False, retry_missing=False):
    curated = wiki_records(root)
    verified = read(VERIFIED, {})
    local_titles = {item.get("name"): item.get("title") for item in read(root / COLLECTION, {}).get("documents", [])}
    previous = read(cache, {})
    records = dict(previous.get("papers", {}))
    jobs = []
    for rel in sources:
        try:
            stat = (root / rel).stat()
        except OSError:
            continue
        stamp = [stat.st_size, stat.st_mtime_ns]
        existing = records.get(rel, {})
        evidence = verified.get(rel)
        if evidence and papers.sha256_file(root / rel) == evidence["sha256"]:
            citation = {key: value for key, value in evidence.items() if key != "sha256"}
            curated[rel] = citation | {"origin": "Verified publication record"}
            if existing.get("stamp") != stamp or any(existing.get(key) != value for key, value in citation.items()):
                jobs.append((rel, citation["title"], stamp))
            continue
        complete = all(existing.get(key) for key in ("author", "year", "venue"))
        lifetime = 30 * 86400 if complete else 3600
        if not force and not (retry_missing and not complete) and existing.get("stamp") == stamp \
                and time.time() - existing["checked"] < lifetime:
            continue
        title = local_titles.get(Path(rel).name) or papers.parse_name(rel)[1]
        jobs.append((rel, title, stamp))
    if not jobs:
        return len(records)

    def save():
        payload = {"updated": papers.now_iso(), "papers": records}
        papers.atomic_write(cache, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    # Publish curated records immediately while external lookups fill in the rest.
    for rel, _, stamp in jobs:
        if curated.get(rel) and all(curated[rel].get(key) for key in ("author", "year", "venue")):
            records[rel] = curated[rel] | {"stamp": stamp, "checked": time.time()}
    save()
    remaining = [job for job in jobs if not all(curated.get(job[0], {}).get(key)
                                                for key in ("author", "year", "venue"))]

    def resolve(job):
        rel, title, stamp = job
        return rel, lookup(root, rel, title, curated.get(rel, {})) | {"stamp": stamp, "checked": time.time()}

    with ThreadPoolExecutor(max_workers=1 if retry_missing else 3) as pool:
        for i, (rel, citation) in enumerate(pool.map(resolve, remaining), 1):
            old = records.get(rel, {})
            if old.get("stamp") == citation["stamp"]:
                citation = old | {key: value for key, value in citation.items() if value}
            records[rel] = citation
            if i % 8 == 0:
                save()
    save()
    return len(records)
