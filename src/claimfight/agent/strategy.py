"""ADVANCED FEATURE — Multi-step planning with self-correction.

classify_node  two independent signals decide the denial category: the claim adjustment reason
               code (deterministic table, domain/rules.py) and the model reading the plan's stated
               reason. Disagreement is recorded as a conflict the verifier can act on. Stage and
               every deadline are then computed in code (domain/rules.compute).
plan_node      turns the category's evidence checklist (domain/strategies.py, fixed in code) into a
               research plan: the model writes search queries per checklist item.
revise_node    when the verifier rejects the draft, the model diagnoses why and may SWITCH THE
               STRATEGY (e.g. "medical necessity" -> "emergency payment" when the evidence shows an
               ER visit) or re-query unanswered items. Code validates the switch, recomputes the
               deadlines and rebuilds the checklist; the loop is bounded by max_revisions.
"""

from __future__ import annotations

import datetime as dt

from .. import prompts
from ..config import today
from ..domain import rules
from ..domain.strategies import strategy_for
from ..models import Classification, QueryPlan, StrategyRevision
from .state import AgentState, Deps, Item, bump, ctx, ev

LETTER_KIND = {"internal_appeal": "appeal", "dmhc_review": "dmhc_application", "provider_correction": "provider_note"}


def _d(s: str | None) -> dt.date | None:
    return dt.date.fromisoformat(s) if s else None


def compute_clock(deps: Deps, state: AgentState, category: str) -> rules.CaseClock:
    c = state["case"]
    return rules.compute(category, deps.plan_of(c["plan_id"]), _d(c["denial_date"]), today(deps.settings),
                         bool(c["urgent"]), _d(c.get("grievance_sent")), c.get("plan_decision"),
                         _d(c.get("plan_decision_date")))


def build_items(category: str, stage: str, queries: dict[str, list[str]], origin: str, imr_available: bool) -> list[Item]:
    items: list[Item] = []
    for i, it in enumerate(strategy_for(category, stage)["items"], start=1):
        status = "pending"
        if "imr" in it.kinds and not imr_available:
            status = "skipped"
        items.append(Item(id=f"i{i}", key=it.key, need=it.need, kinds=list(it.kinds), required=it.required,
                          queries=queries.get(it.key) or [it.need], tried=[], status=status, origin=origin, iters=0))
    return items


def make_classify_node(deps: Deps):
    def classify_node(state: AgentState) -> dict:
        f = state.get("facts") or {}
        code_cat = rules.category_from_codes(f.get("codes", []))
        account = next((d["text"] for d in state.get("case_docs", []) if d["ref"] == "case:account"), "")
        cl = deps.llm.json("classify", prompts.CLASSIFY_SYSTEM,
                           prompts.CLASSIFY_USER.format(service=f.get("service") or state["case"]["service"],
                                                        reason=f.get("reason_text") or "(not stated)",
                                                        codes=f.get("codes") or "none", account=account[:1200]),
                           Classification, ctx(state))
        category = code_cat or cl.category      # the deterministic code signal wins when present
        conflict = bool(code_cat and code_cat != cl.category)
        clock = compute_clock(deps, state, category)
        kind = LETTER_KIND.get(clock.stage, "none")
        return {"classification": {"category": category, "code_category": code_cat, "model_category": cl.category,
                                   "conflict": conflict, "rationale": cl.rationale[:300]},
                "clock": clock.as_dict(), "letter_kind": kind,
                "metrics": bump(state, classification_conflicts=int(conflict)),
                "trace": [ev("classify", f"category={category} (code: {code_cat or '—'}, model: {cl.category}"
                                         f"{', CONFLICT' if conflict else ''}); stage={clock.stage}; letter={kind}",
                             deadlines={k: v for k, v in clock.as_dict().items() if k.endswith(("_by", "_due", "_from"))
                                        and v}, notes=clock.notes)]}
    return classify_node


