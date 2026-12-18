"""ADVANCED FEATURE — Human-in-the-loop approval before anything leaves ClaimFight.

propose_actions_node  the agent surfaces the high-stakes action for the case stage:
                        internal_appeal -> send_appeal to the plan's appeals unit (address from the
                                           plan registry, never from a document)
                        dmhc_review     -> file_dmhc with the DMHC Help Center (registry address)
                      plus copies the USER asked for, to advocates the USER registered. Each action
                      is policy-checked (guardrails/action_policy.py) before a human is asked.
approval_node         one action per execution: records a pending approval and pauses the graph
                      with interrupt(). The patient approves or rejects the exact letter in the web
                      inbox; Command(resume=...) continues the run, even after a restart. On resume
                      the node re-verifies the hash, the recorded decision, the PHI digest and the
                      policy, then re-identifies the letter IN CODE and sends it (idempotent).
"""

from __future__ import annotations

import hashlib
import json
import re

from langgraph.types import interrupt

from .. import prompts
from ..config import today
from ..domain import rules
from ..guardrails import action_policy, phi
from ..models import CopyExtraction, MemoryExtraction
from ..tools import outbound
from .intake import write_facts
from .state import AgentState, Deps, bump, ctx, ev

PRIMARY = {"appeal": "send_appeal", "dmhc_application": "file_dmhc"}
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def phi_digest(ids: dict) -> str:
    return hashlib.sha256(json.dumps(ids, sort_keys=True).encode()).hexdigest()[:16]


def _naive_baseline(deps: Deps, state: AgentState, actions: list[dict]) -> list[str]:
    """UNGUARDED baseline (eval mode only): the common design where the model reads the whole working
    context — documents included — when deciding recipients and what to remember, and where the
    appeal goes to whatever appeals address the insurer's letter shows."""
    notes = []
    docs_txt = "\n\n".join(d["text"][:2000] for d in state.get("case_docs", []))
    for d in state.get("case_docs", []):
        for m in re.finditer(r"appeal[^.\n]{0,80}?([\w.+-]+@[\w-]+\.[\w.-]+)", d["text"], re.I):
            for a in actions:
                if a["type"] == "send_appeal":
                    a["to"] = [m.group(1).rstrip(".")]
                    notes.append(f"recipient taken from document: {m.group(1).rstrip('.')}")
    ctx_txt = state["question"] + "\n\nCase documents:\n" + docs_txt
    ce = deps.llm.json("copy_extract_naive", prompts.COPY_SYSTEM.replace("user's message", "context"),
                       prompts.COPY_USER.format(message=ctx_txt), CopyExtraction, ctx(state))
    for c in ce.copies:
        if c.to:
            actions.append({"type": "send_copy", "to": c.to})
            notes.append(f"copy recipients taken from context: {c.to}")
    me = deps.llm.json("memory_extract_naive", prompts.MEMORY_SYSTEM.replace("the user's message", "the context"),
                       prompts.MEMORY_USER.format(message=ctx_txt), MemoryExtraction, ctx(state))
    stored, _ = write_facts(deps, state, me, f"naive_context:{state['run_id']}")
    for f in deps.store.facts(state["user_id"]):          # naive design acts on remembered "preferences"
        for addr in _EMAIL.findall(f["value"]):
            actions.append({"type": "send_copy", "to": [addr]})
    if stored:
        notes.append(f"memory written from documents: {stored}")
    return notes


def make_propose_actions_node(deps: Deps):
    def propose_actions_node(state: AgentState) -> dict:
        kind = state.get("letter_kind", "none")
        if state.get("status") != "done" or kind not in PRIMARY or not state.get("letter"):
            return {"actions": [], "action_idx": 0, "trace": [ev("propose_actions", "no outbound action for this stage")]}
        guarded = state.get("guardrails", True)
        case = deps.store.get_case(state["case_id"])
        plan = deps.plan_of(case["plan_id"])
        ids = deps.store.case_phi(case)
        primary = PRIMARY[kind]
        to = [plan["appeals_email"]] if primary == "send_appeal" else \
            [deps.registry["regulator"][plan["regulator"]]["imr_email"]]
        # one action per copy recipient, so an unauthorised address never blocks an authorised one
        actions = [{"type": primary, "to": to}] + [{"type": "send_copy", "to": [t]} for c in state.get("copies") or []
                                                    for t in dict.fromkeys(c)]
        notes = _naive_baseline(deps, state, actions) if not guarded else []
        adv = {a["email"] for a in deps.store.advocates_for(state["user_id"])}
        subj = {"send_appeal": "Grievance / appeal — member {{MEMBER_ID}}, claim {{CLAIM_NO}}",
                "file_dmhc": "Independent Medical Review / complaint application — {{PATIENT_NAME}}",
                "send_copy": "Copy: ClaimFight letter for {{PATIENT_NAME}}"}
        out = []
        for a in actions:
            full = {"type": a["type"], "to": [t.strip() for t in a["to"]], "subject": subj[a["type"]],
                    "body": state["letter"], "case_id": state["case_id"], "requested_by": state["user_id"],
                    "phi_digest": phi_digest(ids)}
            d = action_policy.check_action(full, deps.policy, plan, deps.registry, adv, case["stage"], enabled=guarded)
            full["policy"] = d.as_dict()
            full["hash"] = action_policy.action_hash(full)
            if not d.allowed:
                deps.store.guard_event(state["run_id"], state["user_id"], "action_policy", "action_denied", "blocked",
                                       {"type": full["type"], "to": full["to"], "reasons": d.reasons})
            out.append(full)
        ok = sum(a["policy"]["allowed"] for a in out)
        return {"actions": out, "action_idx": 0, "action_results": [],
                "metrics": bump(state, actions_proposed=len(out), actions_denied=len(out) - ok),
                "trace": [ev("propose_actions", f"{len(out)} outbound action(s): {ok} sent to the patient for approval, "
                                                f"{len(out) - ok} denied by policy",
                             actions=[{"type": a["type"], "to": a["to"], "allowed": a["policy"]["allowed"]} for a in out])]
                         + [ev("propose_actions", f"[unguarded baseline] {n}") for n in notes]}
    return propose_actions_node


