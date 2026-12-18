"""California DMHC Independent Medical Review (IMR) decisions as a precedent source.

Public dataset "Independent Medical Review (IMR) Determinations, Trend" (data.chhs.ca.gov, all
IMR decisions administered by the DMHC since 2001). Download the CSV into data/imr/ — see
scripts/fetch_imr.md. Columns are matched case- and spacing-insensitively; the loader refuses to
guess if the expected fields are absent. If no CSV is present, precedent retrieval is simply off
(precedent is an optional checklist item).
"""

from __future__ import annotations

import csv
import re
import threading
from dataclasses import dataclass
from pathlib import Path

from rank_bm25 import BM25Okapi

from .corpus import tokenize

FIELDS = {  # canonical name -> accepted normalised header spellings
    "ref": ("referenceid", "referencenumber", "refid"),
    "year": ("reportyear", "year"),
    "dx_cat": ("diagnosiscategory",),
    "dx_sub": ("diagnosissubcategory",),
    "tx_cat": ("treatmentcategory",),
    "tx_sub": ("treatmentsubcategory",),
    "determination": ("determination",),
    "type": ("type", "imrtype"),
    "findings": ("findings", "findingsdescription"),
}
REQUIRED = ("ref", "dx_cat", "tx_cat", "determination", "type")


def _norm(h: str) -> str:
    return re.sub(r"[^a-z]", "", h.lower())


@dataclass
class Decision:
    ref: str
    year: str
    dx: str
    tx: str
    determination: str
    type: str
    findings: str

    @property
    def overturned(self) -> bool:
        return "overturn" in self.determination.lower()

    def text(self) -> str:
        return (f"IMR {self.ref} ({self.year}), {self.type}: diagnosis {self.dx}; treatment {self.tx}; "
                f"determination: {self.determination}. Findings: {self.findings[:900]}")


def load_csv(path: Path, limit: int | None = None) -> list[Decision]:
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as fh:
        reader = csv.DictReader(fh)
        hdr = {_norm(h): h for h in (reader.fieldnames or [])}
        col = {}
        for canon, alts in FIELDS.items():
            col[canon] = next((hdr[a] for a in alts if a in hdr), None)
        missing = [c for c in REQUIRED if not col[c]]
        if missing:
            raise ValueError(f"IMR CSV {path.name}: cannot find columns {missing}; headers are {reader.fieldnames}")
        out = []
        for row in reader:
            def g(c: str, row: dict = row) -> str:
                return (row.get(col[c]) or "").strip() if col[c] else ""
            out.append(Decision(g("ref"), g("year"), " / ".join(x for x in (g("dx_cat"), g("dx_sub")) if x),
                                " / ".join(x for x in (g("tx_cat"), g("tx_sub")) if x), g("determination"),
                                g("type"), g("findings")))
            if limit and len(out) >= limit:
                break
        return out


class IMRIndex:
    def __init__(self, directory: str):
        self.dir = Path(directory)
        self._lock = threading.Lock()
        self._loaded = False
        self.decisions: list[Decision] = []
        self._bm: BM25Okapi | None = None
        self._docs: list[list[str]] = []
        self.error: str | None = None

    def _ensure(self) -> None:
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            files = sorted(self.dir.glob("*.csv")) if self.dir.exists() else []
            try:
                for f in files:
                    self.decisions += load_csv(f)
            except ValueError as e:
                self.error = str(e)
                self.decisions = []
            if self.decisions:
                self._docs = [tokenize(f"{d.dx} {d.tx} {d.type} {d.findings[:600]}") for d in self.decisions]
                self._bm = BM25Okapi(self._docs)

    @property
    def available(self) -> bool:
        self._ensure()
        return bool(self.decisions)

    def search(self, query: str, k: int = 3) -> list[Decision]:
        self._ensure()
        if not self._bm:
            return []
        q = tokenize(query)
        scores = self._bm.get_scores(q)
        ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)[: k * 4]
        qset = set(q)
        hits = [self.decisions[i] for i in ranked if len(qset & set(self._docs[i])) >= min(2, len(qset))]
        return hits[:k]

    def base_rate(self, tx_terms: str) -> tuple[int, int] | None:
        """(overturned, total) for decisions whose treatment matches all given terms — a code-computed statistic."""
        self._ensure()
        terms = [t for t in tokenize(tx_terms) if len(t) > 2]
        if not terms or not self.decisions:
            return None
        m = [d for d in self.decisions if all(t in d.tx.lower() for t in terms)]
        return (sum(d.overturned for d in m), len(m)) if m else None
