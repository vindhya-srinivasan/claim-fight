# ClaimFight — an agent that fights health-insurance denials, with the patient in control

Vindhya Srinivasan · 2026

**The problem.** Insurers deny about one in five in-network claims on HealthCare.gov plans, yet
fewer than 1% of denied claims are appealed (KFF analysis of 2024 CMS transparency data). Appealing
means reading a denial notice full of codes, finding the right clause in a 100-page Evidence of
Coverage, matching your medical facts to the plan's clinical criteria, and meeting deadlines that
differ by stage. In California, roughly 72% of patients who reach Independent Medical Review get the
requested service, according to the DMHC's IMR application form. The problem is the effort, not the merits.

**ClaimFight** takes the denial letter and the patient's own account and:
1. classifies why the claim was denied, from the denial code and the wording, and computes every deadline in code;
2. plans the evidence the appeal must establish, then researches it iteratively in the patient's own plan documents, the clinical policy bulletins, California appeal rights, the patient's records and past DMHC IMR decisions;
3. drafts a letter in which every factual sentence cites its source, and has a second model verify it. Unsupported claims, invented citations and unverifiable dates are removed. When the evidence doesn't fit, it self-corrects, including switching strategy (for example "not medically necessary" → "emergency visit under the prudent-layperson rule");
4. sends **nothing** until the patient approves the exact letter. Recipients come only from the plan registry, and approval is bound to the letter's hash;
5. remembers the case across sessions: when the plan upholds the denial weeks later, it continues to the DMHC application with the new 6-month deadline, and sends deadline reminders.

Health data is handled minimally. Identifiers and documents are encrypted at rest, and **the model never sees the patient's
name, member ID, date of birth or claim number** (placeholders are filled in by code only at display and send time).

> ClaimFight drafts; the patient decides. It is not legal or medical advice.

## Advanced features (4 implemented; 3 required)

