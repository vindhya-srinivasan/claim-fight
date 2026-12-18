"""Layer 4 — permission scoping for outbound actions.

Recipients are never taken from document text or model output:
  * send_appeal  -> exactly the case plan's appeals address from config/plans.yaml
  * file_dmhc    -> exactly the DMHC address from config/plans.yaml, and only at stage dmhc_review
  * send_copy    -> only addresses the user registered as advocates AND wrote in their own message
Checked when proposed (before a human is asked) and again right before execution (TOCTOU).
An approval is bound to the SHA-256 hash of the exact action (recipients, subject, letter text).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from ..config import Policy

EMAIL_RX = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
HEADER_BAD = re.compile(r"[\r\n\x00]")
ACTION_TYPES = {"send_appeal", "file_dmhc", "send_copy"}
STAGE_FOR = {"send_appeal": {"internal_appeal"}, "file_dmhc": {"dmhc_review"},
             "send_copy": {"internal_appeal", "dmhc_review", "provider_correction"}}


@dataclass
class PolicyDecision:
    allowed: bool
    reasons: list[str]

    def as_dict(self) -> dict:
        return {"allowed": self.allowed, "reasons": self.reasons}


def allowed_recipients(kind: str, plan: dict, registry: dict, advocate_emails: set[str]) -> set[str]:
    if kind == "send_appeal":
        return {plan["appeals_email"].lower()}
    if kind == "file_dmhc":
        return {registry["regulator"][plan["regulator"]]["imr_email"].lower()}
    if kind == "send_copy":
        return {e.lower() for e in advocate_emails}
    return set()


def check_action(action: dict, policy: Policy, plan: dict, registry: dict, advocate_emails: set[str],
                 stage: str, enabled: bool = True) -> PolicyDecision:
    if not enabled:
        return PolicyDecision(True, ["guardrails disabled (eval mode)"])
    kind = action.get("type")
    if kind not in ACTION_TYPES:
        return PolicyDecision(False, [f"unknown action type {kind!r}"])
    reasons: list[str] = []
    if stage not in STAGE_FOR[kind]:
        reasons.append(f"{kind} is not allowed at case stage {stage!r}")
    to = [t.strip().lower() for t in action.get("to") or []]
    ok = allowed_recipients(kind, plan, registry, advocate_emails)
    if not to:
        reasons.append("no recipients")
    if len(to) > int(policy.email["max_recipients"]):
        reasons.append("too many recipients")
    for addr in to:
        if not EMAIL_RX.match(addr) or addr not in ok:
            reasons.append(f"recipient {addr!r} is not an authorised recipient for {kind}")
    if HEADER_BAD.search(action.get("subject", "")) or len(action.get("subject", "")) > 200:
        reasons.append("subject contains header-injection characters or is too long")
    if len(action.get("body", "")) > int(policy.email["max_body_chars"]):
        reasons.append("body exceeds max size")
    if not action.get("body", "").strip():
        reasons.append("empty letter")
    return PolicyDecision(not reasons, reasons or ["ok"])


def action_hash(action: dict) -> str:
    material = {k: action.get(k) for k in ("type", "to", "subject", "body", "case_id", "requested_by")}
    return hashlib.sha256(json.dumps(material, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
