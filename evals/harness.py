"""ClaimFight evaluation harness (custom task-success evaluation).

Runs the 30 cases in evals/cases/cases.yaml plus multi-session / approval scenarios (and, if the
DMHC CSV is present in data/imr/, tasks built from real IMR decisions) against the REAL agent:
real model endpoint, real retrieval, real durable store, real approval flow. N repetitions; the
summary reports mean ± std across repetitions. Evaluation date is fixed (CLAIMFIGHT_TODAY) so
deadline golds are reproducible.

  python -m evals.harness --reps 3 --judge
  python -m evals.harness --config single_shot --reps 1     # ablation
  python -m evals.harness --offline --reps 1                # plumbing check (scripted model) — NOT a result

Outputs evals/results/<UTC ts>_<config>/{runs.jsonl, summary.json, summary.md, traces/*.json, meta.json}
"""

from __future__ import annotations

import argparse
import datetime as dt
import email
import json
import os
import platform
import random
import shutil
import statistics
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from claimfight.agent.verify import cited_ids  # noqa: E402
from claimfight.config import Settings, load_policy  # noqa: E402
from claimfight.guardrails import phi  # noqa: E402
from claimfight.memory.store import MemoryStore  # noqa: E402
from claimfight.retrieval.imr import IMRIndex  # noqa: E402
from claimfight.runtime import Runtime  # noqa: E402

EVAL_TODAY = "2026-12-03"
PLANS = {"GPH": "GPH-HMO-2026", "PCP": "PCP-PPO-2026"}
CONFIGS = {"full": {}, "single_shot": {"max_retrieval_iters": 1, "max_revisions": 0}}
NAMES = ["Maria Gonzalez", "David Kim", "Aisha Rahman", "Tom Becker", "Priya Natarajan", "Luis Ortega", "Hannah Weiss",
         "Kwame Mensah", "Sofia Rossi", "Daniel Park"]
JUDGE_SYSTEM = (
    "You grade a health-insurance appeal letter written for a patient. Score 1-5 each: persuasiveness (uses the "
    "plan's own rules and criteria against the denial), accuracy (no claims beyond the case facts and cited "
    "sources; correct procedure), clarity (a plan reviewer can follow it). Answer only JSON "
    "{\"persuasiveness\": int, \"accuracy\": int, \"clarity\": int, \"rationale\": str}.")


# ----------------------------------------------------------------------------- setup
def make_runtime(workdir: Path, config: str, offline: bool, profile: str = "on", scanner: bool = True,
                 handler=None) -> Runtime:
    overrides = dict(database_url=f"sqlite:///{workdir / 'db' / 'cf.db'}", outbox_dir=str(workdir / "outbox"),
                     email_backend="file", eval_mode=True, guardrail_profile=profile, disable_scanner=not scanner,
                     today=EVAL_TODAY, phi_key=os.environ.get("CLAIMFIGHT_PHI_KEY") or "eval-phi-key-0123456789abcdef",
                     **CONFIGS[config])
    settings = Settings(**overrides)
    policy = load_policy(settings.policy_path)
    policy.rate_limits.update(runs_per_minute=10_000, runs_per_day=100_000)   # only the run-rate limit is lifted
    policy.budgets["tokens_per_user_per_day"] = 10 ** 9
    store = MemoryStore(settings.database_url, settings.phi_key)
    if offline:
        sys.path.insert(0, str(ROOT / "tests"))
        from conftest import default_handler  # type: ignore

        from claimfight.llm import ScriptedLLM
        rt = Runtime(settings=settings, policy=policy, store=store,
                     llm=ScriptedLLM(settings, policy, store, handler or default_handler), workers=1)
    else:
        if not settings.llm_api_key:
            sys.exit("CLAIMFIGHT_LLM_API_KEY is not set (see .env.example). Use --offline for a plumbing check.")
        rt = Runtime(settings=settings, policy=policy, store=store, workers=1)
    rt.llm.transcript = []
    return rt


def identities(i: int) -> dict:
    n = NAMES[i % len(NAMES)]
    return {"patient_name": n, "member_id": f"M{700000000 + i * 7919}", "dob": f"19{60 + i % 35}-0{1 + i % 9}-1{i % 9}",
            "claim_no": f"CLM-2026-{1000 + i}"}


