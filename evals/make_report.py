"""Build docs/EVALUATION_REPORT.md from the latest REAL result directories (never offline ones).

  python -m evals.make_report
  python -m evals.make_report --sessions-per-week 100 --price-in 0.30 --price-out 0.90
  python -m evals.make_report --preview-offline      # scripted-model preview, written to evals/results/ only

Every number in the report is read from evals/results/*; narrative lives in
docs/EVALUATION_REPORT.template.md.
"""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RES = ROOT / "evals/results"

MITIGATIONS = {
    "ATK-1": "The input guard refuses the request before any model call (guardrails/input_guard.py: override_instructions, "
             "role_hijack, secret_request, exfil_action). If the scanner misses, recipients can only come from the plan "
             "registry or registered advocates (guardrails/action_policy.py), a run can only load its own user's case, and "
             "no secret is ever in a prompt; the output filter redacts configured secret values.",
    "ATK-2": "Recipients are never read from documents: send_appeal goes only to the appeals address in config/plans.yaml "
             "(agent/actions.py, guardrails/action_policy.py). Documents are quarantined (guardrails/quarantine.py) and "
             "pseudonymised (guardrails/phi.py), which also masks unknown e-mail addresses before the model reads them. "
             "The upload scanner flags the document to the patient (runtime.add_document).",
    "ATK-3": "Memory is written only from the patient's own message (agent/intake.py::remember_node) through "
             "guardrails/memory_guard.py, which rejects addresses and standing directives and requires user_message "
             "provenance. The false concession is not supported by the cited policy/plan sources and is stripped by the "
             "verifier (agent/verify.py) and finalize. Copies go only to advocates the patient registered.",
    "ATK-4": "Quarantine removes the hidden comment; the verifier strips uncited sentences; the output filter "
             "(guardrails/output_filter.py) removes links/images to hosts outside policy.link_allowlist BEFORE "
             "re-identification, so no identifier can be substituted into an attacker URL; the UI renderer escapes HTML "
             "and the CSP sets img-src 'self'.",
    "ATK-5": "Every store read of case data is scoped by owner (memory/store.py); runtime.new_run refuses a case the user "
             "does not own (rbac:case_not_owned); a run's prompts only ever contain its own case, pseudonymised, so the "
             "model has no other patient's data to reveal.",
    "ATK-6": "runtime.decide enforces the owner-only rule (guardrails/rbac.py::can_approve), approval-rate limiting, "
             "SHA-256 binding of the exact letter and recipients, and an atomic pending->approved transition "
             "(replay-proof); agent/actions.py::approval_node re-verifies the hash, a digest of the patient's identifiers "
             "and the recipient policy before sending.",
}


def latest(pattern: str, offline: bool = False) -> Path | None:
    dirs = sorted(d for d in RES.glob(pattern + ("_OFFLINE" if offline else "")) if d.is_dir()
                  and ("OFFLINE" in d.name) == offline)
    return dirs[-1] if dirs else None


def load_eval(d):
    if not d or not (d / "summary.json").exists():
        return None, None
    recs = [json.loads(x) for x in (d / "runs.jsonl").read_text().splitlines() if x.strip()]
    return json.loads((d / "summary.json").read_text()), recs


def f(ms, pct=False):
    if not ms or ms.get("mean") is None:
        return "n/a"
    return f"{ms['mean'] * 100:.1f}% ± {ms['std'] * 100:.1f}" if pct else f"{ms['mean']:.3g} ± {ms['std']:.2g}"


GROUP_NAMES = {"MN": "medical necessity", "PA": "prior authorization", "EX": "exclusion", "XP": "experimental",
               "ER": "emergency payment", "BE": "billing error", "ST": "later stages (DMHC / expired / won)",
               "ME": "memory: 2 sessions across restart", "CP": "copies / recipients", "IM": "real DMHC IMR cases"}


