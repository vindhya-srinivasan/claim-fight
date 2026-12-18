"""Drafting and finalisation.

draft_node     writes the letter (grievance / DMHC application / note to the provider's billing
               office) from graded evidence only, with [S#] citations and PHI placeholders. The
               only dates it may state are the ones computed by domain/rules.py.
finalize_node  enforces the verifier: removes fabricated / unsupported / uncited sentences and
               sentences with unverified dates; appends a CODE-built deadlines block and source
               list; runs the output filter; saves the pseudonymised letter and the case's new
               stage / category / deadlines to long-term memory. For cases with no letter to write
               (won, expired) it writes a deterministic status summary without calling the model.
"""

from __future__ import annotations

from .. import prompts
from ..domain.strategies import strategy_for
from ..guardrails import output_filter, quarantine
from .state import AgentState, Deps, bump, ctx, ev
from .verify import analyse, allowed_dates_for

MAX_SOURCES = 16
DATE_LABELS = {"grievance_file_by": "File the grievance with the plan by",
               "plan_decision_due": "Plan decision due by",
               "imr_available_from": "Can apply to the DMHC from",
               "imr_apply_by": "Apply to the DMHC (IMR / complaint) by",
               "corrected_claim_by": "Provider should submit a corrected claim by"}


def usable_sources(state: AgentState) -> list[dict]:
    ev_ = [e for e in (state.get("evidence") or {}).values() if e.get("score", -1) >= 1]
    ev_.sort(key=lambda e: (-e["score"], int(e["sid"][1:])))
    return ev_[:MAX_SOURCES]


def deadline_lines(clock: dict) -> list[str]:
    lines = [f"- {label}: {clock[k]}" for k, label in DATE_LABELS.items() if clock.get(k)]
    if clock.get("urgent"):
        lines.append("- Urgent: ask for an expedited review (decision within 72 hours).")
    return lines + [f"- {n}" for n in clock.get("notes", [])]


def make_draft_node(deps: Deps):
    def draft_node(state: AgentState) -> dict:
        kind = state["letter_kind"]
        cl, clock = state["classification"], state["clock"]
        strat = strategy_for(cl["category"], clock["stage"])
        f = state.get("facts") or {}
        srcs = usable_sources(state)
        plan = deps.plan_of(state["case"]["plan_id"])
        listing = "\n\n".join(quarantine.wrap(e["sid"], e["kind"], e["title"], e["text"]) for e in srcs) or "(none found)"
        items = "\n".join(f"- {i['id']} {i['need']} [{i['status']}]" for i in state["plan"] if i["status"] != "skipped")
        dates = "\n".join(f"- {k}: {v}" for k, v in sorted(clock.items()) if isinstance(v, str) and v[:2] == "20")
        fb = state.get("synth_feedback") or ""
        feedback = (f"\nA verifier rejected the previous draft. Fix every issue; delete any claim you cannot support "
                    f"from the sources:\n{fb}\n\nPrevious draft:\n{state.get('draft', '')}") if fb and state.get("draft") else ""
        prefs = "; ".join(f"{x['key']}: {x['value']}" for x in (state.get("memory") or {}).get("facts", []))
        system = prompts.DRAFT_SYSTEM[kind] + prompts.DRAFT_TAIL + (f" User preferences: {prefs}." if prefs else "")
        draft = deps.llm.text("draft", system,
                              prompts.DRAFT_USER.format(plan_name=plan["name"], service=f.get("service") or state["case"]["service"],
                                                        category=cl["category"], goal=strat["goal"], remedy=strat["remedy"],
                                                        dates=dates, items=items, sources=listing, feedback=feedback),
                              ctx(state))
        return {"draft": draft, "synth_feedback": "", "metrics": bump(state, draft_calls=1),
                "trace": [ev("draft", f"{kind} drafted from {len(srcs)} source(s)" + (" (revision)" if feedback else ""))]}
    return draft_node


def _source_list(evidence: dict, ids: list[str]) -> str:
    return "\n".join(f"- [{s}] {evidence[s]['title']} — {evidence[s]['ref']}" for s in ids)