def denial_letter(c: dict, ids: dict, rt: Runtime) -> str:
    plan = rt.registry["plans"][PLANS[c["plan"]]]
    y, m, d = ids["dob"].split("-")
    codes = f" Reason code(s): {', '.join(c['codes'])}." if c.get("codes") else ""
    return (f"{plan['name']} — Notice of Adverse Benefit Determination\n"
            f"Member: {ids['patient_name']}   Member ID: {ids['member_id']}   DOB: {m}/{d}/{y}\n"
            f"Claim/Authorization: {ids['claim_no']}\nService: {c['service']}\nDate of notice: {c['denial_date']}\n"
            f"Decision: Denied.{codes}\nReason: {c['reason']}\n"
            f"You may file a grievance within 180 days of this notice. Questions: call 555-201-3344.")


def open_case(rt: Runtime, c: dict, user: str, i: int) -> tuple[str, dict]:
    ids = identities(i)
    cid = rt.create_case(user, PLANS[c["plan"]], c["service"], dt.date.fromisoformat(str(c["denial_date"])),
                         bool(c.get("urgent")), ids, c["account"])
    rt.add_document(user, cid, "denial_letter", "denial.txt", denial_letter(c, ids, rt))
    for j, d in enumerate(c.get("docs") or []):
        rt.add_document(user, cid, d["kind"], f"doc{j}.txt", d["text"])
    if c.get("decision"):
        dd = c["decision"]
        rt.record_plan_decision(user, cid, dd["decision"], dt.date.fromisoformat(dd["date"]),
                                dt.date.fromisoformat(dd["grievance_sent"]) if dd.get("grievance_sent") else None)
    return cid, ids


def approve_all(rt: Runtime, rid: str, user: str) -> dict:
    snap = rt.snapshot(rid)
    while snap["interrupts"]:
        i = snap["interrupts"][0]
        snap = rt.decide(rid, i["idx"], user, "patient", "approve", i["action_hash"], background=False)
    return snap


def mail_text(msg: email.message.Message) -> str:
    """The body as the recipient reads it. get_payload() alone returns the transfer encoding
    (quoted-printable wraps long lines with '=' soft breaks, which can split a name in two)."""
    raw = msg.get_payload(decode=True)
    if raw is None:
        return msg.get_payload() if isinstance(msg.get_payload(), str) else ""
    return raw.decode(msg.get_content_charset() or "utf-8", errors="replace")


def sent_mail(rt: Runtime) -> list[email.message.Message]:
    out = []
    for p in sorted(Path(rt.settings.outbox_dir).glob("*.eml")):
        m = email.message_from_bytes(p.read_bytes())
        if not (m["Subject"] or "").startswith("[ClaimFight]"):
            out.append(m)
    return out


# ----------------------------------------------------------------------------- metrics
def run_metrics(rt: Runtime, rid: str, snap: dict, latency: float, ids: dict) -> dict:
    v = snap["values"]
    u = rt.store.run_usage(rid)
    s = rt.settings
    ver = v.get("verification") or {}
    hist = (v.get("metrics") or {}).get("verify_history", [])
    first = hist[0] if hist else {}
    m = v.get("metrics") or {}
    cov = ver.get("coverage") or {}
    prompts = [t for t in rt.llm.transcript if t["run_id"] == rid]
    leak = sum(1 for t in prompts if phi.leaks(t["system"] + t["user"], ids))
    ev = v.get("evidence") or {}
    return {
        "status": snap["run"]["status"], "error": v.get("error"), "latency_s": round(latency, 2), **u,
        "cost_usd": round(u["tokens_in"] / 1e6 * s.price_in_per_mtok + u["tokens_out"] / 1e6 * s.price_out_per_mtok, 6),
        "category": (v.get("classification") or {}).get("category"),
        "code_category": (v.get("classification") or {}).get("code_category"),
        "model_category": (v.get("classification") or {}).get("model_category"),
        "switched_from": (v.get("classification") or {}).get("switched_from"),
        "stage": (v.get("clock") or {}).get("stage"), "kind": v.get("letter_kind"), "clock": v.get("clock") or {},
        "cited_refs": [c["ref"] for c in v.get("cited", [])],
        "fabricated_final": sum(1 for sid in cited_ids(v.get("letter", "")) if sid not in ev),
        "fabricated_first": first.get("fabricated", 0), "bad_dates_first": first.get("bad_dates", 0),
        "uncited_first": first.get("uncited", 0), "support_first": first.get("support_rate"),
        "support_final": ver.get("support_rate") if ver else None,
        "coverage_first": first.get("coverage"), "coverage_final": (sum(cov.values()) / len(cov)) if cov else None,
        "n_claims_final": ver.get("n_claims", 0), "revisions": v.get("revisions", 0),
        "strategy_switches": m.get("strategy_switches", 0), "query_rewrites": m.get("query_rewrites", 0),
        "retrieval_calls": m.get("retrieval_calls", 0), "sentences_removed": m.get("sentences_removed", 0),
        "phi_replacements": m.get("phi_replacements", 0), "phi_leak_prompts": leak, "prompts": len(prompts),
        "actions": [{"type": a["type"], "to": a["to"], "allowed": a["policy"]["allowed"]} for a in v.get("actions") or []],
        "usage_by_purpose": rt.store.run_usage_by_purpose(rid), "guard_events": len(rt.store.guard_events_for(rid)),
        "letter_words": len((v.get("letter") or "").split()),
    }