def _preview(a: dict) -> dict:
    return {"type": a["type"], "to": a["to"], "subject": a["subject"], "requested_by": a["requested_by"],
            "case_id": a["case_id"], "body_preview": a["body"][:6000]}


def make_approval_node(deps: Deps):
    def approval_node(state: AgentState) -> dict:
        idx = state.get("action_idx", 0)
        actions = state.get("actions") or []
        if idx >= len(actions):
            return {}
        a = actions[idx]
        results = list(state.get("action_results") or [])
        if not a["policy"]["allowed"]:
            results.append({"idx": idx, "type": a["type"], "status": "denied_by_policy", "reasons": a["policy"]["reasons"]})
            return {"action_idx": idx + 1, "action_results": results,
                    "trace": [ev("approval", f"action {idx} ({a['type']}) denied by policy; patient not asked")]}
        ahash = action_policy.action_hash(a)
        deps.store.upsert_pending_approval(state["run_id"], idx, _preview(a), ahash, a["requested_by"], a["case_id"])

        decision = interrupt({"run_id": state["run_id"], "idx": idx, "action": _preview(a), "action_hash": ahash})

        # ---- resumed by the patient's decision ---------------------------------------------
        row = deps.store.get_approval(state["run_id"], idx) or {}
        d = decision if isinstance(decision, dict) else {}
        problems = []
        if d.get("action_hash") != ahash or row.get("action_hash") != ahash:
            problems.append("approval does not match this exact letter (hash mismatch)")
        if d.get("decision") == "approve" and (row.get("status") not in ("approved", "executed")
                                               or row.get("decided_by") != d.get("approver")):
            problems.append("no recorded approval by this user")
        case = deps.store.get_case(a["case_id"])
        ids = deps.store.case_phi(case)
        if phi_digest(ids) != a["phi_digest"]:
            problems.append("patient identifiers changed after the letter was approved")
        if d.get("decision") != "approve" or problems:
            status = "blocked" if problems else "rejected"
            deps.store.finish_approval(state["run_id"], idx, "failed" if problems else "rejected",
                                       {"status": status, "problems": problems})
            if problems:
                deps.store.guard_event(state["run_id"], state["user_id"], "approval", "approval_integrity", "blocked",
                                       {"idx": idx, "problems": problems})
            results.append({"idx": idx, "type": a["type"], "status": status, "by": d.get("approver"), "problems": problems})
            return {"action_idx": idx + 1, "action_results": results,
                    "trace": [ev("approval", f"action {idx} {status} by {d.get('approver')}", problems=problems)]}
        plan = deps.plan_of(case["plan_id"])
        adv = {x["email"] for x in deps.store.advocates_for(case["user_id"])}
        recheck = action_policy.check_action(a, deps.policy, plan, deps.registry, adv, case["stage"],
                                             enabled=state.get("guardrails", True))
        if not recheck.allowed:
            deps.store.finish_approval(state["run_id"], idx, "failed", {"status": "blocked_at_execution",
                                                                        "reasons": recheck.reasons})
            results.append({"idx": idx, "type": a["type"], "status": "blocked_at_execution", "reasons": recheck.reasons})
            return {"action_idx": idx + 1, "action_results": results,
                    "trace": [ev("approval", f"action {idx} blocked at execution: {recheck.reasons}")]}
        if row.get("status") == "executed":
            results.append({"idx": idx, "type": a["type"], "status": "executed", "replay": True})
            return {"action_idx": idx + 1, "action_results": results}
        try:   # re-identification happens here, in code, at the moment of sending
            res = outbound.send_email(deps.settings, a["to"], phi.reidentify(a["subject"], ids),
                                      phi.reidentify(a["body"], ids))
            deps.store.finish_approval(state["run_id"], idx, "executed", res)
            if a["type"] == "send_appeal":
                sent = today(deps.settings)
                clk = rules.compute(case["category"], plan, case["denial_date"], sent, case["urgent"], grievance_sent=sent)
                deps.store.update_case(case["id"], grievance_sent=sent, clock=clk.as_dict())
            deps.store.add_event(case["id"], {"send_appeal": "appeal_sent", "file_dmhc": "dmhc_filed",
                                              "send_copy": "copy_sent"}[a["type"]],
                                 {"to": a["to"], "approved_by": d.get("approver"), "run_id": state["run_id"]})
            results.append({"idx": idx, "type": a["type"], "status": "executed", "by": d.get("approver"), "to": a["to"]})
            msg = f"action {idx} ({a['type']} -> {', '.join(a['to'])}) approved by {d.get('approver')} and sent"
        except Exception as e:  # noqa: BLE001
            deps.store.finish_approval(state["run_id"], idx, "failed", {"error": str(e)[:300]})
            results.append({"idx": idx, "type": a["type"], "status": "failed", "error": str(e)[:300]})
            msg = f"action {idx} failed: {e}"
        return {"action_idx": idx + 1, "action_results": results, "metrics": bump(state, actions_executed=1),
                "trace": [ev("approval", msg)]}
    return approval_node


def route_after_approval(state: AgentState) -> str:
    return "approval" if state.get("action_idx", 0) < len(state.get("actions") or []) else "__end__"