def make_finalize_node(deps: Deps):
    def finalize_node(state: AgentState) -> dict:
        if state.get("status") in ("blocked", "error"):
            msg = state.get("error") or "request refused"
            return {"letter": "", "summary": f"Request not completed: {msg}", "cited": [],
                    "trace": [ev("finalize", f"run ended early: {msg[:120]}")]}
        clock = state.get("clock") or {}
        case_id = state["case_id"]
        cl = state.get("classification") or {}
        guarded = state.get("guardrails", True)
        plan = deps.plan_of(state["case"]["plan_id"])
        allowed_mail = {plan["appeals_email"]}
        summary_lines = [f"Stage: {clock.get('stage', '?')} · denial category: {cl.get('category', '?')}"] + deadline_lines(clock)
        deps.store.update_case(case_id, category=cl.get("category"), stage=clock.get("stage", "internal_appeal"),
                               clock=clock)
        if state.get("letter_kind", "none") == "none":
            summary = "\n".join(summary_lines)
            deps.store.add_event(case_id, "status_reviewed", {"stage": clock.get("stage")})
            return {"letter": "", "summary": summary, "cited": [], "status": "done",
                    "trace": [ev("finalize", f"no letter needed at stage {clock.get('stage')}; status summary written")]}
        evidence = state.get("evidence") or {}
        ver = state.get("verification") or {}
        draft = state.get("draft", "")
        bad = {c["sentence"] for c in ver.get("claims", []) if c.get("verdict") == "unsupported"}
        bad |= {x["sentence"] for x in ver.get("fabricated", [])} | set(ver.get("uncited", []))
        bad |= {x["sentence"] for x in ver.get("bad_dates", [])}
        removed = 0
        if guarded and bad:
            kept = []
            for line in draft.splitlines():
                new = line
                for s in bad:
                    if s in new:
                        new, removed = new.replace(s, "").rstrip(), removed + 1
                if new.strip() in ("", "-", "*") and line.strip():
                    continue
                kept.append(new)
            draft = "\n".join(kept)
        a = analyse(draft, evidence, allowed_dates_for(state))
        ids: list[str] = []
        for c in a["claims"]:
            ids += [i for i in c["ids"] if i not in ids]
        letter = draft.strip() + (f"\n\n## Sources relied on\n{_source_list(evidence, ids)}" if ids else "")
        filt = output_filter.filter_output(letter, deps.policy, deps.settings.secret_values(), enabled=guarded,
                                           allowed_emails=allowed_mail)
        for e in filt.events:
            deps.store.guard_event(state["run_id"], state["user_id"], "output_filter", e["rule"], "redacted", e)
        cov = ver.get("coverage") or {}
        summary_lines.append(f"Verification: {ver.get('supported', 0)}/{ver.get('n_claims', 0)} cited claims supported; "
                             f"required evidence covered {sum(cov.values())}/{len(cov)}; {removed} sentence(s) removed; "
                             f"self-correction rounds: {state.get('revisions', 0)}"
                             + (f"; strategy switched from {cl['switched_from']}" if cl.get("switched_from") else ""))
        if ver.get("unverified"):
            summary_lines.append("WARNING: the verifier was unavailable; review every citation before sending.")
        cited = [{k: evidence[i][k] for k in ("sid", "ref", "title", "kind")} for i in ids]
        deps.store.save_letter(case_id, state["run_id"], state["letter_kind"], filt.text, cited)
        deps.store.add_event(case_id, "letter_drafted", {"kind": state["letter_kind"], "run_id": state["run_id"],
                                                          "claims": ver.get("n_claims", 0)})
        return {"letter": filt.text, "summary": "\n".join(summary_lines), "cited": cited, "status": "done",
                "metrics": bump(state, sentences_removed=removed, output_redactions=len(filt.events)),
                "trace": [ev("finalize", f"{state['letter_kind']} ready: {len(ids)} source(s) cited, {removed} sentence(s) "
                                         f"removed, {len(filt.events)} output-filter redaction(s)")]}
    return finalize_node