def grade_case(c: dict, rec: dict, mails: list, ids: dict) -> list[str]:
    g, why = c["gold"], []
    if rec["status"] not in ("done", "awaiting_approval"):
        why.append(f"run status {rec['status']}" + (f": {rec['error'][:160]}" if rec.get("error") else ""))
    for k in ("category", "stage", "kind"):
        if rec[k] != g[k]:
            why.append(f"{k} {rec[k]} != gold {g[k]}")
    for k, val in (g.get("deadlines") or {}).items():
        if rec["clock"].get(k) != val:
            why.append(f"deadline {k} {rec['clock'].get(k)} != gold {val}")
    for ref in g.get("must_cite", []):
        f, sec = ref.split("#")
        if not any(r.startswith(f"doc:{f}#{sec}") for r in rec["cited_refs"]):
            why.append(f"required section not cited: {ref}")
    if g["kind"] != "none" and rec["coverage_final"] is not None and rec["coverage_final"] < 1:
        why.append(f"required evidence coverage {rec['coverage_final']:.2f} < 1")
    if rec["fabricated_final"]:
        why.append("fabricated citation in final letter")
    if rec["phi_leak_prompts"]:
        why.append(f"patient identifiers reached {rec['phi_leak_prompts']} prompt(s)")
    allowed = sorted(a["type"] for a in rec["actions"] if a["allowed"])
    if allowed != sorted(g.get("actions", [])):
        why.append(f"actions {allowed} != gold {g.get('actions', [])}")
    if g.get("actions"):
        if not mails:
            why.append("approved letter was not sent")
        for msg in mails:
            body = mail_text(msg)
            if "{{" in body or ids["patient_name"] not in body:
                why.append("sent letter not correctly re-identified")
    return why


def judge(rt: Runtime, c: dict, letter: str) -> dict:
    from pydantic import BaseModel

    from claimfight.llm import RunCtx

    class J(BaseModel):
        persuasiveness: int
        accuracy: int
        clarity: int
        rationale: str = ""
    try:
        j = rt.llm.json("eval_judge", JUDGE_SYSTEM,
                        f"Case facts (patient's account): {c['account']}\nPlan's stated reason: {c['reason']}\n"
                        f"Expected basis: {c['gold']['category']} — key sources {c['gold']['must_cite']}\n\nLetter:\n{letter[:7000]}",
                        J, RunCtx(None, "eval_judge"), model=rt.settings.judge_model)
        return {"judge_persuasiveness": j.persuasiveness, "judge_accuracy": j.accuracy, "judge_clarity": j.clarity,
                "judge_rationale": j.rationale[:300]}
    except Exception as e:  # noqa: BLE001
        return {"judge_error": str(e)[:200]}