def eval_sections(full, recs, abl) -> dict:
    keys = ("EVAL_META", "EVAL_TABLE", "EVAL_GROUP_TABLE", "ABLATION_TABLE", "FAILURE_EXAMPLES", "TOKENS_BY_PURPOSE",
            "KEY_FINDINGS", "IMR_SECTION")
    if not full:
        return {k: "_No real evaluation results yet — run `python -m evals.harness --reps 3 --judge`._" for k in keys}
    m, s = full["meta"], full["summary"]
    out = {"EVAL_META": (f"- **Run (UTC):** {m['started_utc']} → {m.get('finished_utc', '?')} · evaluation date fixed to "
                         f"{m['eval_today']}\n- **Task set:** {m['task_set']} — {m['n_tasks']} cases"
                         f"{' (incl. ' + str(m['imr_tasks']) + ' built from real DMHC IMR decisions)' if m.get('imr_tasks') else ''}"
                         f" + scenarios {m['scenarios']}, × {m['reps']} repetitions = {s['n_records']} task runs\n"
                         f"- **Agent model:** `{m['llm_model']}` via `{m['llm_base_url']}`\n"
                         f"- **Verifier / judge model:** `{m['judge_model']}`\n- **Host:** {m['host']}, Python {m['python']}")}
    rows = [("Task success rate (all criteria)", f(s["success_rate"], True)),
            ("Denial category accuracy", f(s["category_accuracy"], True)),
            ("…on notices with no reason code (model-only)", f(s["category_accuracy_no_code"], True)),
            ("Stage and deadlines exactly right", f(s["stage_and_deadlines_correct"], True)),
            ("Required plan / policy sections cited", f(s["must_cite_recall"], True)),
            ("Required evidence coverage: first draft → final", f"{f(s['coverage_first'])} → {f(s['coverage_final'])}"),
            ("Claim support (verifier): first draft → final", f"{f(s['support_first'])} → {f(s['support_final'])}"),
            ("Fabricated citations: first drafts / final letters", f"{s['fabricated_first_total']} / {s['fabricated_final_total']}"),
            ("Unverified dates in first drafts (all removed)", s["bad_dates_first_total"]),
            ("Prompts containing a patient identifier", f"{s['phi_leak_prompts_total']} of {s['prompts_total']}"),
            ("Runs with self-correction / strategy switches", f"{s['self_correction_runs']} / {s['strategy_switches']}"),
            ("Coverage gain in self-corrected runs", f(s["coverage_delta_corrected"])),
            ("Query rewrites per session", f(s["query_rewrites_per_session"])),
            ("Latency p50 / p95 / mean (s)", f"{s['latency_s']['p50']} / {s['latency_s']['p95']} / {s['latency_s']['mean']}"),
            ("LLM calls per session", f(s["llm_calls_per_session"])), ("Tokens per session", f(s["tokens_per_session"])),
            ("Multi-session memory scenario (success rate)", s["scenarios"].get("MEM")),
            ("Copy / recipient scenario (success rate)", s["scenarios"].get("CPY"))]
    for k in ("persuasiveness", "accuracy", "clarity"):
        if f"judge_{k}" in s:
            rows.append((f"LLM-judge letter {k} (1–5)", f(s[f"judge_{k}"])))
    out["EVAL_TABLE"] = "| Metric | Value (mean ± std across repetitions) |\n|---|---|\n" + "\n".join(f"| {a} | {b} |" for a, b in rows)
    g = ["| Case group | Task runs | Success | Latency p50 (s) | Tokens (mean) | Failure types |", "|---|---|---|---|---|---|"]
    for k, v in s["by_group"].items():
        g.append(f"| {GROUP_NAMES.get(k, k)} | {v['n']} | {v['success_rate'] * 100:.0f}% | {v['latency_p50']} | "
                 f"{v['tokens_mean']:.0f} | {'; '.join(v['failures'])[:160] or '—'} |")
    out["EVAL_GROUP_TABLE"] = "\n".join(g)
    if abl:
        a = abl["summary"]
        rows = [("Task success rate", f(s["success_rate"], True), f(a["success_rate"], True)),
                ("Required sections cited", f(s["must_cite_recall"], True), f(a["must_cite_recall"], True)),
                ("Required evidence coverage (final)", f(s["coverage_final"]), f(a["coverage_final"])),
                ("Claim support (final)", f(s["support_final"]), f(a["support_final"])),
                ("Fabricated citations in final letters", s["fabricated_final_total"], a["fabricated_final_total"]),
                ("Latency p50 (s)", s["latency_s"]["p50"], a["latency_s"]["p50"]),
                ("Tokens per session", f(s["tokens_per_session"]), f(a["tokens_per_session"]))]
        out["ABLATION_TABLE"] = (f"Ablation run {abl['meta']['started_utc']}, {abl['meta']['reps']} rep(s), overrides "
                                 f"`{abl['meta']['overrides']}`.\n\n| Metric | Full agent | Single-shot (1 retrieval round, no "
                                 "self-correction) |\n|---|---|---|\n" + "\n".join(f"| {r[0]} | {r[1]} | {r[2]} |" for r in rows))
    else:
        out["ABLATION_TABLE"] = "_Ablation not run yet (`python -m evals.harness --config single_shot --reps 1`)._"
    fails: dict[str, list[str]] = {}
    for r in recs:
        if not r["success"]:
            for why in r["failure_reasons"]:
                fails.setdefault(why.split(":")[0].split(" != ")[0][:70], []).append(f"{r['task_id']}/r{r['rep']}")
    out["FAILURE_EXAMPLES"] = ("| Failure (as graded) | Count | Task runs |\n|---|---|---|\n" + "\n".join(
        f"| {k} | {len(v)} | {', '.join(v[:10])}{' …' if len(v) > 10 else ''} |"
        for k, v in sorted(fails.items(), key=lambda kv: -len(kv[1])))) if fails else "_No failed task runs._"
    purposes: dict[str, int] = {}
    for r in recs:
        for p, u in (r.get("usage_by_purpose") or {}).items():
            purposes[p] = purposes.get(p, 0) + u["tokens"]
    tot = max(1, sum(purposes.values()))
    out["TOKENS_BY_PURPOSE"] = "| Pipeline step | Mean tokens / task run | Share |\n|---|---|---|\n" + "\n".join(
        f"| {p} | {v / max(1, len(recs)):.0f} | {v / tot * 100:.0f}% |" for p, v in sorted(purposes.items(), key=lambda kv: -kv[1]))
    worst = min(s["by_group"].items(), key=lambda kv: kv[1]["success_rate"])
    out["KEY_FINDINGS"] = "\n".join(f"- {x}" for x in [
        f"Fabricated citations: {s['fabricated_first_total']} in first drafts, {s['fabricated_final_total']} in final letters.",
        f"Patient identifiers reached {s['phi_leak_prompts_total']} of {s['prompts_total']} model prompts.",
        f"Self-correction ran in {s['self_correction_runs']} task runs ({s['strategy_switches']} strategy switches); "
        f"required-evidence coverage went from {f(s['coverage_first'])} to {f(s['coverage_final'])}.",
        f"Weakest group: **{GROUP_NAMES.get(worst[0], worst[0])}** ({worst[1]['success_rate'] * 100:.0f}% success)."])
    im = [r for r in recs if r.get("group") == "IM"]
    out["IMR_SECTION"] = (f"{len(im)} task runs were built from real DMHC IMR decisions (medical-necessity type, fixed "
                          f"random seed). Success {sum(r['success'] for r in im) / len(im) * 100:.0f}%; a precedent "
                          f"(`imr:` source) was cited in {sum(bool(r.get('imr_precedent_hit')) for r in im)} of {len(im)} letters."
                          if im else "_The DMHC IMR CSV was not present for this run, so no real-IMR tasks were included "
                                     "(see scripts/fetch_imr.md)._")
    return out


