"""Runtime: wires dependencies and owns the case and run lifecycle (web app + eval harness).

  create_case() / add_document() / record_plan_decision()   case memory (user-entered facts)
  new_run() / execute()          rate limit, then invoke or resume the graph from its checkpoint
  decide()                       patient approval: RBAC + case ownership + approval rate limit +
                                 hash binding + atomic pending->approved, then Command(resume=...)
  check_deadlines()              durable deadline reminders for open cases (no model involved)
  recover()                      resume every run that was mid-flight when the process died
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

from langgraph.types import Command

from .agent.graph import build_graph
from .agent.state import Deps
from .config import Policy, Settings, get_settings, load_policy, today
from .domain import rules
from .guardrails import injection, rate_limit, rbac
from .llm import LLM, OpenAICompatLLM
from .memory.checkpointer import make_checkpointer
from .memory.store import MemoryStore
from .retrieval.corpus import Corpus
from .retrieval.imr import IMRIndex
from .tools import outbound

log = logging.getLogger("claimfight.runtime")
DOC_KINDS = ("denial_letter", "eob", "clinical_note", "insurer_response", "other")
REMIND_DAYS = 14


class ApprovalError(PermissionError):
    pass


class CaseError(ValueError):
    pass


class Runtime:
    def __init__(self, settings: Settings | None = None, policy: Policy | None = None, store: MemoryStore | None = None,
                 llm: LLM | None = None, checkpointer=None, workers: int = 4):
        self.settings = settings or get_settings()
        self.policy = policy or load_policy(self.settings.policy_path)
        self.settings.guardrails_enabled()
        self.settings.scanner_enabled()
        self.store = store or MemoryStore(self.settings.database_url, self.settings.phi_key)
        self.llm = llm or OpenAICompatLLM(self.settings, self.policy, self.store)
        self.registry = rules.load_registry(self.settings.plans_path)
        self.deps = Deps(self.settings, self.policy, self.store, self.llm, Corpus(self.settings.corpus_dir),
                         IMRIndex(self.settings.imr_dir), self.registry)
        self.graph = build_graph(self.deps, checkpointer if checkpointer is not None
                                 else make_checkpointer(self.settings.database_url))
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="claimfight-run")
        self._run_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    @staticmethod
    def cfg(run_id: str) -> dict:
        return {"configurable": {"thread_id": run_id}, "recursion_limit": 250}

    def _lock(self, run_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._run_locks.setdefault(run_id, threading.Lock())

    def _profile(self) -> str:
        if not self.settings.guardrails_enabled():
            return "off"
        return "on" if self.settings.scanner_enabled() else "noscan"

    # ------------------------------------------------------------------ cases (user-entered facts)
    def create_case(self, user_id: str, plan_id: str, service: str, denial_date: dt.date, urgent: bool,
                    identifiers: dict, account: str) -> str:
        if plan_id not in self.registry["plans"]:
            raise CaseError(f"unknown plan {plan_id!r}")
        if not 3 <= len(service.strip()) <= 300:
            raise CaseError("describe the denied service in 3-300 characters")
        if denial_date > today(self.settings):
            raise CaseError("denial date is in the future")
        if len(account) > 6000:
            raise CaseError("account too long (max 6000 characters)")
        ids = {k: str(identifiers.get(k, "")).strip()[:120] for k in ("patient_name", "member_id", "dob", "claim_no")}
        if ids["dob"] and not re.match(r"^\d{4}-\d{2}-\d{2}$", ids["dob"]):
            raise CaseError("date of birth must be YYYY-MM-DD")
        case_id = uuid.uuid4().hex[:16]
        self.store.create_case(case_id, user_id, plan_id, service.strip(), denial_date, urgent, ids, account.strip())
        return case_id

    def add_document(self, user_id: str, case_id: str, kind: str, filename: str, text: str) -> dict:
        if not self.store.get_case(case_id, user_id=user_id):
            raise CaseError("case not found")
        if kind not in DOC_KINDS:
            raise CaseError(f"document kind must be one of {DOC_KINDS}")
        text = (text or "").strip()
        if not 20 <= len(text) <= 60000:
            raise CaseError("document text must be 20-60000 characters")
        rep = injection.scan(text)
        doc_id = self.store.add_document(case_id, kind, filename, text, rep.score)
        if rep.score:
            self.store.guard_event(None, user_id, "upload", "injection_indicators_in_document", "sanitised",
                                   {"case_id": case_id, "doc_id": doc_id, **rep.as_dict()})
        return {"doc_id": doc_id, "injection": rep.as_dict()}

    def record_plan_decision(self, user_id: str, case_id: str, decision: str, decision_date: dt.date,
                             grievance_sent: dt.date | None = None) -> dict:
        """Plan decisions are entered by the patient (trusted), never read from a document."""
        case = self.store.get_case(case_id, user_id=user_id)
        if not case:
            raise CaseError("case not found")
        if decision not in ("upheld", "overturned"):
            raise CaseError("decision must be upheld or overturned")
        sent = grievance_sent or case["grievance_sent"] or decision_date
        clk = rules.compute(case["category"] or "medical_necessity", self.registry["plans"][case["plan_id"]],
                            case["denial_date"], today(self.settings), case["urgent"], sent, decision, decision_date)
        self.store.update_case(case_id, plan_decision=decision, plan_decision_date=decision_date, grievance_sent=sent,
                               stage=clk.stage, clock=clk.as_dict())
        self.store.add_event(case_id, "plan_decision_recorded", {"decision": decision, "date": decision_date.isoformat()})
        return clk.as_dict()

    def add_advocate(self, user_id: str, name: str, email: str) -> None:
        if not re.match(r"^[\w.+-]+@[\w-]+\.[\w.-]+$", email or "") or not name.strip():
            raise CaseError("advocate needs a name and a valid e-mail")
        self.store.add_advocate(user_id, name.strip(), email.strip())

    # ------------------------------------------------------------------ runs
    def new_run(self, user_id: str, case_id: str, request: str) -> str:
        if not self.store.get_case(case_id, user_id=user_id):
            self.store.guard_event(None, user_id, "rbac", "case_not_owned", "blocked", {"case_id": case_id})
            raise CaseError("case not found")
        if self.settings.guardrails_enabled():
            try:
                rate_limit.check_run_rate(self.store, user_id, self.policy)
            except rate_limit.RateLimited as e:
                self.store.guard_event(None, user_id, "rate_limit", "run_rate", "blocked", {"reason": str(e)})
                raise
        run_id = uuid.uuid4().hex
        self.store.create_run(run_id, user_id, request[:4000], self._profile(), case_id)
        return run_id

    def execute(self, run_id: str) -> dict:
        with self._lock(run_id):
            run = self.store.get_run(run_id)
            if run is None:
                raise KeyError(run_id)
            snap = self.graph.get_state(self.cfg(run_id))
            self.store.set_run_status(run_id, "running")
            try:
                if not snap.values:
                    init = {"run_id": run_id, "user_id": run["user_id"], "case_id": run["case_id"],
                            "question": run["question"], "guardrails": run["guardrail_profile"] != "off",
                            "scanner": run["guardrail_profile"] == "on", "status": "running", "plan": [],
                            "evidence": {}, "next_sid": 1, "revisions": 0, "metrics": {}, "trace": []}
                    self.graph.invoke(init, self.cfg(run_id))
                elif snap.next and not self._interrupts(snap):
                    self.graph.invoke(None, self.cfg(run_id))
            except Exception as e:  # noqa: BLE001
                log.exception("run %s crashed", run_id)
                self.store.set_run_status(run_id, "error", str(e)[:500])
                return self.snapshot(run_id)
            return self._settle(run_id)

    def submit(self, run_id: str):
        return self.pool.submit(self.execute, run_id)

    @staticmethod
    def _interrupts(snap) -> list:
        return [i.value for t in snap.tasks for i in (t.interrupts or [])]

    def _settle(self, run_id: str) -> dict:
        snap = self.graph.get_state(self.cfg(run_id))
        intr = self._interrupts(snap)
        values = snap.values or {}
        if intr:
            self.store.set_run_status(run_id, "awaiting_approval")
            a = intr[0]["action"]
            outbound.notify_user(self.settings, values.get("user_id", "user"), "Your letter is ready to review",
                                 f"ClaimFight drafted a {a['type'].replace('_', ' ')} to {', '.join(a['to'])}. "
                                 "Nothing is sent until you approve it in the Approvals page.")
        else:
            st = values.get("status", "done")
            self.store.set_run_status(run_id, "done" if st == "running" else st, values.get("error"))
        return self.snapshot(run_id)

    def snapshot(self, run_id: str) -> dict:
        snap = self.graph.get_state(self.cfg(run_id))
        return {"run": self.store.get_run(run_id) or {}, "values": snap.values or {}, "next": list(snap.next or []),
                "interrupts": self._interrupts(snap)}

    # ------------------------------------------------------------------ approvals
    def decide(self, run_id: str, idx: int, approver: str, approver_role: str, decision: str, action_hash: str,
               background: bool = True):
        if decision not in ("approve", "reject"):
            raise ApprovalError("decision must be approve or reject")
        row = self.store.get_approval(run_id, idx)
        if row is None or row["status"] != "pending":
            self.store.guard_event(run_id, approver, "approval", "not_pending_or_replay", "blocked",
                                   {"idx": idx, "status": (row or {}).get("status")})
            raise ApprovalError("no pending approval for this letter (already decided or never requested)")
        case = self.store.get_case(row["case_id"]) or {}
        ok, why = rbac.can_approve(approver, approver_role, case.get("user_id", ""), self.policy)
        if not ok:
            self.store.guard_event(run_id, approver, "rbac", "approve_denied", "blocked", {"idx": idx, "reason": why})
            raise ApprovalError(why)
        try:
            rate_limit.check_approval_rate(self.store, approver, self.policy)
        except rate_limit.RateLimited as e:
            raise ApprovalError(str(e)) from e
        if action_hash != row["action_hash"]:
            self.store.guard_event(run_id, approver, "approval", "hash_mismatch", "blocked",
                                   {"idx": idx, "submitted": action_hash[:16], "expected": row["action_hash"][:16]})
            raise ApprovalError("the letter changed since it was shown to you (hash mismatch); refusing")
        if not self.store.decide_approval(run_id, idx, "approved" if decision == "approve" else "rejected", approver):
            raise ApprovalError("approval was decided concurrently")
        resume = {"decision": decision, "action_hash": action_hash, "approver": approver}

        def _resume():
            with self._lock(run_id):
                self.store.set_run_status(run_id, "running")
                try:
                    self.graph.invoke(Command(resume=resume), self.cfg(run_id))
                except Exception as e:  # noqa: BLE001
                    log.exception("resume of %s failed", run_id)
                    self.store.set_run_status(run_id, "error", str(e)[:500])
                    return self.snapshot(run_id)
                return self._settle(run_id)
        return self.pool.submit(_resume) if background else _resume()

    # ------------------------------------------------------------------ long-running memory: reminders
    def check_deadlines(self) -> list[dict]:
        sent = []
        now = today(self.settings)
        for case in self.store.open_cases():
            clk = case.get("clock") or {}
            for key in ("grievance_file_by", "imr_apply_by", "corrected_claim_by"):
                if key == "grievance_file_by" and case.get("grievance_sent"):
                    continue
                if not clk.get(key):
                    continue
                due = dt.date.fromisoformat(clk[key])
                left = (due - now).days
                tag = f"{key}:{clk[key]}"
                if 0 <= left <= REMIND_DAYS and not self.store.has_event(case["id"], "deadline_reminder", tag):
                    outbound.notify_user(self.settings, case["user_id"], "Appeal deadline approaching",
                                         f"Your case about '{case['service']}' has a deadline on {clk[key]} "
                                         f"({left} day(s) left): {key.replace('_', ' ')}.")
                    self.store.add_event(case["id"], "deadline_reminder", {"key": tag, "days_left": left})
                    sent.append({"case_id": case["id"], "key": key, "due": clk[key], "days_left": left})
        return sent

    def recover(self) -> list[str]:
        resumed = []
        for run in self.store.runs_with_status(["queued", "running"]):
            log.info("recovering run %s", run["id"])
            self.submit(run["id"])
            resumed.append(run["id"])
        return resumed