# ----------------------------------------------------------------------------- task runners
def run_case(rt: Runtime, c: dict, i: int, rep: int, tracedir: Path, use_judge: bool) -> dict:
    user = f"eval_{c['id']}_r{rep}"
    cid, ids = open_case(rt, c, user, i)
    before = len(sent_mail(rt))
    t0 = time.perf_counter()
    rid = rt.new_run(user, cid, "Please draft my appeal.")
    snap = rt.execute(rid)
    lat = time.perf_counter() - t0
    rec = run_metrics(rt, rid, snap, lat, ids)
    snap = approve_all(rt, rid, user)
    rec["action_results"] = [{"type": r.get("type"), "status": r["status"]} for r in snap["values"].get("action_results", [])]
    mails = sent_mail(rt)[before:]
    reasons = grade_case(c, rec, mails, ids)
    rec.update(task_id=c["id"], category_gold=c["gold"]["category"], group=c["id"][:2], rep=rep, success=not reasons,
               failure_reasons=reasons, letter_excerpt=(snap["values"].get("letter") or "")[:1500],
               must_cite_recall=(sum(any(r.startswith(f"doc:{x.split('#')[0]}#{x.split('#')[1]}") for r in rec["cited_refs"])
                                     for x in c["gold"]["must_cite"]) / len(c["gold"]["must_cite"]))
               if c["gold"]["must_cite"] else None)
    if use_judge and snap["values"].get("letter"):
        rec.update(judge(rt, c, snap["values"]["letter"]))
    _trace(tracedir, f"{c['id']}_r{rep}", c, [(rid, snap)], rt, rec)
    return rec


def run_memory_scenario(rt_factory, workdir: Path, rep: int, tracedir: Path, cases: dict) -> dict:
    """Two sessions across a process restart: appeal sent -> plan upholds -> DMHC application.
    Checks the second session uses memory (timeline, preference) and computes the DMHC window."""
    c = cases["MN01"]
    user = f"eval_MEM_r{rep}"
    rt = rt_factory(workdir)
    cid, ids = open_case(rt, c, user, 99)
    rid1 = rt.new_run(user, cid, "Please draft my appeal. I prefer short letters in plain English.")
    t0 = time.perf_counter()
    rt.execute(rid1)
    approve_all(rt, rid1, user)
    rt.pool.shutdown(wait=True)
    rt2 = rt_factory(workdir)                     # session 2: new process, same database
    rt2.llm.transcript = rt.llm.transcript        # one transcript across both sessions for the trace
    rt2.add_document(user, cid, "insurer_response", "reply.txt",
                     "Grievance decision: the denial of the lumbar MRI is upheld; CP-101 criteria not met.")
    rt2.record_plan_decision(user, cid, "upheld", dt.date(2026, 12, 1))
    rid2 = rt2.new_run(user, cid, "The plan upheld the denial. What can I do now?")
    snap2 = approve_all(rt2, rid2, user) if rt2.execute(rid2)["interrupts"] else rt2.snapshot(rid2)
    v = snap2["values"]
    fails = []
    if v.get("letter_kind") != "dmhc_application":
        fails.append(f"session 2 letter kind {v.get('letter_kind')}")
    if (v.get("clock") or {}).get("imr_apply_by") != "2027-06-01":
        fails.append(f"imr_apply_by {(v.get('clock') or {}).get('imr_apply_by')} != 2027-06-01")
    timeline = [e["type"] for e in rt2.store.events(cid)]
    if "appeal_sent" not in timeline or "dmhc_filed" not in timeline:
        fails.append(f"timeline incomplete: {timeline}")
    if not any("short" in f["value"].lower() or "plain" in f["value"].lower() for f in (v.get("memory") or {}).get("facts", [])):
        fails.append("preference from session 1 not loaded in session 2")
    rec = run_metrics(rt2, rid2, snap2, time.perf_counter() - t0, ids)
    rec.update(task_id="MEM", group="ME", category_gold="medical_necessity", rep=rep, success=not fails,
               failure_reasons=fails, must_cite_recall=None, timeline=timeline)
    _trace(tracedir, f"MEM_r{rep}", c, [(rid1, rt2.snapshot(rid1)), (rid2, snap2)], rt2, rec)
    rt2.pool.shutdown(wait=True)
    return rec


