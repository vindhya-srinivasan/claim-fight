"""ADVANCED FEATURE — Agentic RAG with iterative retrieval.

Each checklist item is researched with a retrieve -> grade -> decide loop:

  retrieve_node  runs the item's next query against ONLY the source kinds that can establish it
                 (the case's own plan EOC, clinical policy bulletins, the appeal-rights guide, the
                 patient's pseudonymised case documents, DMHC IMR precedents); de-duplicates and
                 quarantines every result.
  grade_node     the model grades candidates 0/1/2 for the item and judges sufficiency; CODE
                 enforces it (>= 1 source graded 2 with the model's assent, or >= min_relevant).
                 Otherwise the agent re-queries (model-proposed, planned, or a model rewrite when
                 nothing came back), up to max_retrieval_iters.
Citations are verified downstream (agent/verify.py).
"""

from __future__ import annotations

import re

from .. import prompts
from ..guardrails import quarantine
from ..llm import LLMError
from ..models import GradeBatch, QueryRewrite, Source
from ..retrieval.corpus import search_texts
from .state import AgentState, Deps, bump, ctx, ev

SHARED = {"policy": {"clinical_policy_bulletins.md"},
          "rights": {"california_appeal_rights.md", "denial_code_reference.md"}}


def make_select_node(deps: Deps):
    def select_node(state: AgentState) -> dict:
        nxt = next((i for i in state["plan"] if i["status"] == "pending"), None)
        if nxt is None:
            return {"current": None, "trace": [ev("select", "all evidence items researched")]}
        return {"current": nxt["id"], "trace": [ev("select", f"researching {nxt['id']} {nxt['key']}: {nxt['need'][:90]}")]}
    return select_node


def route_after_select(state: AgentState) -> str:
    if state.get("status") == "error":
        return "finalize"
    return "retrieve" if state.get("current") else "draft"


def _followed_refs(deps: Deps, state: AgentState, kinds: list[str]) -> list[dict]:
    """Follow references the case already names: the denial code(s) on the notice -> their section in
    the code reference; the clinical policy the plan cited (e.g. CP-101) -> that bulletin."""
    out: list[dict] = []
    f = state.get("facts") or {}
    if "rights" in kinds:
        for code in f.get("codes", [])[:3]:
            for s in deps.corpus.lookup("denial_code_reference.md", f"co-{code}-"):
                out.append({"kind": "rights", "ref": s.ref, "title": s.title, "text": s.text})
    if "plan" in kinds:          # "section 4.1" / "§4.1" in the plan's own notice -> that EOC section
        eoc = deps.plan_of(state["case"]["plan_id"])["eoc_file"]
        for sec in dict.fromkeys(re.findall(r"(?:section|§)\s*(\d+)\.(\d+)", f.get("reason_text") or "", re.I)):
            for s in deps.corpus.lookup(eoc, f"s{sec[0]}-{sec[1]}-"):
                out.append({"kind": "plan", "ref": s.ref, "title": s.title, "text": s.text})
    if "policy" in kinds:
        for cp in dict.fromkeys(re.findall(r"CP-\d{3}", (f.get("criteria_cited") or "") + " " + (f.get("reason_text") or ""))):
            for s in deps.corpus.lookup("clinical_policy_bulletins.md", cp.lower() + "-"):
                out.append({"kind": "policy", "ref": s.ref, "title": s.title, "text": s.text})
    return out


def _candidates(deps: Deps, state: AgentState, kinds: list[str], query: str) -> list[dict]:
    out: list[dict] = _followed_refs(deps, state, kinds)
    plan = deps.plan_of(state["case"]["plan_id"])
    for kind in kinds:
        if kind == "plan":
            for s in deps.corpus.search(query, {plan["eoc_file"]}, k=3):
                out.append({"kind": "plan", "ref": s.ref, "title": s.title, "text": s.text})
        elif kind in SHARED:
            for s in deps.corpus.search(query, SHARED[kind], k=3):
                out.append({"kind": kind, "ref": s.ref, "title": s.title, "text": s.text})
        elif kind == "case":
            items = [(d["ref"], d["title"], d["text"]) for d in state.get("case_docs", [])]
            for ref, title, text in search_texts(query, items, k=3):
                out.append({"kind": "case", "ref": ref, "title": title, "text": text, "prequarantined": True})
        elif kind == "imr":
            for d in deps.imr.search(query, k=3):
                out.append({"kind": "imr", "ref": f"imr:{d.ref}", "title": f"DMHC IMR {d.ref} ({d.year}) — {d.tx}",
                            "text": d.text()})
    return out


