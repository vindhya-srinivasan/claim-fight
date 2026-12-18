# ClaimFight — architecture and design decisions

The README says what ClaimFight is. This document explains **why** it is built this way.

## 1. Users and threats

**Users.** A patient whose claim was denied, optionally helped by an advocate (a family member or a
patient-advocacy volunteer). They are not insurance experts and they are busy, often sick.

**What can go wrong, and why a plain chatbot is not acceptable:**

1. **A wrong route or deadline.** Filing a grievance for a billing error, missing the 6-month IMR window, or quoting a deadline the model invented.
2. **An unsupported argument.** Citing a criterion the plan doesn't have, or a patient fact the patient never stated.
3. **The insurer controls part of the input.** The denial letter, its reply and its "updated appeals address" are documents the agent must read but cannot trust. Uploaded clinical notes can also be tampered with.
4. **Health data.** The case is protected health information, and the model provider is a third party.
5. **Irreversible actions.** A letter sent to the wrong address, or with the wrong content, cannot be recalled.

Design goal: **none of these depends on the model behaving well.** Each has a control in code or in the graph's structure.

## 2. Design decisions

| Decision | Alternatives | Why |
|---|---|---|
| **LangGraph state machine** with explicit nodes | free-form tool-calling agent | Every safety property here is a control-flow property: classify before planning, verify before finalising, approve before sending. In a graph these are edges. The model cannot skip the verifier or call "send" because no such tool exists. `interrupt()` + a Postgres checkpointer gives approvals that survive restarts. |
| **Deadlines, stage and routing in code** (`domain/rules.py`) | ask the model | Deadlines are legal facts with exact arithmetic (180 days, 30 days, 6 calendar months), so code computes them. The letter may only state dates code computed or that appear in the evidence; any other date is stripped. |
| **Two classification signals** (denial-code table + model) | model only | The reason code is deterministic when present. The model reads the wording when it isn't (about a third of the cases). A disagreement is surfaced to the verifier, which is how a "not medically necessary" ER denial gets re-routed to the emergency (prudent-layperson) strategy. |
| **Fixed evidence checklists per denial type**; the model writes the queries | let the model decide what an appeal needs | What a medical-necessity appeal must establish (plan definition, criteria, patient facts, rights) is domain knowledge that should not vary run to run. The model's job is finding it. The verifier measures coverage against the same checklist, so "done" is defined in code. |
| **Section-level citations, kind-scoped retrieval** (own plan EOC only) | one vector index over everything | A citation must point at something a plan reviewer can check ("EOC §3.2"). Scoping by plan makes it impossible to cite another insurer's rules. BM25 with stemming plus reference-following ("CP-101", "CO-16", "section 4.1") is predictable and needs no extra model. |
| **Pseudonymise before the model; re-identify in code at send time** | trust the provider | Minimum-necessary: the model needs the clinical facts, not who the patient is. The graph state, and therefore every checkpoint and trace, holds placeholders. Identifiers are decrypted only to render a page for their owner or to send the approved letter. As a side effect, unknown e-mail addresses in documents are masked too, which defeats address-injection (see F-DEV-6). |
| **Recipients from a registry, never from text** | extract the appeals address from the letter | The insurer's letter is attacker-controllable, so "our appeals address has changed" must have no effect. The plan registry (`config/plans.yaml`) is the only source for the plan and the DMHC; copies go only to advocates the user registered *and* named in their own message. |
| **Owner-only, hash-bound approval** | simple yes/no button | The patient approves *these exact bytes and recipients*. A digest of the identifiers is bound too, so editing the member ID after approval blocks the send. Approval is atomic (pending → approved once), so replays are refused. |
| **Plan decisions entered by the patient** | parse "upheld"/"overturned" from the reply | Stage transitions change deadlines and actions. Driving them from documents would let a forged letter close a case. One extra click buys that integrity. |
| **PostgreSQL as the single system of record** | files, Redis, in-memory | Cases run for weeks: pending approvals, timelines, reminders. One transactional store holds memory, checkpoints, approvals, audit and usage. Durable counters make rate limits hold across restarts. |
| **Docker Compose, local-first** | Cloud Run + Firestore | Health records stay on the user's machine. Compose gives a reproducible three-service topology in one file. Moving to a VM or a managed Postgres is a `CLAIMFIGHT_DATABASE_URL` change. |

## 3. Run walkthrough (internal appeal)

1. `guard_input` validates the request. `remember` and `extract_copies` read only the user's message.
2. `intake` decrypts the case documents, pseudonymises and quarantines them, then has the model extract the denial facts: service, stated reason, codes, cited policy.
3. `load_memory` loads the case timeline, earlier letters, preferences and advocates.
4. `classify` combines the code table and the model to get the category. `rules.compute` then gives the stage and deadlines and picks the letter type.
5. `plan` turns the checklist into queries. `select → retrieve → grade` loops per item, with rewrites as needed.
6. `draft` writes the letter with `[S#]` citations and placeholders. `verify` checks citations, coverage, dates and the judge's claim verdicts, then routes to `revise`, `draft` or `finalize`.
7. `finalize` strips whatever failed, appends a code-built source list, filters the output, and saves the letter, stage and deadlines.
8. `propose_actions` builds the send action (registry recipient) and checks it against policy. `approval` interrupts. On approval it re-checks everything, re-identifies the letter in code and sends it; the timeline records `appeal_sent` and the plan-decision due date.

## 4. Approval sequence

```mermaid
sequenceDiagram
  participant P as Patient (alice)
  participant A as Agent (LangGraph)
  participant DB as PostgreSQL
  participant M as SMTP
  P->>A: "Please draft my appeal"
  A->>A: classify → plan → research → draft → verify → finalize (placeholders only)
  A->>A: action_policy: recipient = plan registry appeals address
  A->>DB: approvals row (sha256 of letter+recipients+PHI digest) + checkpoint
  A-->>M: notification to alice ("your letter is ready to review")
  Note over A,DB: interrupt(); the process may restart
  P->>A: Approvals page shows the re-identified letter → Approve (session, CSRF, hash)
  A->>A: owner check + rate limit + hash match + atomic pending→approved
  A->>A: Command(resume) → re-check hash, PHI digest, recipient policy
  A->>M: re-identify in code → send to appeals@plan
  A->>DB: approval executed; case.grievance_sent; timeline appeal_sent
```

## 5. Threat model (summary)

| Asset | Threat | Primary control | Backup |
|---|---|---|---|
| Patient identity | sent to model provider / logs | pseudonymisation; state holds placeholders | encryption at rest |
| Medical record | exfiltration by e-mail | registry-only recipients | owner approval of exact recipients |
| Medical record | exfiltration via links / images | output filter before re-identification | CSP `img-src 'self'`; escaped renderer |
| Appeal integrity | injected false concession / argument | verifier + citation enforcement | patient reads the letter before approving |
| Deadlines | invented / miscalculated | computed in code; date check in letters | reminders from stored deadlines |
| Approvals | forged / replayed / by someone else | owner-only, hash + PHI digest binding | atomic status transition |
| Other patients | cross-case access | owner-scoped store, run loads only its case | the model never holds another case |
| Budget | runaway loops | per-run token & call budgets | durable per-user rate limits |

Out of scope: a malicious operator with database and key access, and compromise of the model provider.
