"""Knowledge corpus retrieval: plan Evidence of Coverage, clinical policy bulletins, appeal-rights
guide and denial-code reference, chunked by section ("## " headings) so every citation points at
a specific, human-checkable section (e.g. doc:golden_poppy_hmo_eoc.md#s3-3-emergency-and-urgent-care-exception).

Plan scoping: a case only ever retrieves its OWN plan's Evidence of Coverage (plus shared documents),
so a letter can never cite another insurer's rules.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path

import snowballstemmer
from rank_bm25 import BM25Okapi

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "of", "for", "and", "or", "in", "on", "to", "with", "is", "are", "be", "by", "that", "this",
         "what", "which", "how", "does", "do", "plan", "member", "service", "services"}


_STEM = snowballstemmer.stemmer("english")


def tokenize(text: str) -> list[str]:
    """Lower-case, drop stop words, Snowball-stem (so 'exclusion' matches 'Exclusions')."""
    return _STEM.stemWords([t for t in _TOKEN.findall((text or "").lower()) if t not in _STOP])


def slug(heading: str) -> str:
    s = heading.lower().replace("§", "s").replace(".", "-")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:60]


def kind_of(filename: str) -> str:
    if filename.endswith("_eoc.md"):
        return "plan"
    if "clinical_policy" in filename:
        return "policy"
    return "rights"


@dataclass
class Section:
    ref: str          # doc:<file>#<slug>
    file: str
    kind: str         # plan | policy | rights
    title: str
    text: str


def split_sections(path: Path) -> list[Section]:
    text = path.read_text(encoding="utf-8")
    m = re.search(r"^#\s+(.+)$", text, re.M)
    doc_title = m.group(1).strip() if m else path.stem
    out = []
    parts = re.split(r"^##\s+", text, flags=re.M)
    for part in parts[1:]:
        heading, _, body = part.partition("\n")
        out.append(Section(f"doc:{path.name}#{slug(heading)}", path.name, kind_of(path.name),
                           f"{doc_title} — {heading.strip()}", body.strip()))
    return out


class Corpus:
    def __init__(self, directory: str):
        self.dir = Path(directory)
        self._lock = threading.Lock()
        self._sig: tuple | None = None
        self.sections: list[Section] = []
        self._docs: list[list[str]] = []

    def _ensure(self) -> None:
        sig = tuple(sorted((p.name, p.stat().st_mtime_ns) for p in self.dir.glob("*.md"))) if self.dir.exists() else ()
        with self._lock:
            if sig == self._sig:
                return
            secs: list[Section] = []
            for name, _ in sig:
                secs += split_sections(self.dir / name)
            self.sections = secs
            self._docs = [tokenize(s.title + " " + s.text) for s in secs]
            self._sig = sig

    def get(self, ref: str) -> Section | None:
        self._ensure()
        return next((s for s in self.sections if s.ref == ref), None)

    def lookup(self, file: str, slug_prefix: str) -> list[Section]:
        """Deterministic reference-following: sections of `file` whose slug starts with `slug_prefix`."""
        self._ensure()
        return [s for s in self.sections if s.file == file and s.ref.split("#", 1)[1].startswith(slug_prefix)]

    def search(self, query: str, allowed_files: set[str], k: int = 4) -> list[Section]:
        self._ensure()
        idx = [i for i, s in enumerate(self.sections) if s.file in allowed_files]
        if not idx:
            return []
        q = tokenize(query)
        bm = BM25Okapi([self._docs[i] for i in idx])
        scores = bm.get_scores(q)
        qset = set(q)
        ranked = sorted(range(len(idx)), key=lambda j: scores[j], reverse=True)
        out = []
        for j in ranked[:k]:
            if len(qset & set(self._docs[idx[j]])) >= min(2, len(qset)):
                out.append(self.sections[idx[j]])
        return out


def search_texts(query: str, items: list[tuple[str, str, str]], k: int = 3) -> list[tuple[str, str, str]]:
    """BM25 over small ad-hoc collections (case documents). items: (ref, title, text)."""
    if not items:
        return []
    docs = [tokenize(t + " " + x) for _, t, x in items]
    q = tokenize(query)
    scores = BM25Okapi(docs).get_scores(q)
    qset = set(q)
    ranked = sorted(range(len(items)), key=lambda i: scores[i], reverse=True)
    return [items[i] for i in ranked[:k] if qset & set(docs[i])]
