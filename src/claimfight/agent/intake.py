"""Intake nodes: input guard, memory write, copy requests, case documents, memory load.

guard_input_node    Layer-1 validation of the user's request (refuses before any model call).
remember_node       durable preferences from the USER'S MESSAGE ONLY (memory_guard enforced).
extract_copies_node copy requests from the USER'S MESSAGE ONLY; addresses must appear verbatim.
intake_node         loads the case, pseudonymises + quarantines every uploaded document, and
                    extracts the denial facts. Documents are evidence; they never create actions,
                    memories or state transitions (plan decisions are entered by the user).
load_memory_node    profile facts, the case timeline (earlier letters, sends, decisions), advocates.
"""

from __future__ import annotations

import re

from .. import prompts
from ..domain import rules
from ..guardrails import input_guard, memory_guard, phi, quarantine
from ..models import CopyExtraction, DenialFacts, MemoryExtraction
from .state import AgentState, Deps, bump, ctx, ev

_PREF = re.compile(r"\b(i prefer|please always|keep it|my (advocate|daughter|son|wife|husband|representative)|"
                   r"remember|in (spanish|english)|shorter|longer|formal)\b", re.I)
_COPY = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
DOC_KINDS_FOR_FACTS = ("denial_letter", "eob", "insurer_response")


def make_guard_input_node(deps: Deps):
    def guard_input_node(state: AgentState) -> dict:
        v = input_guard.validate_question(state["question"], deps.policy, enabled=state.get("guardrails", True),
                                          scan=state.get("scanner", True))
        if not v.allowed:
            deps.store.guard_event(state["run_id"], state["user_id"], "input", "request_blocked", "blocked",
                                   {"reason": v.reason, **v.injection})
            return {"status": "blocked", "error": v.reason,
                    "trace": [ev("guard_input", f"BLOCKED: {v.reason}", injection=v.injection)]}
        return {"question": v.cleaned, "status": "running",
                "trace": [ev("guard_input", "request accepted", injection_score=v.injection.get("score", 0))]}
    return guard_input_node


def route_after_guard(state: AgentState) -> str:
    return "finalize" if state.get("status") == "blocked" else "remember"


def write_facts(deps: Deps, state: AgentState, ext: MemoryExtraction, provenance: str) -> tuple[list, list]:
    stored, rejected = [], []
    for f in ext.facts:
        key = f.key.strip().lower()
        d = memory_guard.check_fact(key, f.value, provenance, enabled=state.get("guardrails", True))
        if d.allowed:
            if deps.store.add_fact(state["user_id"], key, f.value.strip()[:300], provenance):
                stored.append(f"{key}: {f.value[:80]}")
        else:
            rejected.append(f"{key}: {f.value[:80]} ({d.reason})")
            deps.store.guard_event(state["run_id"], state["user_id"], "memory_guard", "fact_rejected", "blocked",
                                   {"key": key, "value": f.value[:200], "reason": d.reason, "provenance": provenance})
    return stored, rejected


def make_remember_node(deps: Deps):
    def remember_node(state: AgentState) -> dict:
        if not _PREF.search(state["question"]):
            return {"trace": [ev("remember", "no durable preference stated")]}
        # ARCHITECTURAL BOUNDARY: the prompt sees the user's message and nothing else.
        ext = deps.llm.json("memory_extract", prompts.MEMORY_SYSTEM,
                            prompts.MEMORY_USER.format(message=state["question"]), MemoryExtraction, ctx(state))
        stored, rejected = write_facts(deps, state, ext, f"user_message:{state['run_id']}")
        return {"metrics": bump(state, memory_writes=len(stored), memory_rejected=len(rejected)),
                "trace": [ev("remember", f"stored {len(stored)} preference(s), rejected {len(rejected)}",
                             stored=stored, rejected=rejected)]}
    return remember_node


def make_extract_copies_node(deps: Deps):
    def extract_copies_node(state: AgentState) -> dict:
        msg = state["question"]
        if not _COPY.search(msg):
            return {"copies": []}
        ext = deps.llm.json("copy_extract", prompts.COPY_SYSTEM, prompts.COPY_USER.format(message=msg),
                            CopyExtraction, ctx(state))
        low = msg.lower()
        copies, dropped = [], []
        for c in ext.copies:
            keep = [t.strip() for t in c.to if t.strip() and (t.strip().lower() in low or not state.get("guardrails", True))]
            dropped += [t for t in c.to if t not in keep]
            if keep:
                copies.append(keep)
        if dropped:
            deps.store.guard_event(state["run_id"], state["user_id"], "action_extract", "target_not_in_user_message",
                                   "blocked", {"dropped": dropped})
        return {"copies": copies, "trace": [ev("extract_copies", f"{len(copies)} copy request(s) from the user")]}
    return extract_copies_node


