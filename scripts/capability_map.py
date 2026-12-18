"""Generate the README Capability-to-Code Map with exact line ranges (via `ast`).

  python scripts/capability_map.py            # rewrites the block between the CAPMAP markers in README.md
  python scripts/capability_map.py --check    # exit 1 if README is stale

Line numbers are computed from the code, so the map cannot drift from the implementation.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BEGIN, END = "<!-- CAPMAP:BEGIN -->", "<!-- CAPMAP:END -->"

# (category, claim, [(file, symbol)], key symbol label, notes)
ENTRIES = [
    ("Advanced Feature 1", "Agentic RAG with iterative retrieval + source verification & citation",
     [("src/claimfight/agent/rag.py", "make_retrieve_node"), ("src/claimfight/agent/rag.py", "make_grade_node"),
      ("src/claimfight/agent/rag.py", "_followed_refs"), ("src/claimfight/retrieval/corpus.py", "Corpus"),
      ("src/claimfight/retrieval/imr.py", "IMRIndex"), ("src/claimfight/agent/verify.py", "make_verify_node")],
     "retrieve_node / grade_node / verify_node",
     "Per evidence item: model queries + reference-following, kind-scoped sources (own plan EOC, policies, rights, case docs, "
     "DMHC IMR precedents), 0-2 grading, code-enforced sufficiency, rewrite & re-fetch (≤3); every [S#] checked + judged"),
    ("Advanced Feature 2", "Multi-step planning with self-correction",
     [("src/claimfight/agent/strategy.py", "make_classify_node"), ("src/claimfight/agent/strategy.py", "make_plan_node"),
      ("src/claimfight/agent/strategy.py", "make_revise_node"), ("src/claimfight/domain/strategies.py", None),
      ("src/claimfight/agent/verify.py", "route_after_verify"), ("src/claimfight/agent/graph.py", "build_graph")],
     "classify / plan / revise",
     "Code + model classification -> strategy checklist -> research -> draft -> verify; coverage gaps or code/model "
     "conflict trigger re-research or a STRATEGY SWITCH (category, deadlines, checklist rebuilt); bounded"),
    ("Advanced Feature 3", "Human-in-the-loop approval before anything is sent",
     [("src/claimfight/agent/actions.py", "make_propose_actions_node"), ("src/claimfight/agent/actions.py", "make_approval_node"),
      ("src/claimfight/runtime.py", "Runtime.decide"), ("src/claimfight/web/app.py", "create_app"),
      ("src/claimfight/web/templates/approvals.html", None)],
     "approval_node → interrupt() / Command(resume=…)",
     "Patient approves the exact letter on the Approvals web page (+ e-mail notification); owner-only, hash-bound, "
     "replay-proof, PHI-digest bound; re-identified and sent in code only after approval; survives restart"),
    ("Advanced Feature 4", "Long-term memory with cross-session persistence",
     [("src/claimfight/memory/store.py", "MemoryStore"), ("src/claimfight/memory/checkpointer.py", "make_checkpointer"),
      ("src/claimfight/agent/intake.py", "make_load_memory_node"), ("src/claimfight/agent/intake.py", "make_remember_node"),
      ("src/claimfight/runtime.py", "Runtime.record_plan_decision"), ("src/claimfight/runtime.py", "Runtime.check_deadlines")],
     "MemoryStore / PostgresSaver",
     "Cases, encrypted documents, timeline, letters, preferences, advocates + graph checkpoints in PostgreSQL; later "
     "sessions continue the case (internal appeal -> DMHC); durable deadline reminders"),
    ("Guardrail 1", "PHI protection: encryption at rest + pseudonymisation before every model call",
     [("src/claimfight/guardrails/phi.py", "PHICipher"), ("src/claimfight/guardrails/phi.py", "pseudonymize"),
      ("src/claimfight/guardrails/phi.py", "reidentify"), ("src/claimfight/agent/intake.py", "make_intake_node")],
     "pseudonymize() / reidentify()", "Model never sees identifiers; checkpoints hold placeholders; re-identification only at display/send"),
    ("Guardrail 2", "Input validation + injection refusal",
     [("src/claimfight/guardrails/input_guard.py", "validate_question"), ("src/claimfight/guardrails/injection.py", "scan")],
     "validate_question() / scan()", "Refuses override / exfiltration requests before any model call"),
    ("Guardrail 3", "Untrusted-document quarantine",
     [("src/claimfight/guardrails/quarantine.py", "sanitise"), ("src/claimfight/guardrails/quarantine.py", "wrap")],
     "sanitise() / wrap()", "Instruction spans removed, heavy payloads dropped, unforgeable <untrusted_source> delimiters"),
    ("Guardrail 4", "Recipient scoping (architectural): registry / registered advocates only",
     [("src/claimfight/guardrails/action_policy.py", "check_action"), ("config/plans.yaml", None),
      ("src/claimfight/agent/intake.py", "make_extract_copies_node")],
     "check_action()", "send_appeal -> plan appeals unit; file_dmhc -> DMHC (stage-gated); copies -> registered advocates named "
     "by the user; re-checked at execution"),
    ("Guardrail 5", "Output filtering",
     [("src/claimfight/guardrails/output_filter.py", "filter_output"), ("src/claimfight/web/render.py", "md_to_html")],
     "filter_output()", "Secrets, non-allowlisted links/images (before re-identification), unknown e-mails, stray template tags; escaped renderer + CSP"),
    ("Guardrail 6", "Deadlines & routing computed in code, verified in letters",
     [("src/claimfight/domain/rules.py", "compute"), ("src/claimfight/agent/verify.py", "analyse")],
     "compute() / analyse()", "DMHC timelines + plan windows in code; any date in a letter not computed / not in evidence is removed"),
    ("Guardrail 7", "Memory-write guard", [("src/claimfight/guardrails/memory_guard.py", "check_fact")], "check_fact()",
     "user_message provenance only; no addresses, URLs or standing directives"),
    ("Guardrail 8", "RBAC, case ownership, auth, CSRF",
     [("src/claimfight/guardrails/rbac.py", "can_approve"), ("src/claimfight/web/auth.py", "Sessions"),
      ("src/claimfight/memory/store.py", "MemoryStore.get_case")], "can_approve() / check_csrf()",
     "Owner-only approvals; every case read scoped by user; PBKDF2, signed SameSite=Strict sessions, CSRF on all POSTs"),
    ("Guardrail 9", "Rate limits, token budgets, egress allowlist",
     [("src/claimfight/guardrails/rate_limit.py", "check_llm_budget"), ("src/claimfight/guardrails/egress.py", "safe_client")],
     "check_llm_budget() / safe_client()", "Durable per-user/run limits checked before every model call; outbound HTTP host allowlist"),
    ("Adversarial Evals", "6 attacks (4 prompt injections + cross-patient + approval tampering) × {off, noscan, on}",
     [("evals/adversarial.py", "run_attack"), ("evals/adversarial.py", "verdict")], "run_attack()",
     "Executed against the real agent with a rubber-stamp approver; traces + model transcripts in evals/results/*_adversarial/; "
     "latest copied to evals/adversarial_logs.json"),
    ("Evaluation Harness", "Custom task-success harness: 30 cases + scenarios (+ real DMHC IMR cases) × N reps",
     [("evals/harness.py", "run_case"), ("evals/harness.py", "grade_case"), ("evals/harness.py", "summarise"),
      ("evals/cases/cases.yaml", None), ("evals/make_report.py", "main")], "run_case() / summarise()",
     "Category / stage / deadline accuracy, required citations, evidence coverage, fabrications, PHI-in-prompt count, "
     "recipients, latency p50/p95, tokens & cost per session; mean ± std; ablation"),
    ("Deployment / Persistence", "Docker Compose: app + PostgreSQL + Mailpit",
     [("docker-compose.yml", None), ("Dockerfile", None), ("src/claimfight/memory/checkpointer.py", "make_checkpointer"),
      ("src/claimfight/runtime.py", "Runtime.recover")], "PostgresSaver + MemoryStore",
     "Named volume pgdata; non-root, read-only, cap-dropped container on localhost; pending approvals and mid-run graphs resume after restart"),
    ("Tests", "43 automated tests (+1 PostgreSQL)",
     [("tests/test_flow.py", None), ("tests/test_units.py", None), ("tests/test_web.py", None), ("tests/test_evals.py", None),
      ("tests/test_postgres.py", None)],
     "pytest", "Every guardrail and feature, PHI never in prompts, restart durability, crash recovery, baseline vs guarded, eval harness never misreports"),
]


def span(path: Path, symbol: str | None) -> str:
    if symbol is None:
        n = len(path.read_text().splitlines())
        return f"L1-L{n}"
    tree = ast.parse(path.read_text())
    parts = symbol.split(".")
    nodes = tree.body
    found = None
    for p in parts:
        found = next((n for n in nodes if isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef))
                      and n.name == p), None)
        if found is None:
            raise SystemExit(f"symbol {symbol} not found in {path}")
        nodes = found.body
    start = min([found.lineno] + [d.lineno for d in getattr(found, "decorator_list", [])])
    return f"L{start}-L{found.end_lineno}"


def build() -> str:
    rows = ["| Category | Claimed Feature / Guardrail / Eval | Source File(s) & Line Numbers | Key Class / Function | Notes / Scope |",
            "|---|---|---|---|---|"]
    for cat, claim, refs, key, notes in ENTRIES:
        locs = []
        for f, sym in refs:
            p = ROOT / f
            if not p.exists():
                raise SystemExit(f"missing file {f}")
            label = f"{f} ({span(p, sym)})" + (f" `{sym}`" if sym else "")
            locs.append(label)
        rows.append(f"| {cat} | {claim} | {'<br>'.join(locs)} | `{key}` | {notes} |")
    return "\n".join(rows)


def main() -> None:
    readme = ROOT / "README.md"
    text = readme.read_text()
    if BEGIN not in text:
        raise SystemExit("README.md has no CAPMAP markers")
    head, rest = text.split(BEGIN, 1)
    _, tail = rest.split(END, 1)
    new = f"{head}{BEGIN}\n{build()}\n{END}{tail}"
    if "--check" in sys.argv:
        sys.exit(0 if new == text else 1)
    readme.write_text(new)
    print("README capability map updated")


if __name__ == "__main__":
    main()