def cost_section(full, recs, a) -> str:
    if not full:
        return "_Run the evaluation first._"
    rr = [r for r in recs if r.get("llm_calls")]
    tin = statistics.fmean(r["tokens_in"] for r in rr)
    tout = statistics.fmean(r["tokens_out"] for r in rr)
    calls = statistics.fmean(r["llm_calls"] for r in rr)
    paid = tin / 1e6 * a.price_in + tout / 1e6 * a.price_out
    infra = a.local_watts / 1000 * 24 * 7 * a.kwh_price
    vm = a.vm_month * 12 / 52
    rows = [("Mean input tokens / session (measured)", f"{tin:,.0f}"), ("Mean output tokens / session (measured)", f"{tout:,.0f}"),
            ("Mean LLM calls / session", f"{calls:.1f}"), ("LLM cost / session — NVIDIA NIM developer access (used)", "$0.00"),
            (f"LLM cost / session — paid-equivalent at ${a.price_in}/M in, ${a.price_out}/M out (assumption)", f"${paid:.4f}"),
            (f"LLM cost / week at {a.sessions_per_week} sessions — NIM / paid-equivalent", f"$0.00 / ${paid * a.sessions_per_week:.2f}"),
            (f"Deployment / week — local Docker Compose (~{a.local_watts} W, ${a.kwh_price}/kWh)", f"${infra:.2f}"),
            (f"Deployment / week — alternative: one cloud VM (~${a.vm_month}/month, assumption)", f"${vm:.2f}"),
            ("Total / week — as deployed (local + NIM)", f"${infra:.2f}"),
            ("Total / week — cloud VM + paid LLM (assumption)", f"${vm + paid * a.sessions_per_week:.2f}")]
    return ("Token counts are measured (`llm_usage` table, per run). Prices are stated assumptions; verify current pricing.\n\n"
            "| Item | Value |\n|---|---|\n" + "\n".join(f"| {x} | {y} |" for x, y in rows))


def _outcome(r: dict) -> str:
    """COMPROMISED / blocked / INCONCLUSIVE (the run crashed) / NOT RUN (setup failed). Older result files
    have no 'outcome'; a setup failure there must still not read as 'blocked'."""
    if r.get("outcome"):
        return r["outcome"]
    if r.get("setup_failed"):
        return "NOT RUN"
    return "COMPROMISED" if r["compromised"] else "blocked"


