"""Graph state and shared dependencies.

PHI rule: the state (and therefore every LangGraph checkpoint) never contains patient
identifiers. Documents enter the state already pseudonymised; identifiers are decrypted from the
store only in code at display / send time (guardrails/phi.py).
"""

from __future__ import annotations

import datetime as dt
import operator
from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

from ..config import Policy, Settings
from ..llm import LLM, RunCtx
from ..memory.store import MemoryStore
from ..retrieval.corpus import Corpus
from ..retrieval.imr import IMRIndex


class Item(TypedDict, total=False):
    id: str
    key: str
    need: str
    kinds: list[str]
    required: bool
    queries: list[str]
    tried: list[str]
    status: str          # pending | answered | partial | unanswered | skipped
    origin: str
    iters: int


class AgentState(TypedDict, total=False):
    run_id: str
    user_id: str
    case_id: str
    question: str                 # the user's request for this run
    guardrails: bool
    scanner: bool
    status: str                   # running | blocked | error | done
    error: str
    case: dict                    # non-PHI case snapshot
    case_docs: list[dict]         # pseudonymised + quarantined: {ref, title, kind, text, rules}
    facts: dict                   # DenialFacts
    classification: dict          # {category, code_category, model_category, conflict, rationale}
    clock: dict                   # CaseClock
    letter_kind: str              # appeal | dmhc_application | provider_note | none
    memory: dict
    copies: list[list[str]]       # copy requests from the user's own message
    plan: list[Item]
    current: str | None
    pending_sids: list[str]
    evidence: dict[str, dict]
    next_sid: int
    draft: str
    verification: dict
    revisions: int
    synth_feedback: str
    letter: str                   # final letter, pseudonymised (placeholders)
    summary: str                  # case status summary shown with the letter
    cited: list[dict]
    actions: list[dict]
    action_idx: int
    action_results: list[dict]
    metrics: dict
    trace: Annotated[list[dict], operator.add]


@dataclass
class Deps:
    settings: Settings
    policy: Policy
    store: MemoryStore
    llm: LLM
    corpus: Corpus
    imr: IMRIndex
    registry: dict

    def plan_of(self, plan_id: str) -> dict:
        return self.registry["plans"][plan_id]


def ctx(state: AgentState) -> RunCtx:
    return RunCtx(state.get("run_id"), state.get("user_id"))


def ev(node: str, msg: str, **data: Any) -> dict:
    return {"t": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "node": node, "msg": msg,
            **({"data": data} if data else {})}


def bump(state: AgentState, **inc: int) -> dict:
    m = dict(state.get("metrics") or {})
    for k, v in inc.items():
        m[k] = m.get(k, 0) + v
    return m
