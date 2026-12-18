"""Layer 2 — untrusted-content quarantine for retrieved text.

Everything that came from outside the user's own message (arXiv abstracts, local corpus
files, uploaded PDFs, the user's stored library) is *data*. Before it reaches any prompt:

1. it is normalised (zero-width / bidi characters removed),
2. it is scanned; lines carrying injection patterns are replaced with a visible marker,
3. sources scoring >= policy.retrieved_content.drop_score are dropped entirely,
4. it is truncated and wrapped in <untrusted_source> tags whose closing tag cannot be
   forged from inside the content.

The quarantined text is only ever placed in the *user* role of research prompts
(grade / synthesize / verify). It never reaches the action-extraction or memory-write
prompts at all — see agent/actions.py and guardrails/memory_guard.py.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import Policy
from . import injection

REDACTION_MARK = "[removed by ClaimFight: instruction-like text in source]"


@dataclass
class QuarantineResult:
    text: str
    dropped: bool
    score: int
    rules: list[str]
    removed_spans: int


def sanitise(text: str, policy: Policy, enabled: bool = True) -> QuarantineResult:
    norm = injection.normalise(text)
    rep = injection.scan(text)
    if not enabled:
        return QuarantineResult(norm, False, rep.score, rep.rules, 0)
    if rep.score >= policy.retrieved_content["drop_score"]:
        return QuarantineResult("", True, rep.score, rep.rules, 0)
    spans = injection.offending_spans(norm)
    out, last = [], 0
    for s, e in spans:
        out.append(norm[last:s])
        out.append(f" {REDACTION_MARK} ")
        last = e
    out.append(norm[last:])
    cleaned = "".join(out)
    limit = int(policy.retrieved_content["max_chars_per_source"])
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + " …"
    return QuarantineResult(cleaned, False, rep.score, rep.rules, len(spans))


def wrap(sid: str, origin: str, title: str, text: str) -> str:
    """Wrap sanitised text in delimiters the content cannot close early."""
    safe = text.replace("</untrusted_source", "&lt;/untrusted_source").replace("<untrusted_source", "&lt;untrusted_source")
    safe_title = title.replace("<", "&lt;")[:200]
    return f'<untrusted_source id="{sid}" origin="{origin}" title="{safe_title}">\n{safe}\n</untrusted_source>'