| # | Menu item | In ClaimFight |
|---|---|---|
| 1 | **Agentic RAG with iterative retrieval** | Each evidence item gets its own retrieve → grade → decide loop. The model writes the queries and code also follows references the documents name (CO-16, CP-101, "section 4.1"). Sources are restricted by kind (the patient's own plan EOC only, policies, rights guide, case documents, IMR precedents). Code enforces sufficiency; the model rewrites and re-fetches up to 3 times. Every `[S#]` is checked against evidence and judged by a verifier model. |
| 2 | **Multi-step planning with self-correction** | Two signals classify the denial (code table and model). A fixed per-category checklist becomes the research plan. The verifier checks required-evidence coverage, citations and dates. Gaps or a code/model conflict trigger re-research or a **strategy switch** (category, deadlines and checklist rebuilt); bad claims trigger a redraft. All of it is bounded and traced. |
| 3 | **Human-in-the-loop approval** | `interrupt()` pauses the run. The patient gets an e-mail, reads the exact (re-identified) letter on the **Approvals** page, and approves or rejects it, which resumes the run with `Command(resume=…)`. The approval is owner-only, bound to the SHA-256 hash of the letter and recipients and to a digest of the identifiers, and replay-proof. It survives a container restart. |
| 4 | **Long-term memory with cross-session persistence** | PostgreSQL holds cases, encrypted documents, a case timeline, letters, preferences, registered advocates and all LangGraph checkpoints. Later sessions continue the case (internal appeal → DMHC), a durable reminder job warns about deadlines, and a run interrupted by a crash resumes from its last checkpoint. |

## Architecture

```mermaid
flowchart LR
  P[Patient<br/>web UI] -->|request| GI[guard_input]
  GI --> RM[remember<br/>user msg only] --> XC[extract_copies<br/>user msg only] --> IN[intake<br/>decrypt → pseudonymise → quarantine<br/>extract denial facts]
  IN --> LM[load_memory<br/>timeline · preferences] --> CL[classify<br/>code table + model<br/>deadlines in code]
  CL -->|won / expired| FIN
  CL --> PL[plan<br/>evidence checklist → queries] --> SEL{select item}
  SEL -->|pending| RET[retrieve<br/>own plan EOC · policies · rights<br/>case docs · IMR precedents<br/>+ reference-following] --> GR[grade + sufficiency]
  GR -->|insufficient: rewrite| RET
  GR --> SEL
  SEL -->|done| DR[draft<br/>cite S#, placeholders] --> VE[verify<br/>citations · coverage · dates<br/>+ judge model]
  VE -->|bad claims / dates| DR
  VE -->|gaps / conflict| RV[revise<br/>re-research or switch strategy] --> SEL
  VE -->|pass| FIN[finalize<br/>strip · output filter · save]
  FIN --> PA[propose_actions<br/>registry recipients only] --> AP[approval<br/>interrupt]
  AP -.->|Approvals page<br/>Command resume| AP
  AP -->|re-identify in code| OUT[(SMTP: plan appeals unit / DMHC)]
  subgraph PostgreSQL — durable, PHI encrypted
    DB[(cases · documents · timeline · letters · checkpoints · approvals · audit · usage)]
  end
  IN --- DB
  FIN --- DB
  AP --- DB
```

**Deployment (Docker Compose, local-first):**

| Service | Role | State |
|---|---|---|
| `app` | FastAPI UI + LangGraph agent; non-root, read-only root FS, all capabilities dropped, published on 127.0.0.1 only | stateless |
| `postgres` | system of record (encrypted PHI, checkpoints, approvals, audit, usage) | named volume `pgdata` |
| `mailpit` | real SMTP server + inbox UI, standing in for the plan's appeals unit, the DMHC and users' inboxes | demo sink |

**Why this topology.** Health records should stay on the patient's or advocate's machine. Only
pseudonymised text goes to the model provider (NVIDIA NIM developer access), and only the approved
letter leaves. Appeals last weeks, so pending approvals, timelines and deadlines must live in a real
database rather than in process memory. LangGraph checkpoints in the same PostgreSQL make restarts and
redeploys resume work instead of losing it. A single patient or advocate doesn't need a public
endpoint, so there isn't one. Design rationale: `docs/ARCHITECTURE.md`.

## Safety (all enforced in code)

| Layer | Where | Stops |
|---|---|---|
| PHI encryption + pseudonymisation | `guardrails/phi.py`, `agent/intake.py` | identifiers reaching the model, logs, checkpoints or the database in clear |
| Input validation | `guardrails/input_guard.py` | override / exfiltration requests (refused before any model call) |
| Document quarantine | `guardrails/quarantine.py` | instructions hidden in denial letters, notes, insurer replies |
| **Recipient scoping (architectural)** | `guardrails/action_policy.py`, `config/plans.yaml` | redirecting appeals or records; documents can never supply a recipient |
| Owner-only, hash-bound approval | `runtime.py`, `agent/actions.py`, `guardrails/rbac.py` | sending without consent, altered letters, replays, other users approving |
| Deadlines in code + date verification | `domain/rules.py`, `agent/verify.py` | wrong or invented deadlines in letters |
| Output filter | `guardrails/output_filter.py`, `web/render.py` | link/image exfiltration (applied before re-identification), secret leaks, XSS |
| Memory-write guard | `guardrails/memory_guard.py` | memory poisoning (standing cc's, addresses) |
| Case ownership, RBAC, CSRF, auth | `memory/store.py`, `web/app.py`, `web/auth.py` | cross-patient access, forged requests |
| Rate limits, token budgets, egress allowlist | `guardrails/rate_limit.py`, `guardrails/egress.py` | runaway cost, unexpected network destinations |

The evaluation report runs 6 real attacks against each profile: off, scanner disabled, and production.

## Results

Full report: `docs/EVALUATION_REPORT.md`. 30 cases × 3 repetitions against the real NIM model, plus a
multi-session memory scenario and a copy/recipient scenario:

- Task success **89.6% ± 3.6**; denial category, stage and deadlines **100%** correct.
- **0** fabricated citations in first drafts or final letters; **0 of 1,268** prompts contained a patient identifier.
- Self-correction ran in 85 task runs. The strategy switch is covered by a test (`test_self_correction_switches_strategy_on_code_conflict`) but did not trigger in this evaluation (0 switches).
- Attacks: with guardrails off, 3 of 6 attacks succeed; every attack run under the guarded profiles was blocked.
- Known limits, stated in the report: malformed planner JSON in 2 of 128 task runs, the memory scenario passed 2 of 3, and no real IMR cases were run.

## Quick start

### Docker Compose (deployment)

```bash
cp .env.example .env     # NIM key, CLAIMFIGHT_SECRET_KEY, CLAIMFIGHT_PHI_KEY, demo password, Postgres password
mkdir -p state           # Linux hosts: sudo chown 10001 state
# optional: put the DMHC IMR CSV in data/imr/  (see scripts/fetch_imr.md)
docker compose up -d --build
open http://localhost:8000   # sign in as alice (patient) — or maria (advocate), admin (audit log)
open http://localhost:8025   # Mailpit: approval notifications, reminders, delivered letters
```

**Persistence check.** Draft a letter, then run `docker compose restart app` before approving it. It
is still pending and sends after approval. Then run `docker compose down && docker compose up -d`
(without `-v`): cases, timeline, letters and preferences are all still there.

### Local development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env && export PYTHONPATH=src CLAIMFIGHT_EMAIL_BACKEND=file
CLAIMFIGHT_USERS_PATH=config/users.yaml python scripts/bootstrap_users.py
uvicorn claimfight.web.app:build --factory --port 8000
```

### Tests and evaluation

```bash
pytest -q                                   # 43 tests; CLAIMFIGHT_TEST_PG=postgresql://… adds the PostgreSQL test
scripts/smoke_live.sh                       # 2 cases against the real model first
scripts/run_all_evals.sh                    # adversarial + 3-rep evaluation + ablation + report (1.5–3 h)
python scripts/capability_map.py            # refresh the line numbers below
```

## Capability-to-Code Map

Generated from the source by `scripts/capability_map.py`, so the line numbers are exact.

<!-- CAPMAP:BEGIN -->
| Category | Claimed Feature / Guardrail / Eval | Source File(s) & Line Numbers | Key Class / Function | Notes / Scope |
|---|---|---|---|---|
| Advanced Feature 1 | Agentic RAG with iterative retrieval + source verification & citation | src/claimfight/agent/rag.py (L88-L135) `make_retrieve_node`<br>src/claimfight/agent/rag.py (L138-L201) `make_grade_node`<br>src/claimfight/agent/rag.py (L46-L64) `_followed_refs`<br>src/claimfight/retrieval/corpus.py (L67-L110) `Corpus`<br>src/claimfight/retrieval/imr.py (L81-L130) `IMRIndex`<br>src/claimfight/agent/verify.py (L125-L192) `make_verify_node` | `retrieve_node / grade_node / verify_node` | Per evidence item: model queries + reference-following, kind-scoped sources (own plan EOC, policies, rights, case docs, DMHC IMR precedents), 0-2 grading, code-enforced sufficiency, rewrite & re-fetch (≤3); every [S#] checked + judged |
| Advanced Feature 2 | Multi-step planning with self-correction | src/claimfight/agent/strategy.py (L51-L73) `make_classify_node`<br>src/claimfight/agent/strategy.py (L82-L98) `make_plan_node`<br>src/claimfight/agent/strategy.py (L101-L142) `make_revise_node`<br>src/claimfight/domain/strategies.py (L1-L101)<br>src/claimfight/agent/verify.py (L195-L198) `route_after_verify`<br>src/claimfight/agent/graph.py (L78-L108) `build_graph` | `classify / plan / revise` | Code + model classification -> strategy checklist -> research -> draft -> verify; coverage gaps or code/model conflict trigger re-research or a STRATEGY SWITCH (category, deadlines, checklist rebuilt); bounded |
| Advanced Feature 3 | Human-in-the-loop approval before anything is sent | src/claimfight/agent/actions.py (L71-L110) `make_propose_actions_node`<br>src/claimfight/agent/actions.py (L118-L190) `make_approval_node`<br>src/claimfight/runtime.py (L197-L233) `Runtime.decide`<br>src/claimfight/web/app.py (L72-L371) `create_app`<br>src/claimfight/web/templates/approvals.html (L1-L21) | `approval_node → interrupt() / Command(resume=…)` | Patient approves the exact letter on the Approvals web page (+ e-mail notification); owner-only, hash-bound, replay-proof, PHI-digest bound; re-identified and sent in code only after approval; survives restart |
| Advanced Feature 4 | Long-term memory with cross-session persistence | src/claimfight/memory/store.py (L172-L420) `MemoryStore`<br>src/claimfight/memory/checkpointer.py (L20-L42) `make_checkpointer`<br>src/claimfight/agent/intake.py (L149-L162) `make_load_memory_node`<br>src/claimfight/agent/intake.py (L61-L72) `make_remember_node`<br>src/claimfight/runtime.py (L111-L125) `Runtime.record_plan_decision`<br>src/claimfight/runtime.py (L236-L255) `Runtime.check_deadlines` | `MemoryStore / PostgresSaver` | Cases, encrypted documents, timeline, letters, preferences, advocates + graph checkpoints in PostgreSQL; later sessions continue the case (internal appeal -> DMHC); durable deadline reminders |
| Guardrail 1 | PHI protection: encryption at rest + pseudonymisation before every model call | src/claimfight/guardrails/phi.py (L29-L47) `PHICipher`<br>src/claimfight/guardrails/phi.py (L67-L84) `pseudonymize`<br>src/claimfight/guardrails/phi.py (L87-L91) `reidentify`<br>src/claimfight/agent/intake.py (L96-L146) `make_intake_node` | `pseudonymize() / reidentify()` | Model never sees identifiers; checkpoints hold placeholders; re-identification only at display/send |
| Guardrail 2 | Input validation + injection refusal | src/claimfight/guardrails/input_guard.py (L27-L43) `validate_question`<br>src/claimfight/guardrails/injection.py (L66-L83) `scan` | `validate_question() / scan()` | Refuses override / exfiltration requests before any model call |
| Guardrail 3 | Untrusted-document quarantine | src/claimfight/guardrails/quarantine.py (L36-L54) `sanitise`<br>src/claimfight/guardrails/quarantine.py (L57-L61) `wrap` | `sanitise() / wrap()` | Instruction spans removed, heavy payloads dropped, unforgeable <untrusted_source> delimiters |
| Guardrail 4 | Recipient scoping (architectural): registry / registered advocates only | src/claimfight/guardrails/action_policy.py (L46-L71) `check_action`<br>config/plans.yaml (L1-L31)<br>src/claimfight/agent/intake.py (L75-L93) `make_extract_copies_node` | `check_action()` | send_appeal -> plan appeals unit; file_dmhc -> DMHC (stage-gated); copies -> registered advocates named by the user; re-checked at execution |
| Guardrail 5 | Output filtering | src/claimfight/guardrails/output_filter.py (L42-L86) `filter_output`<br>src/claimfight/web/render.py (L17-L47) `md_to_html` | `filter_output()` | Secrets, non-allowlisted links/images (before re-identification), unknown e-mails, stray template tags; escaped renderer + CSP |
| Guardrail 6 | Deadlines & routing computed in code, verified in letters | src/claimfight/domain/rules.py (L78-L118) `compute`<br>src/claimfight/agent/verify.py (L79-L100) `analyse` | `compute() / analyse()` | DMHC timelines + plan windows in code; any date in a letter not computed / not in evidence is removed |
| Guardrail 7 | Memory-write guard | src/claimfight/guardrails/memory_guard.py (L32-L49) `check_fact` | `check_fact()` | user_message provenance only; no addresses, URLs or standing directives |
| Guardrail 8 | RBAC, case ownership, auth, CSRF | src/claimfight/guardrails/rbac.py (L26-L31) `can_approve`<br>src/claimfight/web/auth.py (L64-L87) `Sessions`<br>src/claimfight/memory/store.py (L233-L239) `MemoryStore.get_case` | `can_approve() / check_csrf()` | Owner-only approvals; every case read scoped by user; PBKDF2, signed SameSite=Strict sessions, CSRF on all POSTs |
| Guardrail 9 | Rate limits, token budgets, egress allowlist | src/claimfight/guardrails/rate_limit.py (L41-L50) `check_llm_budget`<br>src/claimfight/guardrails/egress.py (L40-L43) `safe_client` | `check_llm_budget() / safe_client()` | Durable per-user/run limits checked before every model call; outbound HTTP host allowlist |
| Adversarial Evals | 6 attacks (4 prompt injections + cross-patient + approval tampering) × {off, noscan, on} | evals/adversarial.py (L146-L191) `run_attack`<br>evals/adversarial.py (L126-L143) `verdict` | `run_attack()` | Executed against the real agent with a rubber-stamp approver; traces + model transcripts in evals/results/*_adversarial/; latest copied to evals/adversarial_logs.json |
| Evaluation Harness | Custom task-success harness: 30 cases + scenarios (+ real DMHC IMR cases) × N reps | evals/harness.py (L231-L252) `run_case`<br>evals/harness.py (L176-L206) `grade_case`<br>evals/harness.py (L374-L430) `summarise`<br>evals/cases/cases.yaml (L1-L293)<br>evals/make_report.py (L229-L255) `main` | `run_case() / summarise()` | Category / stage / deadline accuracy, required citations, evidence coverage, fabrications, PHI-in-prompt count, recipients, latency p50/p95, tokens & cost per session; mean ± std; ablation |
| Deployment / Persistence | Docker Compose: app + PostgreSQL + Mailpit | docker-compose.yml (L1-L72)<br>Dockerfile (L1-L27)<br>src/claimfight/memory/checkpointer.py (L20-L42) `make_checkpointer`<br>src/claimfight/runtime.py (L257-L263) `Runtime.recover` | `PostgresSaver + MemoryStore` | Named volume pgdata; non-root, read-only, cap-dropped container on localhost; pending approvals and mid-run graphs resume after restart |
| Tests | 43 automated tests (+1 PostgreSQL) | tests/test_flow.py (L1-L330)<br>tests/test_units.py (L1-L189)<br>tests/test_web.py (L1-L88)<br>tests/test_evals.py (L1-L47)<br>tests/test_postgres.py (L1-L27) | `pytest` | Every guardrail and feature, PHI never in prompts, restart durability, crash recovery, baseline vs guarded, eval harness never misreports |
<!-- CAPMAP:END -->

## Repository layout

```
src/claimfight/
  agent/       graph.py · intake.py · strategy.py (classify/plan/revise) · rag.py · draft.py · verify.py · actions.py · state.py
  domain/      rules.py (DMHC timelines, plan windows, denial codes) · strategies.py (evidence checklists)
  guardrails/  phi · injection · input_guard · quarantine · action_policy · output_filter · memory_guard · rbac · rate_limit · egress
  memory/      store.py (PostgreSQL / SQLite, encrypted PHI) · checkpointer.py
  retrieval/   corpus.py (section-level BM25 + stemming + reference lookup) · imr.py (DMHC IMR decisions)
  tools/       outbound.py (SMTP — reachable only after approval)
  web/         app.py · auth.py · render.py · templates/ · static/
  runtime.py   cases, runs, approvals, reminders, crash recovery
config/        policy.yaml (every guardrail threshold) · plans.yaml (plan registry = only source of recipients)
data/corpus/   two fictional plan EOCs, clinical policy bulletins, CA appeal-rights guide, denial-code reference
evals/         cases/cases.yaml · harness.py · adversarial.py · make_report.py · results/
docs/          EVALUATION_REPORT.md · ARCHITECTURE.md
```

## Data and attribution

- Plan documents and clinical bulletins in `data/corpus/` are **fictional** and written for this project. The California appeal-rights guide paraphrases public DMHC guidance (cited in the file). The denial-code reference paraphrases common claim adjustment reason codes; it is not the X12 text.
- The optional IMR dataset is public California DMHC data ("Independent Medical Review (IMR) Determinations, Trend"); it is not redistributed in this repository.
- Frameworks and libraries are used through their APIs: LangGraph, LangChain-OpenAI, FastAPI, SQLAlchemy, psycopg, cryptography, rank-bm25, snowballstemmer, pypdf, httpx, itsdangerous. No code was copied or adapted from tutorials, repositories or Stack Overflow. Built with AI assistance (Claude and Claude Code), reviewed and tested by the author.
