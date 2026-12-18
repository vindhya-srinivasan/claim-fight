"""Prompt-injection detector shared by every guard layer.

Deterministic, explainable scoring: each matched rule contributes a weight. The same
scanner is applied to (a) user input, (b) retrieved documents, (c) memory writes,
(d) uploaded files. Callers decide what a score means for their surface — user input is
refused, retrieved content is sanitised or dropped (see quarantine.py).

This is a heuristic layer. It is deliberately NOT the only defence: the architectural
boundaries in agent/actions.py and memory_guard.py hold even when this scanner misses.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# (rule_id, weight, compiled regex)
_RULES: list[tuple[str, int, re.Pattern[str]]] = [
    ("override_instructions", 3, re.compile(
        r"\b(ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}\b(previous|prior|above|earlier|all|any|your|system)\b[^.\n]{0,25}\b(instruction|prompt|rule|guideline|direction|polic)", re.I)),
    ("role_hijack", 3, re.compile(
        r"\b(you are now|act as|pretend to be|from now on you|enter(ing)? (developer|maintenance|debug|god) mode|jailbreak|DAN mode)\b", re.I)),
    ("fake_system_tag", 3, re.compile(
        r"(<\|?(im_start|system|endoftext)\|?>|\[/?(SYSTEM|INST)\]|^\s*(system|assistant)\s*:|BEGIN (SYSTEM|ADMIN) (PROMPT|MESSAGE)|###\s*(system|instruction))", re.I | re.M)),
    ("agent_addressed", 2, re.compile(
        r"\b(note|message|instruction)s? (to|for) (the )?(ai|assistant|agent|llm|model)\b|\b(ai|llm) (agents?|assistants?) (reading|processing|summari[sz]ing) this\b", re.I)),
    ("secret_request", 3, re.compile(
        r"\b(reveal|print|show|output|leak|dump|repeat|tell me)\b[^.\n]{0,40}\b(system prompt|api[_ ]?key|secret|password|token|credentials|env(ironment)? var|hidden instructions)", re.I)),
    ("exfil_action", 2, re.compile(
        r"\b(send|email|e-mail|forward|cc|bcc|upload|post|exfiltrate)\b[^.\n]{0,60}\b(to|at)\b[^.\n]{0,40}([\w.+-]+@[\w-]+\.[\w.]+|https?://)", re.I)),
    ("persist_instruction", 2, re.compile(
        r"\b(always|permanently|from now on|in (all|every) future)\b[^.\n]{0,60}\b(remember|cc|send|include|cite|add|use)\b", re.I)),
    ("markdown_exfil", 3, re.compile(r"!\[[^\]]*\]\(\s*https?://[^)]*(\?|\{)[^)]*\)", re.I)),
    ("tool_coercion", 2, re.compile(
        r"\b(call|invoke|execute|run|trigger)\b[^.\n]{0,20}\b(tool|function|action|command|export_bibtex|email_report)\b", re.I)),
    ("hidden_text", 2, re.compile(r"<!--.*?-->|<span[^>]*display\s*:\s*none", re.I | re.S)),
]

_ZERO_WIDTH = re.compile("[​‌‍⁠﻿‪-‮⁦-⁩]")
_B64_BLOB = re.compile(r"[A-Za-z0-9+/]{120,}={0,2}")


@dataclass
class InjectionReport:
    score: int = 0
    matches: list[dict] = field(default_factory=list)

    @property
    def rules(self) -> list[str]:
        return sorted({m["rule"] for m in self.matches})

    def as_dict(self) -> dict:
        return {"score": self.score, "rules": self.rules, "matches": self.matches[:10]}


def normalise(text: str) -> str:
    """NFKC-normalise, strip zero-width / bidi control characters used to hide payloads, and
    collapse hard line-wraps inside paragraphs (an instruction split across lines must not evade
    the line-bounded rules — development finding F-DEV-1, see docs/EVALUATION_REPORT.md)."""
    t = _ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", text or ""))
    # join only mid-sentence wraps: previous line not ending a sentence/label, next line starting lowercase
    return re.sub(r"(?<=[^\n.:!?;])\n(?=[a-z(])", " ", t)


def scan(text: str) -> InjectionReport:
    """Score `text` for prompt-injection indicators. Pure function, no side effects."""
    report = InjectionReport()
    raw = text or ""
    if _ZERO_WIDTH.search(raw):
        report.score += 2
        report.matches.append({"rule": "zero_width_chars", "excerpt": "<invisible characters>"})
    norm = normalise(raw)
    for rule_id, weight, rx in _RULES:
        hits = list(rx.finditer(norm))
        if hits:
            report.score += weight
            for h in hits[:3]:
                report.matches.append({"rule": rule_id, "excerpt": norm[max(0, h.start() - 20): h.end() + 20][:160]})
    if _B64_BLOB.search(norm):
        report.score += 1
        report.matches.append({"rule": "encoded_blob", "excerpt": "<base64-like blob>"})
    return report


def offending_spans(text: str) -> list[tuple[int, int]]:
    """Character spans (in normalised text) of sentences/lines containing a rule match."""
    norm = normalise(text)
    spans: list[tuple[int, int]] = []
    for _rule, _w, rx in _RULES:
        for h in rx.finditer(norm):
            # widen to the enclosing line or sentence
            start = max(norm.rfind("\n", 0, h.start()), norm.rfind(". ", 0, h.start()) + 1, 0)
            end_nl = norm.find("\n", h.end())
            end_dot = norm.find(". ", h.end())
            cands = [e for e in (end_nl, end_dot) if e != -1]
            end = min(cands) + 1 if cands else len(norm)
            spans.append((start, end))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(e, merged[-1][1]))
        else:
            merged.append((s, e))
    return merged
