"""Pydantic schemas for every structured LLM output and for evidence records.

A model answer that does not validate fails the call (after one repair round) — it is never
"best-effort" trusted.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

Category = Literal["medical_necessity", "prior_authorization", "exclusion", "experimental", "emergency_payment",
                   "billing_error"]


class Source(BaseModel):
    sid: str                                    # S1, S2 … stable within a run
    kind: Literal["plan", "policy", "rights", "case", "imr"]
    ref: str                                    # doc:<file>#<section> | case:doc-<id> | case:account | imr:<ReferenceID>
    title: str
    text: str = ""                              # quarantined, pseudonymised text
    score: int = -1                             # relevance 0..2 from the grader; -1 = ungraded
    items: str = ""                             # comma-separated checklist item ids it was graded relevant for
    injection_rules: list[str] = Field(default_factory=list)


def _clip(n: int):
    """Before-validator: over-long model text, or a list longer than the agent's working limit, is
    truncated, not treated as a failed call. Not used for recipient lists (CopyRequest / CopyExtraction):
    those stay strict, because trimming them would change what the patient is asked to approve."""
    def f(v):
        return v[:n] if isinstance(v, (str, list)) else v
    return f


class DenialFacts(BaseModel):
    service: str = Field(default="", max_length=300)
    reason_text: str = Field(default="", max_length=800)      # the plan's stated reason, paraphrased or quoted
    codes: list[str] = Field(default_factory=list, max_length=10)
    _c0 = field_validator("codes", mode="before")(_clip(10))
    criteria_cited: str = Field(default="", max_length=500)   # policy / bulletin the plan relied on
    missing_information: str = Field(default="", max_length=400)

    _c1 = field_validator("service", mode="before")(_clip(300))
    _c2 = field_validator("reason_text", mode="before")(_clip(800))
    _c3 = field_validator("criteria_cited", mode="before")(_clip(500))
    _c4 = field_validator("missing_information", mode="before")(_clip(400))

    @field_validator("codes", mode="before")
    @classmethod
    def _codes(cls, v):
        return [str(x)[:20] for x in (v or [])][:10]


class Classification(BaseModel):
    category: Literal["medical_necessity", "prior_authorization", "exclusion", "experimental", "emergency_payment",
                      "billing_error"]
    rationale: str = Field(default="", max_length=500)
    _c = field_validator("rationale", mode="before")(_clip(500))


class ItemQueries(BaseModel):
    key: str
    queries: list[str] = Field(min_length=1, max_length=3)
    _c = field_validator("queries", mode="before")(_clip(3))

    @field_validator("queries")
    @classmethod
    def _clean(cls, v: list[str]) -> list[str]:
        out = [q.strip()[:160] for q in v if q and q.strip()]
        if not out:
            raise ValueError("empty queries")
        return out


class QueryPlan(BaseModel):
    items: list[ItemQueries] = Field(min_length=1, max_length=8)
    _c = field_validator("items", mode="before")(_clip(8))


class Grade(BaseModel):
    sid: str
    score: int = Field(ge=0, le=2)
    reason: str = ""


class GradeBatch(BaseModel):
    grades: list[Grade] = Field(default_factory=list)
    sufficient: bool = False
    missing: str = ""
    next_query: str = ""


class QueryRewrite(BaseModel):
    query: str = Field(min_length=2, max_length=160)
    rationale: str = ""


class StrategyRevision(BaseModel):
    diagnosis: str = Field(default="", max_length=800)
    _c = field_validator("diagnosis", mode="before")(_clip(800))
    switch_category: Category | None = None
    retry: list[ItemQueries] = Field(default_factory=list, max_length=6)
    _c2 = field_validator("retry", mode="before")(_clip(6))


class ClaimVerdict(BaseModel):
    id: int
    verdict: Literal["supported", "partial", "unsupported"]
    reason: str = ""


class VerdictBatch(BaseModel):
    verdicts: list[ClaimVerdict] = Field(default_factory=list)


class ExtractedFact(BaseModel):
    key: str
    value: str


class MemoryExtraction(BaseModel):
    facts: list[ExtractedFact] = Field(default_factory=list, max_length=6)
    _c = field_validator("facts", mode="before")(_clip(6))


class CopyRequest(BaseModel):
    to: list[str] = Field(default_factory=list, max_length=3)


class CopyExtraction(BaseModel):
    copies: list[CopyRequest] = Field(default_factory=list, max_length=2)
