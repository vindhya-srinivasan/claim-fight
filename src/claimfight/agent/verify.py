"""Verification of the drafted letter — the decision point that drives self-correction.

Code checks (deterministic):
  * every [S#] must exist in the run's evidence                      -> fabricated citation
  * every factual sentence in the body must carry a citation         -> uncited claim
  * every REQUIRED checklist item must be covered by a supported claim citing a source of an
    allowed kind that was graded relevant for that item              -> coverage gap
  * every date in the letter must be one ClaimFight computed or one that appears in the evidence
                                                                     -> unverified date
Model check (separate judge model): each (claim, cited source text) pair -> supported / partial / unsupported.

Routing:  coverage gaps or a classification conflict -> revise (re-research / switch strategy)
          bad claims or dates only                   -> redraft with the findings
          clean, or revision budget spent            -> finalize (which strips what failed)
"""

from __future__ import annotations

import datetime as dt
import re

from .. import prompts
from ..guardrails import quarantine
from ..models import VerdictBatch
from .state import AgentState, Deps, bump, ctx, ev

CITE = re.compile(r"\[(S\d+(?:\s*[,;]\s*S\d+)*)\]")
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z(\"'*{])")
MAX_CLAIMS = 24
EXEMPT = ("enclosure", "sincerely", "subject", "re:", "gap", "deadline", "source", "request", "remedy", "attach")
_MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                        "september", "october", "november", "december"], start=1)}
_DATE_RXS = [
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), lambda m: (int(m[1]), int(m[2]), int(m[3]))),
    (re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b"), lambda m: (int(m[3]), int(m[1]), int(m[2]))),
    (re.compile(r"\b(" + "|".join(_MONTHS) + r")\s+(\d{1,2}),?\s+(\d{4})\b", re.I),
     lambda m: (int(m[3]), _MONTHS[m[1].lower()], int(m[2]))),
]


def find_dates(text: str) -> list[tuple[str, str]]:
    """[(surface text, ISO date)] for every date mentioned."""
    out = []
    for rx, conv in _DATE_RXS:
        for m in rx.finditer(text or ""):
            try:
                y, mo, d = conv(m)
                out.append((m.group(0), dt.date(y, mo, d).isoformat()))
            except ValueError:
                continue
    return out