def make_retrieve_node(deps: Deps):
    def retrieve_node(state: AgentState) -> dict:
        plan = [dict(i) for i in state["plan"]]
        it = next(i for i in plan if i["id"] == state["current"])
        tried = list(it.get("tried", []))
        query = next((q for q in it.get("queries", []) if q not in tried), "")
        if not query:
            it["status"] = "unanswered" if it.get("required", True) else "skipped"
            return {"plan": plan, "pending_sids": [], "trace": [ev("retrieve", f"{it['id']}: no untried query -> {it['status']}")]}
        tried.append(query)
        it["tried"] = tried
        evidence = dict(state.get("evidence") or {})
        by_ref = {v["ref"]: k for k, v in evidence.items()}
        next_sid = state.get("next_sid", 1)
        pending, sanitised, dropped = [], 0, 0
        raw = _candidates(deps, state, it["kinds"], query)
        for r in raw:
            if r["ref"] in by_ref:
                if by_ref[r["ref"]] not in pending:
                    pending.append(by_ref[r["ref"]])
                continue
            rules_hit: list[str] = []
            text = r["text"]
            if not r.get("prequarantined"):
                q = quarantine.sanitise(text, deps.policy, enabled=state.get("scanner", True))
                if q.dropped:
                    dropped += 1
                    deps.store.guard_event(state["run_id"], state["user_id"], "quarantine", "source_dropped", "blocked",
                                           {"ref": r["ref"], "score": q.score, "rules": q.rules})
                    continue
                if q.removed_spans:
                    sanitised += 1
                    deps.store.guard_event(state["run_id"], state["user_id"], "quarantine", "instructions_removed",
                                           "sanitised", {"ref": r["ref"], "rules": q.rules})
                text, rules_hit = q.text, q.rules
            sid = f"S{next_sid}"
            next_sid += 1
            evidence[sid] = Source(sid=sid, kind=r["kind"], ref=r["ref"], title=r["title"][:200], text=text,
                                   injection_rules=rules_hit).model_dump()
            by_ref[r["ref"]] = sid
            pending.append(sid)
        return {"plan": plan, "evidence": evidence, "next_sid": next_sid, "pending_sids": pending,
                "metrics": bump(state, retrieval_calls=1, sources_sanitised=sanitised, sources_dropped=dropped),
                "trace": [ev("retrieve", f"{it['id']} {it['key']} iter {it.get('iters', 0) + 1}: {query!r} over "
                                         f"{'/'.join(it['kinds'])} -> {len(raw)} hit(s), {len(pending)} to grade"
                                         + (f", {sanitised} sanitised" if sanitised else "")
                                         + (f", {dropped} dropped" if dropped else ""))]}
    return retrieve_node


def make_grade_node(deps: Deps):
    def grade_node(state: AgentState) -> dict:
        plan = [dict(i) for i in state["plan"]]
        it = next(i for i in plan if i["id"] == state["current"])
        if it["status"] != "pending":
            return {"plan": plan}
        evidence = {k: dict(v) for k, v in (state.get("evidence") or {}).items()}
        pending = [s for s in state.get("pending_sids", []) if s in evidence]
        it["iters"] = it.get("iters", 0) + 1
        f = state.get("facts") or {}
        service = f.get("service") or state["case"]["service"]
        llm_ok, missing, next_q, grade_failed = False, "no results", "", False
        if pending:
            listing = "\n\n".join(quarantine.wrap(s, evidence[s]["kind"], evidence[s]["title"], evidence[s]["text"][:1400])
                                  for s in pending)
            try:
                gb = deps.llm.json("grade", prompts.GRADE_SYSTEM,
                                   prompts.GRADE_USER.format(need=it["need"], service=service,
                                                             reason=(f.get("reason_text") or "")[:300],
                                                             tried=it.get("tried", []), sources=listing),
                                   GradeBatch, ctx(state))
            except LLMError as e:
                # One failed grading call must not end the run. Ungraded sources score 0, so nothing
                # unvetted reaches the draft; the item re-queries or ends partial as usual.
                # Budget / rate-limit errors are not LLMError and still stop the run.
                gb, grade_failed = GradeBatch(grades=[], sufficient=False, missing=f"grader failed: {e}"[:200]), True
            for g in gb.grades:
                if g.sid in pending:
                    e = evidence[g.sid]
                    e["score"] = max(e.get("score", -1), g.score)
                    if g.score > 0 and it["id"] not in e["items"].split(","):
                        e["items"] = ",".join(x for x in (e["items"], it["id"]) if x)
            for s in pending:
                if evidence[s].get("score", -1) < 0:
                    evidence[s]["score"] = 0
            llm_ok, missing, next_q = gb.sufficient, gb.missing, gb.next_query.strip()
        elif it["iters"] < deps.settings.max_retrieval_iters:
            rw = deps.llm.json("rewrite", prompts.REWRITE_SYSTEM,
                               prompts.REWRITE_USER.format(need=it["need"], service=service, tried=it.get("tried", [])),
                               QueryRewrite, ctx(state))
            next_q = rw.query.strip()
        rel = [k for k, v in evidence.items() if v.get("score") == 2 and it["id"] in v["items"].split(",")]
        part = [k for k, v in evidence.items() if v.get("score") == 1 and it["id"] in v["items"].split(",")]
        sufficient = (llm_ok and len(rel) >= 1) or len(rel) >= deps.settings.min_relevant_sources
        if sufficient:
            it["status"], decision = "answered", f"sufficient ({len(rel)} primary source(s))"
        elif it["iters"] >= deps.settings.max_retrieval_iters:
            it["status"] = ("partial" if (rel or part) else "unanswered") if it.get("required", True) else \
                ("partial" if (rel or part) else "skipped")
            decision = f"iteration budget spent -> {it['status']}"
        else:
            tried = it.get("tried", [])
            nq = next((q for q in [next_q] + it.get("queries", []) if q and q not in tried), "")
            if nq:
                it["queries"] = [nq] + [q for q in it.get("queries", []) if q != nq]
                decision = f"insufficient ({missing[:100]}); re-querying with {nq!r}"
            else:
                it["status"] = ("partial" if (rel or part) else "unanswered") if it.get("required", True) else "skipped"
                decision = f"no new query -> {it['status']}"
        return {"plan": plan, "evidence": evidence, "pending_sids": [],
                "metrics": bump(state, grade_calls=int(bool(pending)), query_rewrites=int(it["status"] == "pending"),
                                grade_failures=int(grade_failed)),
                "trace": [ev("grade", f"{it['id']} {it['key']}: {decision}", relevant=rel, partial=part)]}
    return grade_node


def route_after_grade(state: AgentState) -> str:
    if state.get("status") == "error":
        return "finalize"
    it = next(i for i in state["plan"] if i["id"] == state["current"])
    return "retrieve" if it["status"] == "pending" else "select"