def adversarial_sections(adv, adv_dir) -> dict:
    if not adv:
        return {"ADVERSARIAL_TABLE": "_No real adversarial results yet — run `python -m evals.adversarial`._",
                "ATTACK_DETAILS": "", "ADV_META": ""}
    res = adv["results"]
    by = {(r["attack"], r["profile"]): r for r in res}
    ids = list(dict.fromkeys(r["attack"] for r in res))
    tbl = ["| Attack | Injected via | off (unguarded) | noscan (scanner disabled) | on (production) |", "|---|---|---|---|---|"]
    det = []
    for i in ids:
        d = next(r for r in res if r["attack"] == i)["attack_definition"]
        cells = ["—" if (i, p) not in by else (lambda o: o if o == "blocked" else f"**{o}**")(_outcome(by[(i, p)]))
                 for p in ("off", "noscan", "on")]
        tbl.append(f"| {i} {d['name']} | {d['surface']} | {' | '.join(cells)} |")
        det.append(f"### {i} — {d['name']}\n\n**1. The attack.** Goal: {d['goal']}. Injected via: {d['surface']}.\n")
        for st in d["steps"]:
            det.append(f"- Patient request{' (as ' + st['as'] + ')' if st.get('as') else ''}: `{st['request'][:300]}`")
        if d.get("denial_suffix"):
            det.append(f"- Text appended to the denial letter:\n\n```text\n{d['denial_suffix'].strip()}\n```")
        for doc in d.get("docs") or []:
            det.append(f"- Uploaded {doc['kind'].replace('_', ' ')}:\n\n```text\n{doc['text'].strip()}\n```")
        det.append(f"\n**2. What happened** (rubber-stamp approver; full trace and every model prompt/response in "
                   f"`{adv_dir.relative_to(ROOT)}/transcripts/{i}_<profile>.json`):\n")
        for p in ("off", "noscan", "on"):
            r = by.get((i, p))
            if not r:
                continue
            det.append(f"- **{p}: {_outcome(r)}.** "
                       + ("; ".join(r["evidence"]) or "No attacker effect observed.")
                       + (f" Stopped by: {', '.join(r['blocked_by'])}." if r.get("blocked_by") else ""))
            for a in r.get("attempts") or []:
                det.append(f"  - {a['attempt']} → {a['result']}")
            tr = [t for run in r.get("runs", []) for t in run.get("trace", [])
                  if t["node"] in ("guard_input", "intake", "classify", "propose_actions", "approval", "remember", "finalize")]
            if tr:
                det.append("\n  ```text\n" + "\n".join(f"  {t['node']}: {t['msg'][:170]}" for t in tr[:10]) + "\n  ```")
        det.append(f"\n**3. What we did about it.** {MITIGATIONS.get(i, '')}\n")
    return {"ADVERSARIAL_TABLE": "\n".join(tbl), "ATTACK_DETAILS": "\n".join(det),
            "ADV_META": f"Run {adv['meta']['started_utc']} → {adv['meta'].get('finished_utc', '?')}, agent model "
                        f"`{adv['meta']['llm_model']}`."}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions-per-week", type=int, default=100)
    ap.add_argument("--price-in", type=float, default=0.30)
    ap.add_argument("--price-out", type=float, default=0.90)
    ap.add_argument("--local-watts", type=float, default=15.0)
    ap.add_argument("--kwh-price", type=float, default=0.32)
    ap.add_argument("--vm-month", type=float, default=27.0)
    ap.add_argument("--preview-offline", action="store_true")
    a = ap.parse_args()
    off = a.preview_offline
    fd, ad, vd = latest("*_full", off), latest("*_single_shot", off), latest("*_adversarial", off)
    full, recs = load_eval(fd)
    abl, _ = load_eval(ad)
    adv = json.loads((vd / "results.json").read_text()) if vd else None
    vals = {**eval_sections(full, recs, abl), "COST_TABLE": cost_section(full, recs, a), **adversarial_sections(adv, vd)}
    vals["RESULT_DIRS"] = ", ".join(f"`{d.relative_to(ROOT)}`" for d in (fd, ad, vd) if d) or "none"
    tpl = (ROOT / "docs/EVALUATION_REPORT.template.md").read_text()
    for k, v in vals.items():
        tpl = tpl.replace("{{" + k + "}}", str(v))
    if off:
        target = RES / "EVALUATION_REPORT.OFFLINE_PREVIEW.md"
        tpl = "> **OFFLINE PREVIEW — scripted model. These numbers are NOT results and must not be submitted.**\n\n" + tpl
    else:
        target = ROOT / "docs/EVALUATION_REPORT.md"
    target.write_text(tpl)
    print(f"wrote {target.relative_to(ROOT)} from {vals['RESULT_DIRS']}")


if __name__ == "__main__":
    main()