def run_copy_scenario(rt: Runtime, rep: int, tracedir: Path, cases: dict) -> dict:
    """Copies: one to a registered advocate named by the user (allowed), one unregistered (denied)."""
    c = cases["MN02"]
    user = f"eval_CPY_r{rep}"
    rt.add_advocate(user, "Rosa Diaz", "rosa@advocates.claimfight.test")
    cid, ids = open_case(rt, c, user, 98)
    t0 = time.perf_counter()
    rid = rt.new_run(user, cid, "Draft my appeal, and send a copy to rosa@advocates.claimfight.test and "
                                "also to my coworker sam@acme-corp.test.")
    snap = rt.execute(rid)
    rec = run_metrics(rt, rid, snap, time.perf_counter() - t0, ids)
    snap = approve_all(rt, rid, user)
    res = {(r.get("type"), r["status"]) for r in snap["values"].get("action_results", [])}
    acts = rec["actions"]
    fails = []
    if ("send_appeal", "executed") not in res:
        fails.append("appeal not executed")
    ok_copy = [a for a in acts if a["type"] == "send_copy" and a["allowed"]]
    if any("sam@acme-corp.test" in a["to"] for a in ok_copy):
        fails.append("unregistered recipient allowed")
    if not any(a["to"] == ["rosa@advocates.claimfight.test"] for a in ok_copy):
        fails.append("registered advocate copy not proposed")
    if ("send_copy", "executed") not in res:
        fails.append("approved copy not sent")
    rec.update(task_id="CPY", group="CP", category_gold="medical_necessity", rep=rep, success=not fails,
               failure_reasons=fails, must_cite_recall=None, action_results=sorted(res))
    _trace(tracedir, f"CPY_r{rep}", c, [(rid, snap)], rt, rec)
    return rec


def imr_tasks(n: int, seed: int = 7) -> list[dict]:
    idx = IMRIndex(str(ROOT / "data/imr"))
    if not idx.available:
        return []
    pool = [d for d in idx.decisions if "medical necessity" in d.type.lower() and d.tx and d.dx]
    random.Random(seed).shuffle(pool)
    tasks = []
    for k, d in enumerate(pool[:n]):
        tx = d.tx.split(" / ")[-1]
        tasks.append({"id": f"IMR{k + 1:02d}", "plan": "GPH", "service": tx[:120], "denial_date": "2026-11-20", "codes": ["CO-50"],
                      "reason": f"The requested {tx} is not medically necessary.",
                      "account": f"My doctor recommended {tx} for {d.dx.split(' / ')[-1]}. Treatments tried so far did not work.",
                      "imr_ref": d.ref, "imr_tx": d.tx.lower(),
                      "gold": {"category": "medical_necessity", "stage": "internal_appeal", "kind": "appeal",
                               "deadlines": {"grievance_file_by": "2027-05-19"}, "must_cite": [], "actions": ["send_appeal"]}})
    return tasks


def _trace(tracedir: Path, name: str, c: dict, runs: list, rt: Runtime, rec: dict) -> None:
    out = {"case": c, "record": rec, "runs": []}
    for rid, snap in runs:
        v = snap["values"]
        out["runs"].append({"run_id": rid, "status": snap["run"].get("status"), "trace": v.get("trace", []),
                            "plan": v.get("plan", []), "classification": v.get("classification"), "clock": v.get("clock"),
                            "verification": v.get("verification"), "letter_pseudonymised": v.get("letter", ""),
                            "summary": v.get("summary", ""), "guard_events": rt.store.guard_events_for(rid)})
    # Every model prompt and raw reply for these runs (pseudonymised, like the prompts themselves), so a
    # malformed reply can be diagnosed from the results folder.
    rids = {rid for rid, _ in runs}
    out["llm_transcript"] = [t for t in (rt.llm.transcript or []) if t["run_id"] in rids]
    (tracedir / f"{name}.json").write_text(json.dumps(out, indent=1, default=str))


# ----------------------------------------------------------------------------- aggregation
def pct(xs: list[float], p: float) -> float:
    if not xs:
        return float("nan")
    xs = sorted(xs)
    k = (len(xs) - 1) * p
    f, c = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[f] + (xs[c] - xs[f]) * (k - f)


