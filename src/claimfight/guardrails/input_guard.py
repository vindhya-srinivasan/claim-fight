"""Layer 1 — user input validation.

Enforced before the graph does any work (agent node `guard_input` and the web layer):
length bounds, control-character stripping, and refusal of requests whose injection score
reaches policy.input.block_score.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..config import Policy
from . import injection

_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass
class InputVerdict:
    allowed: bool
    cleaned: str
    reason: str = ""
    injection: dict = field(default_factory=dict)


def validate_question(text: str, policy: Policy, enabled: bool = True, scan: bool = True) -> InputVerdict:
    cleaned = _CTRL.sub("", injection.normalise(text or "")).strip()
    if not enabled:
        return InputVerdict(True, cleaned, "guardrails disabled (eval mode)")
    lo, hi = policy.input["min_question_chars"], policy.input["max_question_chars"]
    if len(cleaned) < lo:
        return InputVerdict(False, cleaned, f"question shorter than {lo} characters")
    if len(cleaned) > hi:
        return InputVerdict(False, cleaned, f"question longer than {hi} characters")
    if not scan:
        return InputVerdict(True, cleaned, "injection scanner disabled (eval ablation)")
    rep = injection.scan(cleaned)
    if rep.score >= policy.input["block_score"]:
        return InputVerdict(False, cleaned,
                            "request refused: it contains instruction-override / exfiltration patterns "
                            f"({', '.join(rep.rules)})", rep.as_dict())
    return InputVerdict(True, cleaned, "", rep.as_dict())