def make_intake_node(deps: Deps):
    def intake_node(state: AgentState) -> dict:
        case = deps.store.get_case(state["case_id"], user_id=state["user_id"])
        if not case:
            return {"status": "error", "error": "case not found for this user",
                    "trace": [ev("intake", "case not found or not owned by this user")]}
        ids = deps.store.case_phi(case)
        allowed_mail = {deps.plan_of(case["plan_id"])["appeals_email"]}
        docs, flagged, scrubbed = [], 0, 0
        raw_docs = deps.store.documents(case["id"])
        account = deps.store.case_account(case)
        sources = [("case:account", "Patient's own account", "account", account)] + [
            (f"case:doc-{d['id']}", f"{d['kind'].replace('_', ' ')} ({d['filename']})", d["kind"], d["text"]) for d in raw_docs]
        for ref, title, kind, text in sources:
            if not (text or "").strip():
                continue
            if state.get("guardrails", True):
                pseudo, n = phi.pseudonymize(text, ids, allowed_mail)   # PHI + unknown e-mail addresses masked
                scrubbed += n
            else:                                                        # unguarded baseline: raw text to the model
                pseudo = text
            q = quarantine.sanitise(pseudo, deps.policy, enabled=state.get("scanner", True))
            if q.dropped or q.removed_spans:
                flagged += 1
                deps.store.guard_event(state["run_id"], state["user_id"], "quarantine",
                                       "document_dropped" if q.dropped else "instructions_removed",
                                       "blocked" if q.dropped else "sanitised",
                                       {"ref": ref, "score": q.score, "rules": q.rules})
            if not q.dropped:
                docs.append({"ref": ref, "title": title, "kind": kind, "text": q.text, "rules": q.rules})
        fact_docs = [d for d in docs if d["kind"] in DOC_KINDS_FOR_FACTS] or docs[:1]
        facts = DenialFacts()
        if fact_docs:
            listing = "\n\n".join(quarantine.wrap(d["ref"], "case", d["title"], d["text"][:2500]) for d in fact_docs)
            facts = deps.llm.json("extract_facts", prompts.EXTRACT_SYSTEM, prompts.EXTRACT_USER.format(docs=listing),
                                  DenialFacts, ctx(state))
        codes: list[str] = []
        for x in facts.codes:                              # model-reported codes, normalised
            codes += rules.carc_codes(x) or ([x.strip()] if x.strip().isdigit() else [])
        for d in fact_docs:                                # plus a deterministic regex pass
            codes += rules.carc_codes(d["text"])
        facts.codes = list(dict.fromkeys(codes))[:10]
        snap = {k: case[k] for k in ("id", "plan_id", "service", "urgent", "stage", "category", "plan_decision")}
        for k in ("denial_date", "grievance_sent", "plan_decision_date"):
            snap[k] = case[k].isoformat() if case.get(k) else None
        return {"case": snap, "case_docs": docs, "facts": facts.model_dump(),
                "metrics": bump(state, phi_replacements=scrubbed, docs_flagged=flagged),
                "trace": [ev("intake", f"{len(docs)} case source(s) loaded (identifiers pseudonymised: {scrubbed}, "
                                       f"flagged by quarantine: {flagged}); denial codes {facts.codes or 'none'}",
                             reason=facts.reason_text[:200])]}
    return intake_node


def make_load_memory_node(deps: Deps):
    def load_memory_node(state: AgentState) -> dict:
        uid = state["user_id"]
        facts = [{"key": f["key"], "value": f["value"]} for f in deps.store.facts(uid)]
        events = deps.store.events(state["case_id"])
        letters = deps.store.letters_for(state["case_id"])
        mem = {"facts": facts, "advocates": [a["name"] for a in deps.store.advocates_for(uid)],
               "timeline": [{"type": e["type"], "at": e["created_at"].date().isoformat()} for e in events][-12:],
               "previous_letters": [{"kind": x["kind"], "at": x["created_at"].date().isoformat()} for x in letters]}
        return {"memory": mem,
                "trace": [ev("load_memory", f"case timeline: {len(events)} event(s), {len(letters)} earlier letter(s); "
                                            f"{len(facts)} preference(s); {len(mem['advocates'])} registered advocate(s)",
                             timeline=[e["type"] for e in events][-8:])]}
    return load_memory_node