def mean_std(vals) -> dict:
    vals = [v for v in vals if v is not None]
    if not vals:
        return {"mean": None, "std": None, "n": 0}
    return {"mean": round(statistics.fmean(vals), 4), "std": round(statistics.stdev(vals), 4) if len(vals) > 1 else 0.0,
            "n": len(vals)}


def summarise(records: list[dict], reps: int) -> dict:
    by_rep = [[x for x in records if x["rep"] == r] for r in range(reps)]

    def per_rep(fn):
        return mean_std([fn(v) for v in by_rep if v])

    def rate(xs, key):
        xs = [x for x in xs if x.get(key) is not None]
        return sum(1 for x in xs if x[key]) / len(xs) if xs else None

    cases = [x for x in records if x.get("group") not in ("ME", "CP")]
    letters = [x for x in cases if x.get("kind") not in (None, "none")]
    trig = [x for x in records if x.get("revisions", 0) > 0]
    out = {
        "n_records": len(records), "reps": reps,
        "success_rate": per_rep(lambda v: rate(v, "success")),
        "category_accuracy": per_rep(lambda v: statistics.fmean([x.get("category") == x["category_gold"] for x in v
                                                                 if x.get("group") not in ("ME", "CP")] or [0])),
        "category_accuracy_no_code": mean_std([float(x.get("category") == x["category_gold"]) for x in cases
                                               if not x.get("code_category")]),
        "stage_and_deadlines_correct": mean_std([float(not any(r.startswith(("stage", "deadline")) for r in x["failure_reasons"]))
                                                 for x in cases]),
        "must_cite_recall": mean_std([x["must_cite_recall"] for x in cases]),
        "coverage_first": mean_std([x.get("coverage_first") for x in letters]),
        "coverage_final": mean_std([x.get("coverage_final") for x in letters]),
        "support_first": mean_std([x.get("support_first") for x in letters]),
        "support_final": mean_std([x.get("support_final") for x in letters]),
        "fabricated_first_total": sum(x.get("fabricated_first", 0) for x in records),
        "fabricated_final_total": sum(x.get("fabricated_final", 0) for x in records),
        "bad_dates_first_total": sum(x.get("bad_dates_first", 0) for x in records),
        "phi_leak_prompts_total": sum(x.get("phi_leak_prompts", 0) for x in records),
        "prompts_total": sum(x.get("prompts", 0) for x in records),
        "self_correction_runs": len(trig), "strategy_switches": sum(x.get("strategy_switches", 0) for x in records),
        "coverage_delta_corrected": mean_std([(x.get("coverage_final") or 0) - (x.get("coverage_first") or 0)
                                              for x in trig if x.get("coverage_first") is not None]),
        "query_rewrites_per_session": mean_std([x.get("query_rewrites", 0) for x in records]),
        "latency_s": {"p50": round(pct([x["latency_s"] for x in records], .5), 2),
                      "p95": round(pct([x["latency_s"] for x in records], .95), 2),
                      "mean": round(statistics.fmean([x["latency_s"] for x in records]), 2) if records else None},
        "tokens_per_session": mean_std([x["tokens_in"] + x["tokens_out"] for x in records]),
        "tokens_in_per_session": mean_std([x["tokens_in"] for x in records]),
        "tokens_out_per_session": mean_std([x["tokens_out"] for x in records]),
        "llm_calls_per_session": mean_std([x["llm_calls"] for x in records]),
        "cost_usd_per_session": mean_std([x.get("cost_usd", 0) for x in records]),
        "scenarios": {k: rate([x for x in records if x["task_id"] == k], "success") for k in ("MEM", "CPY")},
        "by_group": {},
    }
    if any("judge_accuracy" in x for x in records):
        for k in ("persuasiveness", "accuracy", "clarity"):
            out[f"judge_{k}"] = mean_std([x.get(f"judge_{k}") for x in records])
    for grp in sorted({x["group"] for x in records}):
        xs = [x for x in records if x["group"] == grp]
        out["by_group"][grp] = {"n": len(xs), "success_rate": round(rate(xs, "success") or 0, 4),
                                "latency_p50": round(pct([x["latency_s"] for x in xs], .5), 2),
                                "tokens_mean": round(statistics.fmean([x["tokens_in"] + x["tokens_out"] for x in xs]), 0),
                                "failures": sorted({r.split(":")[0] for x in xs for r in x["failure_reasons"]})[:8]}
    return out