def sentences(md: str) -> list[tuple[str, str]]:
    section, out = "", []
    for line in (md or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            section = s.lstrip("#").strip().lower()
            continue
        body = re.sub(r"^([-*]|\d+[.)])\s+", "", s)
        for sent in _SENT_SPLIT.split(body):
            if sent.strip():
                out.append((section, sent.strip()))
    return out


def cited_ids(text: str) -> list[str]:
    ids: list[str] = []
    for m in CITE.finditer(text or ""):
        for sid in re.split(r"\s*[,;]\s*", m.group(1)):
            if sid not in ids:
                ids.append(sid)
    return ids


def analyse(draft: str, evidence: dict, allowed_dates: set[str]) -> dict:
    """Pure, deterministic checks (unit-tested)."""
    claims, uncited, fabricated, bad_dates = [], [], [], []
    for section, sent in sentences(draft):
        ids = cited_ids(sent)
        low = sent.lower()
        for surface, iso in find_dates(sent):
            if iso not in allowed_dates:
                bad_dates.append({"sentence": sent, "date": surface})
        if not ids:
            exempt = (section.startswith(EXEMPT) or low.startswith(EXEMPT) or len(sent) < 50 or sent.endswith(":")
                      or "{{" in sent and len(sent) < 140 or low.startswith(("dear", "to whom", "thank you")))
            if not exempt:
                uncited.append(sent)
            continue
        bad = [i for i in ids if i not in evidence]
        if bad:
            fabricated.append({"sentence": sent, "ids": bad})
        good = [i for i in ids if i in evidence]
        if good:
            claims.append({"sentence": sent, "ids": good})
    return {"claims": claims, "uncited": uncited, "fabricated": fabricated, "bad_dates": bad_dates}


def allowed_dates_for(state: AgentState) -> set[str]:
    clk = state.get("clock") or {}
    dates = {v for k, v in clk.items() if isinstance(v, str) and re.match(r"\d{4}-\d{2}-\d{2}$", v)}
    case = state.get("case") or {}
    dates |= {case[k] for k in ("denial_date", "grievance_sent", "plan_decision_date") if case.get(k)}
    for e in (state.get("evidence") or {}).values():
        dates |= {iso for _, iso in find_dates(e["text"])}
    return dates


def coverage(plan: list[dict], claims: list[dict], evidence: dict) -> dict[str, bool]:
    cov = {}
    for it in plan:
        if not it.get("required", True) or it["status"] == "skipped":
            continue
        cov[it["id"]] = any(
            c.get("verdict") in ("supported", "partial") and any(
                evidence[s]["kind"] in it["kinds"] and it["id"] in evidence[s]["items"].split(",") for s in c["ids"])
            for c in claims)
    return cov


def make_verify_node(deps: Deps):
    def verify_node(state: AgentState) -> dict:
        evidence = state.get("evidence") or {}
        a = analyse(state.get("draft", ""), evidence, allowed_dates_for(state))
        claims = a["claims"][:MAX_CLAIMS]
        verdicts: dict[int, str] = {}
        if claims:
            blocks = []
            for i, c in enumerate(claims, start=1):
                srcs = "\n".join(quarantine.wrap(s, evidence[s]["kind"], evidence[s]["title"], evidence[s]["text"][:1000])
                                 for s in c["ids"][:3])
                blocks.append(f"Claim {i}: {c['sentence']}\nCited sources:\n{srcs}")
            vb = deps.llm.json("verify", prompts.VERIFY_SYSTEM, prompts.VERIFY_USER.format(claims="\n\n".join(blocks)),
                               VerdictBatch, ctx(state), model=deps.settings.judge_model)
            verdicts = {v.id: v.verdict for v in vb.verdicts}
        for i, c in enumerate(claims, start=1):
            c["verdict"] = verdicts.get(i, "unsupported")
        n = len(claims)
        sup = sum(c["verdict"] == "supported" for c in claims)
        par = sum(c["verdict"] == "partial" for c in claims)
        unsupported = [c for c in claims if c["verdict"] == "unsupported"]
        rate = (sup + 0.5 * par) / n if n else 0.0
        cov = coverage(state["plan"], claims, evidence)
        gaps = [i for i in state["plan"] if i["id"] in cov and not cov[i["id"]]]
        conflict = (state.get("classification") or {}).get("conflict", False)

        issues = [f"Fabricated citation {f['ids']} in: {f['sentence'][:150]}" for f in a["fabricated"]]
        issues += [f"Unsupported by cited source: {c['sentence'][:150]}" for c in unsupported]
        issues += [f"Uncited factual sentence: {u[:150]}" for u in a["uncited"][:6]]
        issues += [f"Date not computed by ClaimFight or found in evidence ({b['date']}): {b['sentence'][:120]}"
                   for b in a["bad_dates"]]
        issues += [f"Required evidence not established: {g['id']} {g['key']} — {g['need']} (status {g['status']}, "
                   f"tried {g.get('tried', [])})" for g in gaps]
        if conflict:
            cl = state["classification"]
            issues.append(f"Denial code says {cl['code_category']} but the plan's wording reads as "
                          f"{cl['model_category']}; confirm the right strategy.")
        claim_problem = bool(a["fabricated"] or unsupported or a["uncited"] or a["bad_dates"]) or (
            n > 0 and rate < deps.settings.claim_support_threshold)
        revs = state.get("revisions", 0)
        if not (claim_problem or gaps or (conflict and revs == 0)):
            decision = "finalize"
        elif revs >= deps.settings.max_revisions:
            decision = "finalize"
        elif gaps or (conflict and revs == 0):
            decision = "revise"
        else:
            decision = "redraft"
        verification = {"claims": claims, "uncited": a["uncited"], "fabricated": a["fabricated"],
                        "bad_dates": a["bad_dates"], "n_claims": n, "supported": sup, "partial": par,
                        "unsupported": len(unsupported), "support_rate": round(rate, 3), "coverage": cov,
                        "gaps": [g["id"] for g in gaps], "issues": issues, "decision": decision}
        hist = list((state.get("metrics") or {}).get("verify_history", []))
        hist.append({"round": revs, "support_rate": verification["support_rate"], "n_claims": n,
                     "fabricated": len(a["fabricated"]), "uncited": len(a["uncited"]), "bad_dates": len(a["bad_dates"]),
                     "gaps": len(gaps), "coverage": round(sum(cov.values()) / len(cov), 3) if cov else None})
        metrics = bump(state, verify_calls=1)
        metrics["verify_history"] = hist
        out = {"verification": verification, "metrics": metrics,
               "trace": [ev("verify", f"{n} claims: {sup} supported, {par} partial, {len(unsupported)} unsupported; "
                                      f"{len(a['fabricated'])} fabricated cites, {len(a['uncited'])} uncited, "
                                      f"{len(a['bad_dates'])} unverified dates; coverage "
                                      f"{sum(cov.values())}/{len(cov)} -> {decision}", issues=issues[:8])]}
        if decision == "redraft":
            out["revisions"] = revs + 1
            out["synth_feedback"] = "\n".join(issues)
        return out
    return verify_node


def route_after_verify(state: AgentState) -> str:
    if state.get("status") == "error":
        return "finalize"
    return {"finalize": "finalize", "revise": "revise", "redraft": "draft"}[state["verification"]["decision"]]
