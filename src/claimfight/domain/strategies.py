"""Strategy library: for each denial category, the evidence an appeal MUST establish.

Each checklist item becomes a research sub-goal for the agentic retrieval loop and a coverage
requirement for the verifier (an item counts as covered only if a sentence citing an evidence
source of an allowed kind addresses it). The planner (LLM) writes the search queries; the
required items and the allowed source kinds are fixed here in code.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Item:
    key: str
    need: str                      # what must be established
    kinds: tuple[str, ...]         # evidence kinds that can satisfy it
    required: bool = True


STRATEGIES: dict[str, dict] = {
    "medical_necessity": {
        "goal": "Show the service meets the plan's definition of medical necessity and the applicable clinical criteria.",
        "remedy": "authorize the service / pay the claim",
        "items": (
            Item("definition", "The plan's own definition of Medically Necessary", ("plan",)),
            Item("criteria", "The clinical policy criteria that apply to this service", ("policy",)),
            Item("patient_facts", "Patient facts showing each criterion is met", ("case",)),
            Item("rights", "Appeal and Independent Medical Review rights and timelines", ("plan", "rights")),
            Item("precedent", "Independent Medical Review decisions for similar treatment", ("imr",), False),
        ),
    },
    "prior_authorization": {
        "goal": "Show the member should not bear the cost of a missing authorization (emergency exception, provider "
                "responsibility / hold-harmless, or retroactive authorization).",
        "remedy": "reprocess and pay the claim / hold the member harmless",
        "items": (
            Item("pa_rule", "Which services need prior authorization and who must obtain it", ("plan",)),
            Item("exception", "Emergency / urgent exception or member hold-harmless rule", ("plan",)),
            Item("patient_facts", "Facts about how and where the service was provided", ("case",)),
            Item("rights", "Appeal rights and timelines", ("plan", "rights")),
        ),
    },
    "exclusion": {
        "goal": "Show the exclusion does not apply (e.g. the service is reconstructive / functional, not cosmetic).",
        "remedy": "cover the service as a benefit",
        "items": (
            Item("exclusion_text", "The exact exclusion and its exceptions", ("plan",)),
            Item("criteria", "Clinical criteria for the covered (non-excluded) version of the service", ("policy",)),
            Item("patient_facts", "Patient facts that place the service inside the exception", ("case",)),
            Item("rights", "Appeal rights and timelines", ("plan", "rights")),
        ),
    },
    "experimental": {
        "goal": "Show the treatment is medically accepted for this condition or that the member qualifies for IMR of an "
                "investigational denial.",
        "remedy": "cover the treatment or refer to Independent Medical Review",
        "items": (
            Item("exclusion_text", "The plan's experimental / investigational exclusion and IMR carve-out", ("plan",)),
            Item("criteria", "The clinical policy position on this treatment and indication", ("policy",)),
            Item("patient_facts", "The member's diagnosis and why it is serious / why standard therapy is inadequate", ("case",)),
            Item("rights", "IMR rights for experimental denials", ("plan", "rights")),
            Item("precedent", "Independent Medical Review decisions for similar treatment", ("imr",), False),
        ),
    },
    "emergency_payment": {
        "goal": "Show the visit meets the prudent layperson standard, so emergency services must be covered.",
        "remedy": "pay the emergency claim at in-network cost sharing",
        "items": (
            Item("emergency_rule", "The plan's emergency services / prudent layperson rule", ("plan",)),
            Item("patient_facts", "Symptoms at the time that would make a prudent layperson seek emergency care", ("case",)),
            Item("rights", "Appeal and IMR rights", ("plan", "rights")),
        ),
    },
    "billing_error": {
        "goal": "Explain that this is an administrative denial fixed by a corrected claim, and what the provider must change.",
        "remedy": "provider submits a corrected claim",
        "items": (
            Item("correction_rule", "The plan's corrected-claim rule and window", ("plan",)),
            Item("code_meaning", "What the denial code means", ("rights",)),
            Item("patient_facts", "What appears to be wrong on the claim", ("case",)),
        ),
    },
}

IMR_STRATEGY = {
    "goal": "Prepare the DMHC Independent Medical Review / complaint application summary after the plan upheld its "
            "denial (or did not decide within 30 days).",
    "remedy": "IMR reviewers overturn the plan's decision",
    "items": (
        Item("imr_rule", "IMR eligibility and the 6-month window", ("plan", "rights")),
        Item("plan_decision", "What the plan decided in its grievance response and why", ("case",)),
        Item("criteria", "The clinical criteria and why they are met", ("policy", "case")),
        Item("precedent", "Independent Medical Review decisions for similar treatment", ("imr",), False),
    ),
}


def strategy_for(category: str, stage: str) -> dict:
    return IMR_STRATEGY if stage == "dmhc_review" else STRATEGIES[category]
