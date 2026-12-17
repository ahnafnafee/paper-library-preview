"""Reuse archived Verdana PDFs and generate missing copies with papers-to-markdown."""

import os
from functools import lru_cache
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import bibliography
import paper_index as papers


class ReadingCopies:
    def __init__(self, root, generated):
        self.root = root.resolve()
        self.directory = self.root / "Reading Copies"
        self.archive = self.root / bibliography.COLLECTION
        self.generated = generated
        self.wake = threading.Event()
        self.rescan = threading.Event()
        self.lock = threading.Lock()
        self.requested = {}
        self.failures = {}

    @lru_cache(maxsize=2)
    def archive_index(self, stamp):
        report = bibliography.read(self.archive, {})
        return {item["sha256"]: item["outputs"]["pdf"]["filename"]
                for item in report.get("documents", [])
                if item.get("sha256") and item.get("outputs", {}).get("pdf", {}).get("filename")}

    def find(self, sha):
        try:
            stat = self.archive.stat()
        except FileNotFoundError:
            pass
        else:
            name = self.archive_index((stat.st_size, stat.st_mtime_ns)).get(sha)
            if name and Path(name).name == name:
                path = (self.directory / name).resolve()
                if path.is_relative_to(self.directory) and path.is_file():
                    return path
        for directory in (self.generated, self.directory / "_generated"):
            folder = directory / sha / f"paper--{sha[:8]}"
            report = bibliography.read(folder / "conversion-report.json", {})
            if report.get("complete") and report.get("request", {}).get("source_sha256") == sha:
                path = (folder / "paper.reading.pdf").resolve()
                if path.is_relative_to(directory.resolve()) and path.is_file():
                    return path
        return None

    def request(self, rel, sha):
        with self.lock:
            self.requested[rel] = None
            failure = self.failures.get(sha)
        self.wake.set()
        return failure is not None

    def retry(self):
        with self.lock:
            self.failures.clear()
        self.rescan.set()
        self.wake.set()

    def convert(self, source, sha):
        converter = Path(os.environ.get("PAPER_LIBRARY_CONVERTER") or
                         Path.home() / "Documents" / "GitHub" / "papers-to-markdown").resolve()
        uv = shutil.which("uv")
        if not uv or not (converter / "read.py").is_file():
            raise RuntimeError("Install uv and set PAPER_LIBRARY_CONVERTER to the papers-to-markdown checkout.")
        with papers.LocalUpdateLock(self.generated / sha / "conversion.lock"):
            if self.find(sha):
                return
            subprocess.run([uv, "run", "--locked", "--script", str(converter / "read.py"), str(source),
                            "--format", "pdf", "--name", "paper", "--output-dir", str(self.generated / sha)],
                           cwd=converter, stdin=subprocess.DEVNULL, timeout=1800, check=True)
            if not self.find(sha):
                raise RuntimeError("The converter did not publish a completed reading PDF for this source.")

    def watch(self, stamps, hash_source, settle_seconds, stop=None):
        observed = {}
        settled = set()
        while stop is None or not stop.is_set():
            if self.rescan.is_set():
                self.rescan.clear()
                settled.clear()
            current = stamps()
            now = time.monotonic()
            observed = {rel: (stamp, observed[rel][1] if rel in observed and observed[rel][0] == stamp else now)
                        for rel, stamp in current.items()}
            settled.intersection_update(observed.items())
            with self.lock:
                requested = set(self.requested)
                newest = sorted(current, key=lambda rel: current[rel][1], reverse=True)
                ordered = dict.fromkeys([*self.requested, *newest])
            for rel in ordered:
                if stop is not None and stop.is_set():
                    return
                if rel not in observed:
                    with self.lock:
                        self.requested.pop(rel, None)
                    continue
                stamp, first_seen = observed[rel]
                observation = (rel, (stamp, first_seen))
                if now - first_seen < settle_seconds or (observation in settled and rel not in requested):
                    continue
                try:
                    path = (self.root / rel).resolve()
                    if not path.is_relative_to(self.root):
                        continue
                    stat = path.stat()
                    if stamp != (stat.st_size, stat.st_mtime_ns):
                        continue
                    sha = hash_source(rel, *stamp)
                    with self.lock:
                        retry_at = self.failures.get(sha, 0)
                    if time.monotonic() < retry_at:
                        continue
                    missing = self.find(sha) is None
                    if missing:
                        try:
                            self.convert(path, sha)
                        except papers.LocalLockBusy:
                            # A scheduled run or another server is converting the same source.
                            continue
                        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                            print(f"Reading copy for {rel}: {error}", file=sys.stderr, flush=True)
                            with self.lock:
                                self.failures[sha] = time.monotonic() + 300
                            if stop is not None:
                                break
                            continue
                    settled.add(observation)
                    with self.lock:
                        self.failures.pop(sha, None)
                        self.requested.pop(rel, None)
                    if missing and stop is not None:
                        break
                except OSError as error:
                    print(f"Reading copy for {rel}: {error}", file=sys.stderr, flush=True)
            if stop is None:
                if all(now - first_seen >= settle_seconds for _, first_seen in observed.values()):
                    return
                time.sleep(min(settle_seconds, 3))
            else:
                self.wake.wait(3)
                self.wake.clear()