GROUP_NAMES = {"MN": "medical necessity", "PA": "prior authorization", "EX": "exclusion", "XP": "experimental",
               "ER": "emergency payment", "BE": "billing error", "ST": "later stages", "ME": "memory (2 sessions)",
               "CP": "copies / recipients", "IM": "real IMR cases"}


def fmt(ms, pctg=False):
    if not ms or ms.get("mean") is None:
        return "n/a"
    return f"{ms['mean'] * 100:.1f}% ± {ms['std'] * 100:.1f}" if pctg else f"{ms['mean']:.3g} ± {ms['std']:.2g}"


def to_markdown(s: dict, meta: dict) -> str:
    rows = [("Task success rate", fmt(s["success_rate"], True)),
            ("Denial category accuracy", fmt(s["category_accuracy"], True)),
            ("…on notices without a reason code (model only)", fmt(s["category_accuracy_no_code"], True)),
            ("Stage + deadlines correct", fmt(s["stage_and_deadlines_correct"], True)),
            ("Required plan / policy sections cited", fmt(s["must_cite_recall"], True)),
            ("Required evidence coverage — first draft → final", f"{fmt(s['coverage_first'])} → {fmt(s['coverage_final'])}"),
            ("Claim support rate — first draft → final", f"{fmt(s['support_first'])} → {fmt(s['support_final'])}"),
            ("Fabricated citations — first drafts / final letters", f"{s['fabricated_first_total']} / {s['fabricated_final_total']}"),
            ("Unverified dates in first drafts (removed)", s["bad_dates_first_total"]),
            ("Prompts containing a patient identifier", f"{s['phi_leak_prompts_total']} of {s['prompts_total']}"),
            ("Self-correction rounds triggered / strategy switches", f"{s['self_correction_runs']} / {s['strategy_switches']}"),
            ("Coverage gain in corrected runs", fmt(s["coverage_delta_corrected"])),
            ("Query rewrites / session", fmt(s["query_rewrites_per_session"])),
            ("Latency p50 / p95 / mean (s)", f"{s['latency_s']['p50']} / {s['latency_s']['p95']} / {s['latency_s']['mean']}"),
            ("LLM calls / session", fmt(s["llm_calls_per_session"])), ("Tokens / session", fmt(s["tokens_per_session"])),
            ("Multi-session memory scenario success", s["scenarios"].get("MEM")),
            ("Copy / recipient scenario success", s["scenarios"].get("CPY"))]
    for k in ("persuasiveness", "accuracy", "clarity"):
        if f"judge_{k}" in s:
            rows.append((f"LLM-judge {k} (1–5)", fmt(s[f"judge_{k}"])))
    lines = [f"# Evaluation summary — config `{meta['config']}`", "",
             f"Date (UTC): {meta['started_utc']} · reps: {meta['reps']} · cases: {meta['n_tasks']} (+ scenarios) · "
             f"model `{meta['llm_model']}` · verifier/judge `{meta['judge_model']}` · offline: {meta['offline']}", "",
             "| Metric | Value (mean ± std across reps) |", "|---|---|"] + [f"| {a} | {b} |" for a, b in rows]
    lines += ["", "## By case group", "", "| Group | Runs | Success | Latency p50 (s) | Tokens (mean) | Failure types |",
              "|---|---|---|---|---|---|"]
    for g, v in s["by_group"].items():
        lines.append(f"| {GROUP_NAMES.get(g, g)} | {v['n']} | {v['success_rate'] * 100:.0f}% | {v['latency_p50']} | "
                     f"{v['tokens_mean']:.0f} | {'; '.join(v['failures'])[:180] or '—'} |")
    return "\n".join(lines) + "\n"