def route_after_classify(state: AgentState) -> str:
    if state.get("status") == "error" or state.get("letter_kind") == "none":
        return "finalize"
    return "plan"


def make_plan_node(deps: Deps):
    def plan_node(state: AgentState) -> dict:
        cat, stage = state["classification"]["category"], state["clock"]["stage"]
        strat = strategy_for(cat, stage)
        f = state.get("facts") or {}
        listing = "\n".join(f"- {it.key}: {it.need}" for it in strat["items"])
        qp = deps.llm.json("plan", prompts.PLAN_SYSTEM,
                           prompts.PLAN_USER.format(service=f.get("service") or state["case"]["service"], category=cat,
                                                    reason=f.get("reason_text") or "(not stated)",
                                                    criteria=f.get("criteria_cited") or "(none)", goal=strat["goal"],
                                                    items=listing), QueryPlan, ctx(state))
        items = build_items(cat, stage, {q.key: q.queries for q in qp.items}, "initial", deps.imr.available)
        return {"plan": items, "metrics": bump(state, plan_items=len(items)),
                "trace": [ev("plan", f"strategy for {cat} at stage {stage}: {len(items)} evidence item(s)",
                             items=[{"id": i["id"], "key": i["key"], "queries": i["queries"], "status": i["status"]}
                                    for i in items])]}
    return plan_node


def make_revise_node(deps: Deps):
    def revise_node(state: AgentState) -> dict:
        cl = dict(state["classification"])
        ver = state.get("verification") or {}
        f = state.get("facts") or {}
        plan_txt = "\n".join(f"{i['id']} {i['key']} [{i['status']}] {i['need']} | tried: {i.get('tried', [])}"
                             for i in state["plan"])
        rev = deps.llm.json("revise", prompts.REVISE_SYSTEM,
                            prompts.REVISE_USER.format(service=f.get("service") or state["case"]["service"],
                                                       category=cl["category"], code_category=cl["code_category"],
                                                       model_category=cl["model_category"],
                                                       reason=f.get("reason_text") or "(not stated)", plan=plan_txt,
                                                       issues="\n".join(ver.get("issues", [])) or "(none)"),
                            StrategyRevision, ctx(state))
        n = state.get("revisions", 0) + 1
        out: dict = {"revisions": n, "synth_feedback": "\n".join(ver.get("issues", [])), "draft": ""}
        changes: list[str] = []
        retry = {r.key: r.queries for r in rev.retry}
        if rev.switch_category and rev.switch_category != cl["category"]:
            new_clock = compute_clock(deps, state, rev.switch_category)
            if new_clock.stage in LETTER_KIND:
                changes.append(f"strategy switched {cl['category']} -> {rev.switch_category}")
                cl.update(category=rev.switch_category, switched_from=cl["category"])
                out.update(classification=cl, clock=new_clock.as_dict(), letter_kind=LETTER_KIND[new_clock.stage],
                           plan=build_items(rev.switch_category, new_clock.stage, retry, f"revision-{n}",
                                            deps.imr.available))
                deps.store.guard_event(state["run_id"], state["user_id"], "self_correction", "strategy_switched",
                                       "allowed", {"to": rev.switch_category, "diagnosis": rev.diagnosis[:300]})
        if "plan" not in out:
            plan = [dict(i) for i in state["plan"]]
            for i in plan:
                if i["status"] in ("unanswered", "partial") and i["key"] in retry:
                    fresh = [q for q in retry[i["key"]] if q not in i.get("tried", [])]
                    if fresh:
                        i.update(queries=fresh, status="pending", iters=0, origin=f"revision-{n}")
                        changes.append(f"re-research {i['id']} {i['key']} with {fresh}")
            out["plan"] = plan
        out["metrics"] = bump(state, plan_revisions=1, strategy_switches=int(any("switched" in c for c in changes)))
        out["trace"] = [ev("revise", f"self-correction round {n}: {len(changes)} change(s)",
                           diagnosis=rev.diagnosis[:400], changes=changes)]
        return out
    return revise_node
