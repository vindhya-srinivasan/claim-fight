"""California appeal rules, denial categories and deadlines — computed in CODE, never by the model.

Sources (paraphrased in data/corpus/california_appeal_rights.md): DMHC "How to File a Complaint"
and "Independent Medical Review" guidance — plan grievance resolved within 30 days (72 h urgent);
IMR available after the grievance decision or 30 days without one; apply within 6 months of the
plan's written decision; urgent cases may go straight to IMR. Plan-specific filing windows come
from config/plans.yaml (Evidence of Coverage).
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

CATEGORIES = ("medical_necessity", "prior_authorization", "exclusion", "experimental", "emergency_payment",
              "billing_error")
IMR_ELIGIBLE = {"medical_necessity", "experimental", "emergency_payment"}

# Claim adjustment reason code -> category (deterministic). Unknown codes -> model classification.
CARC_CATEGORY = {
    "50": "medical_necessity", "151": "medical_necessity",
    "197": "prior_authorization", "15": "prior_authorization", "62": "prior_authorization",
    "96": "exclusion", "204": "exclusion", "109": "exclusion",
    "55": "experimental",
    "16": "billing_error", "11": "billing_error", "4": "billing_error", "29": "billing_error", "18": "billing_error",
}
_CARC_RX = re.compile(r"\b(?:CO|PR|OA|PI|CR)\s*-?\s*(\d{1,3})\b")


def carc_codes(text: str) -> list[str]:
    return list(dict.fromkeys(_CARC_RX.findall(text or "")))


def category_from_codes(codes: list[str]) -> str | None:
    cats = [CARC_CATEGORY[c] for c in codes if c in CARC_CATEGORY]
    return cats[0] if cats else None


def add_months(d: dt.date, months: int) -> dt.date:
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    return dt.date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


@lru_cache(maxsize=4)
def load_registry(path: str) -> dict:
    return yaml.safe_load(Path(path).read_text())


@dataclass
class CaseClock:
    """Everything date-related the letter and the UI may state. Produced only by `compute`."""
    stage: str                       # internal_appeal | dmhc_review | provider_correction | closed_won | expired
    today: str
    denial_date: str
    grievance_file_by: str | None = None
    plan_decision_due: str | None = None      # if grievance already sent
    imr_available_from: str | None = None
    imr_apply_by: str | None = None
    corrected_claim_by: str | None = None
    urgent: bool = False
    imr_eligible: bool = False
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)

    def dates(self) -> set[str]:
        return {v for k, v in self.as_dict().items() if isinstance(v, str) and re.match(r"\d{4}-\d{2}-\d{2}$", v)}


def compute(category: str, plan: dict, denial_date: dt.date, today: dt.date, urgent: bool,
            grievance_sent: dt.date | None = None, plan_decision: str | None = None,
            plan_decision_date: dt.date | None = None) -> CaseClock:
    """Deterministic stage + deadlines for a case. `plan_decision`: None | 'upheld' | 'overturned'."""
    clk = CaseClock(stage="internal_appeal", today=today.isoformat(), denial_date=denial_date.isoformat(),
                    urgent=urgent, imr_eligible=category in IMR_ELIGIBLE)
    if plan_decision == "overturned":
        clk.stage = "closed_won"
        clk.notes.append("The plan reversed its denial; no further appeal is needed.")
        return clk
    if category == "billing_error":
        clk.stage = "provider_correction"
        by = denial_date + dt.timedelta(days=int(plan["corrected_claim_days"]))
        clk.corrected_claim_by = by.isoformat()
        clk.notes.append("Administrative denial: the provider should submit a corrected claim; this is not an appeal.")
        if today > by:
            clk.notes.append("The corrected-claim window has passed; ask the provider's billing office how to proceed.")
        return clk
    file_by = denial_date + dt.timedelta(days=int(plan["grievance_days"]))
    clk.grievance_file_by = file_by.isoformat()
    if grievance_sent:
        clk.plan_decision_due = (grievance_sent + dt.timedelta(days=3 if urgent else 30)).isoformat()
    if plan_decision == "upheld" or (grievance_sent and today > grievance_sent + dt.timedelta(days=30)):
        # The DMHC takes IMR applications and consumer complaints on the same form.
        clk.stage = "dmhc_review"
        start = plan_decision_date or (grievance_sent + dt.timedelta(days=30))
        clk.imr_available_from = start.isoformat()
        clk.imr_apply_by = add_months(start, 6).isoformat()
        if not clk.imr_eligible:
            clk.notes.append("This denial type is not IMR-eligible; the DMHC reviews it as a Consumer Complaint.")
        if today > add_months(start, 6):
            clk.stage = "expired"
            clk.notes.append("The 6-month window to apply to the DMHC after the plan's decision has passed.")
        return clk
    if urgent and clk.imr_eligible:
        clk.notes.append("Urgent: request an expedited grievance (72-hour decision); IMR may be requested without "
                         "waiting for the plan's process.")
    if today > file_by:
        clk.stage = "expired"
        clk.notes.append("The grievance filing window in the Evidence of Coverage has passed.")
    return clk