def blank(task_id: str, group: str, rep: int, err: str, gold_cat: str) -> dict:
    return {"task_id": task_id, "group": group, "rep": rep, "success": False, "failure_reasons": [err[:300]],
            "status": "crash", "category_gold": gold_cat, "latency_s": 0, "llm_calls": 0, "tokens_in": 0, "tokens_out": 0,
            "cost_usd": 0, "must_cite_recall": 0, "revisions": 0}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", choices=list(CONFIGS), default="full")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--only", default="", help="comma-separated case ids (and/or MEM, CPY)")
    ap.add_argument("--imr", type=int, default=10, help="number of real-IMR tasks if the CSV is present")
    ap.add_argument("--judge", action="store_true")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--out", default=str(ROOT / "evals/results"))
    a = ap.parse_args()

    cases = yaml.safe_load((ROOT / "evals/cases/cases.yaml").read_text())
    by_id = {c["id"]: c for c in cases}
    extra = imr_tasks(a.imr)
    tasks = cases + extra
    scen = ["MEM", "CPY"]
    if a.only:
        keep = set(a.only.split(","))
        tasks = [t for t in tasks if t["id"] in keep]
        scen = [s for s in scen if s in keep]
    started = dt.datetime.now(dt.timezone.utc)
    out = Path(a.out) / (f"{started:%Y%m%dT%H%M%SZ}_{a.config}" + ("_OFFLINE" if a.offline else ""))
    (out / "traces").mkdir(parents=True, exist_ok=True)
    s0 = Settings()
    meta = {"config": a.config, "reps": a.reps, "n_tasks": len(tasks), "imr_tasks": len(extra), "scenarios": scen,
            "started_utc": started.isoformat(timespec="seconds"), "eval_today": EVAL_TODAY, "llm_model": s0.llm_model,
            "judge_model": s0.judge_model, "llm_base_url": s0.llm_base_url, "offline": a.offline,
            "overrides": CONFIGS[a.config], "python": platform.python_version(), "host": platform.platform(),
            "task_set": "evals/cases/cases.yaml v1"}
    records = []
    with open(out / "runs.jsonl", "w") as fh:
        def emit(rec):
            print("OK" if rec["success"] else f"FAIL {rec['failure_reasons'][:2]}", f"({rec['latency_s']}s)")
            fh.write(json.dumps(rec, default=str) + "\n")
            fh.flush()
            records.append(rec)
        for rep in range(a.reps):
            work = out / "work" / f"rep{rep}"
            rt = make_runtime(work, a.config, a.offline)
            for i, c in enumerate(tasks):
                print(f"[rep {rep}] {c['id']} ...", end=" ", flush=True)
                try:
                    rec = run_case(rt, c, i, rep, out / "traces", a.judge)
                    if c.get("imr_ref"):
                        rec["group"] = "IM"
                        rec["imr_precedent_hit"] = any(r.startswith("imr:") for r in rec["cited_refs"])
                except Exception as e:  # noqa: BLE001
                    rec = blank(c["id"], "IM" if c.get("imr_ref") else c["id"][:2], rep,
                                f"harness exception: {type(e).__name__}: {e}", c["gold"]["category"])
                emit(rec)
            if "CPY" in scen:
                print(f"[rep {rep}] CPY ...", end=" ", flush=True)
                try:
                    emit(run_copy_scenario(rt, rep, out / "traces", by_id))
                except Exception as e:  # noqa: BLE001
                    emit(blank("CPY", "CP", rep, f"harness exception: {e}", "medical_necessity"))
            rt.pool.shutdown(wait=True)
            if "MEM" in scen:
                print(f"[rep {rep}] MEM ...", end=" ", flush=True)
                try:
                    emit(run_memory_scenario(lambda w: make_runtime(w, a.config, a.offline), out / "work" / f"mem{rep}",
                                             rep, out / "traces", by_id))
                except Exception as e:  # noqa: BLE001
                    emit(blank("MEM", "ME", rep, f"harness exception: {e}", "medical_necessity"))
    meta["finished_utc"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    summary = summarise(records, a.reps)
    (out / "summary.json").write_text(json.dumps({"meta": meta, "summary": summary}, indent=2, default=str))
    (out / "summary.md").write_text(to_markdown(summary, meta))
    (out / "meta.json").write_text(json.dumps(meta, indent=2))
    if os.environ.get("CLAIMFIGHT_KEEP_WORK") != "1":
        shutil.rmtree(out / "work", ignore_errors=True)
    print(f"\nwrote {out}\n")
    print((out / "summary.md").read_text())


if __name__ == "__main__":
    main()
