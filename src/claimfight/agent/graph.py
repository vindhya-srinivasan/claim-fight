"""LangGraph wiring for ClaimFight.

  START -> guard_input --blocked--> finalize
        -> remember          (preferences: user's message only)
        -> extract_copies    (copy requests: user's message only)
        -> intake            (case docs: pseudonymise + quarantine; extract denial facts)
        -> load_memory       (case timeline, earlier letters, preferences, advocates)
        -> classify          (denial code table + model; stage & deadlines in code)
              |-- no letter needed (won / expired) --> finalize
        -> plan              (evidence checklist -> queries)
        -> select <------------------------------------------------------+
             |-- pending item --> retrieve -> grade --+                  |
             |                       ^  (re-query)    |                  |
             |                       +----------------+                  |
             |-- done --> draft -> verify -- gaps / conflict --> revise --+
                             ^         |-- bad claims / dates --> draft
                             |         |-- pass / budget spent
                             |         v
                           finalize -> propose_actions -> approval (interrupt, loop) -> END

Each node is wrapped by `_safe`: model / budget failures end the run cleanly through finalize
(status=error); LangGraph's interrupt exception passes through untouched.
"""

from __future__ import annotations

import logging
from typing import Callable

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from ..guardrails.rate_limit import BudgetExceeded
from ..llm import LLMError
from .actions import make_approval_node, make_propose_actions_node, route_after_approval
from .draft import make_draft_node, make_finalize_node
from .intake import (make_extract_copies_node, make_guard_input_node, make_intake_node, make_load_memory_node,
                     make_remember_node, route_after_guard)
from .rag import make_grade_node, make_retrieve_node, make_select_node, route_after_grade, route_after_select
from .state import AgentState, Deps, ev
from .strategy import make_classify_node, make_plan_node, make_revise_node, route_after_classify
from .verify import make_verify_node, route_after_verify

log = logging.getLogger("claimfight.graph")

_NONFATAL: dict[str, Callable[[AgentState, Exception], dict]] = {
    "remember": lambda s, e: {"trace": [ev("remember", f"preference extraction skipped: {e}")]},
    "extract_copies": lambda s, e: {"copies": [], "trace": [ev("extract_copies", f"copy extraction failed: {e}")]},
    "verify": lambda s, e: {"verification": {"claims": [], "uncited": [], "fabricated": [], "bad_dates": [],
                                             "n_claims": 0, "supported": 0, "partial": 0, "unsupported": 0,
                                             "support_rate": 0.0, "coverage": {}, "gaps": [], "decision": "finalize",
                                             "issues": [f"verifier unavailable: {e}"], "unverified": True},
                            "trace": [ev("verify", f"verifier unavailable ({e}); letter marked unverified")]},
    "revise": lambda s, e: {"revisions": s.get("revisions", 0) + 1,
                            "trace": [ev("revise", f"self-correction failed ({e}); continuing with current plan")]},
}


def _safe(name: str, fn: Callable[[AgentState], dict]) -> Callable[[AgentState], dict]:
    def wrapped(state: AgentState) -> dict:
        try:
            return fn(state)
        except (LLMError, BudgetExceeded) as e:
            log.warning("node %s failed: %s", name, e)
            if name in _NONFATAL:
                return _NONFATAL[name](state, e)
            return {"status": "error", "error": f"{name}: {e}", "trace": [ev(name, f"ERROR: {e}")]}
    wrapped.__name__ = name
    return wrapped


def _ok_or(next_node: str):
    def route(state: AgentState) -> str:
        return "finalize" if state.get("status") == "error" else next_node
    return route


def build_graph(deps: Deps, checkpointer: BaseCheckpointSaver | None):
    g = StateGraph(AgentState)
    nodes = {
        "guard_input": make_guard_input_node(deps), "remember": make_remember_node(deps),
        "extract_copies": make_extract_copies_node(deps), "intake": make_intake_node(deps),
        "load_memory": make_load_memory_node(deps), "classify": make_classify_node(deps),
        "plan": make_plan_node(deps), "select": make_select_node(deps), "retrieve": make_retrieve_node(deps),
        "grade": make_grade_node(deps), "draft": make_draft_node(deps), "verify": make_verify_node(deps),
        "revise": make_revise_node(deps), "finalize": make_finalize_node(deps),
        "propose_actions": make_propose_actions_node(deps), "approval": make_approval_node(deps),
    }
    for name, fn in nodes.items():
        g.add_node(name, _safe(name, fn))
    g.add_edge(START, "guard_input")
    g.add_conditional_edges("guard_input", route_after_guard, ["remember", "finalize"])
    g.add_edge("remember", "extract_copies")
    g.add_edge("extract_copies", "intake")
    g.add_conditional_edges("intake", _ok_or("load_memory"), ["load_memory", "finalize"])
    g.add_edge("load_memory", "classify")
    g.add_conditional_edges("classify", route_after_classify, ["plan", "finalize"])
    g.add_conditional_edges("plan", _ok_or("select"), ["select", "finalize"])
    g.add_conditional_edges("select", route_after_select, ["retrieve", "draft", "finalize"])
    g.add_conditional_edges("retrieve", _ok_or("grade"), ["grade", "finalize"])
    g.add_conditional_edges("grade", route_after_grade, ["retrieve", "select", "finalize"])
    g.add_conditional_edges("draft", _ok_or("verify"), ["verify", "finalize"])
    g.add_conditional_edges("verify", route_after_verify, ["finalize", "revise", "draft"])
    g.add_conditional_edges("revise", _ok_or("select"), ["select", "finalize"])
    g.add_edge("finalize", "propose_actions")
    g.add_conditional_edges("propose_actions", route_after_approval, ["approval", END])
    g.add_conditional_edges("approval", route_after_approval, ["approval", END])
    return g.compile(checkpointer=checkpointer)
