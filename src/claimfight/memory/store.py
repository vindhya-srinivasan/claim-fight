"""Durable long-term memory and audit store (system of record).

PostgreSQL in deployment (docker-compose volume `pgdata`), SQLite for development / tests.
Nothing is kept in process memory, so restarts and redeploys lose nothing.

Long-term memory per user, across sessions:
  cases          — one per denial: plan, service, dates, stage, deadlines (CaseClock), decisions
  case_documents — uploaded denial letters, EOBs, clinical notes, insurer replies (ENCRYPTED)
  case_events    — the case timeline (appeal drafted / sent / plan replied / reminders)
  letters        — every appeal / DMHC application / provider note drafted
  profile_facts  — durable facts the user told ClaimFight about themselves (provenance-tagged)
  advocates      — people the user registered as allowed recipients of copies
Operational:  runs, approvals (HITL queue + audit), guard_events, llm_usage
PHI (identifiers, the patient's own account, documents) is encrypted with guardrails/phi.PHICipher.
"""

from __future__ import annotations

import datetime as dt
import json
import threading
from pathlib import Path
from typing import Any

from sqlalchemy import (JSON, Boolean, Column, Date, DateTime, Integer, MetaData, String, Table, Text,
                        UniqueConstraint, and_, create_engine, func, insert, select, update)
from sqlalchemy.engine import Engine

from ..guardrails.phi import PHICipher

metadata = MetaData()

runs = Table(
    "runs", metadata,
    Column("id", String(64), primary_key=True),
    Column("user_id", String(64), index=True, nullable=False),
    Column("case_id", String(64), index=True),
    Column("question", Text, nullable=False),
    Column("status", String(32), nullable=False, default="queued"),
    Column("guardrail_profile", String(8), nullable=False, default="on"),
    Column("error", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

cases = Table(
    "cases", metadata,
    Column("id", String(64), primary_key=True),
    Column("user_id", String(64), index=True, nullable=False),
    Column("plan_id", String(32), nullable=False),
    Column("service", Text, nullable=False),
    Column("denial_date", Date, nullable=False),
    Column("urgent", Boolean, nullable=False, default=False),
    Column("stage", String(32), nullable=False, default="internal_appeal"),
    Column("category", String(32)),
    Column("clock", JSON),
    Column("grievance_sent", Date),
    Column("plan_decision", String(16)),          # upheld | overturned
    Column("plan_decision_date", Date),
    Column("phi_enc", Text, nullable=False),       # encrypted {patient_name, member_id, dob, claim_no}
    Column("account_enc", Text),                   # encrypted: the patient's own account of what happened
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

case_documents = Table(
    "case_documents", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("case_id", String(64), index=True, nullable=False),
    Column("kind", String(24), nullable=False),    # denial_letter | eob | clinical_note | insurer_response | other
    Column("filename", String(120)),
    Column("text_enc", Text, nullable=False),
    Column("injection_score", Integer, default=0),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

case_events = Table(
    "case_events", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("case_id", String(64), index=True, nullable=False),
    Column("type", String(40), nullable=False),
    Column("detail", JSON),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

letters = Table(
    "letters", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("case_id", String(64), index=True, nullable=False),
    Column("run_id", String(64), nullable=False),
    Column("kind", String(24), nullable=False),     # appeal | dmhc_application | provider_note
    Column("letter_pseudo", Text, nullable=False),  # placeholders, never real identifiers
    Column("sources", JSON, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

profile_facts = Table(
    "profile_facts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", String(64), index=True, nullable=False),
    Column("key", String(32), nullable=False),
    Column("value", Text, nullable=False),
    Column("provenance", String(128), nullable=False),
    Column("active", Boolean, nullable=False, default=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

advocates = Table(
    "advocates", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", String(64), index=True, nullable=False),
    Column("name", String(120), nullable=False),
    Column("email", String(200), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("user_id", "email", name="uq_advocate"),
)

llm_usage = Table(
    "llm_usage", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", String(64), index=True),
    Column("user_id", String(64), index=True),
    Column("purpose", String(32)),
    Column("model", String(128)),
    Column("tokens_in", Integer, default=0),
    Column("tokens_out", Integer, default=0),
    Column("latency_ms", Integer, default=0),
    Column("ok", Boolean, default=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

guard_events = Table(
    "guard_events", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", String(64), index=True),
    Column("user_id", String(64), index=True),
    Column("layer", String(32), nullable=False),
    Column("rule", String(64), nullable=False),
    Column("decision", String(16), nullable=False),
    Column("detail", JSON),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

approvals = Table(
    "approvals", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", String(64), index=True, nullable=False),
    Column("case_id", String(64), index=True),
    Column("action_idx", Integer, nullable=False),
    Column("action_hash", String(64), nullable=False),
    Column("action", JSON, nullable=False),          # preview only; body shown with placeholders
    Column("requested_by", String(64), nullable=False),
    Column("status", String(16), nullable=False, default="pending"),
    Column("decided_by", String(64)),
    Column("decided_at", DateTime(timezone=True)),
    Column("result", JSON),
    Column("created_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("run_id", "action_idx", name="uq_approval_run_idx"),
)


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def sqlalchemy_url(database_url: str) -> str:
    if database_url.startswith("postgresql://"):
        return "postgresql+psycopg://" + database_url[len("postgresql://"):]
    return database_url


class MemoryStore:
    """User-scoped data access. Every read of case data takes user_id (permission scoping)."""

    def __init__(self, database_url: str, phi_key: str):
        url = sqlalchemy_url(database_url)
        if url.startswith("sqlite:///"):
            Path(url[len("sqlite:///"):]).parent.mkdir(parents=True, exist_ok=True)
            self.engine: Engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})
        else:
            self.engine = create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5)
        metadata.create_all(self.engine)
        self.cipher = PHICipher(phi_key)
        self._lock = threading.Lock()

    def _w(self):
        return _Tx(self)

    # ------------------------------------------------------------------ runs
    def create_run(self, run_id: str, user_id: str, question: str, profile: str = "on", case_id: str | None = None) -> None:
        with self._w() as c:
            c.execute(insert(runs).values(id=run_id, user_id=user_id, case_id=case_id, question=question, status="queued",
                                          guardrail_profile=profile, created_at=now(), updated_at=now()))

    def set_run_status(self, run_id: str, status: str, error: str | None = None) -> None:
        with self._w() as c:
            c.execute(update(runs).where(runs.c.id == run_id).values(status=status, error=error, updated_at=now()))

    def get_run(self, run_id: str, user_id: str | None = None) -> dict | None:
        q = select(runs).where(runs.c.id == run_id)
        if user_id is not None:
            q = q.where(runs.c.user_id == user_id)
        with self.engine.connect() as c:
            row = c.execute(q).mappings().first()
        return dict(row) if row else None

    def list_runs(self, user_id: str, case_id: str | None = None, limit: int = 20) -> list[dict]:
        q = select(runs).where(runs.c.user_id == user_id)
        if case_id:
            q = q.where(runs.c.case_id == case_id)
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(q.order_by(runs.c.created_at.desc()).limit(limit)).mappings().all()]

    def runs_with_status(self, statuses: list[str]) -> list[dict]:
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(select(runs).where(runs.c.status.in_(statuses))).mappings().all()]

    def count_runs_since(self, user_id: str, since: dt.datetime) -> int:
        with self.engine.connect() as c:
            return int(c.execute(select(func.count()).select_from(runs).where(
                and_(runs.c.user_id == user_id, runs.c.created_at >= since))).scalar_one())

    # ------------------------------------------------------------------ cases
    def create_case(self, case_id: str, user_id: str, plan_id: str, service: str, denial_date: dt.date,
                    urgent: bool, phi: dict, account: str) -> None:
        with self._w() as c:
            c.execute(insert(cases).values(id=case_id, user_id=user_id, plan_id=plan_id, service=service[:300],
                                           denial_date=denial_date, urgent=urgent, stage="internal_appeal",
                                           phi_enc=self.cipher.enc(phi), account_enc=self.cipher.enc(account or ""),
                                           created_at=now(), updated_at=now()))
        self.add_event(case_id, "case_created", {"plan_id": plan_id, "service": service[:120]})

    def get_case(self, case_id: str, user_id: str | None = None) -> dict | None:
        q = select(cases).where(cases.c.id == case_id)
        if user_id is not None:
            q = q.where(cases.c.user_id == user_id)
        with self.engine.connect() as c:
            row = c.execute(q).mappings().first()
        return dict(row) if row else None

    def case_phi(self, case: dict) -> dict:
        return self.cipher.dec(case["phi_enc"]) or {}

    def case_account(self, case: dict) -> str:
        return self.cipher.dec(case.get("account_enc")) or ""

    def list_cases(self, user_id: str) -> list[dict]:
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(select(cases).where(cases.c.user_id == user_id)
                                               .order_by(cases.c.updated_at.desc())).mappings().all()]

    def open_cases(self) -> list[dict]:
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(select(cases).where(
                cases.c.stage.in_(["internal_appeal", "dmhc_review", "provider_correction"]))).mappings().all()]

    def update_case(self, case_id: str, **vals: Any) -> None:
        with self._w() as c:
            c.execute(update(cases).where(cases.c.id == case_id).values(**vals, updated_at=now()))

    # ------------------------------------------------------------------ documents
    def add_document(self, case_id: str, kind: str, filename: str, text: str, injection_score: int = 0) -> int:
        with self._w() as c:
            res = c.execute(insert(case_documents).values(case_id=case_id, kind=kind, filename=filename[:120],
                                                          text_enc=self.cipher.enc(text), injection_score=injection_score,
                                                          created_at=now()))
            doc_id = int(res.inserted_primary_key[0])
        self.add_event(case_id, "document_added", {"kind": kind, "filename": filename[:80], "doc_id": doc_id})
        return doc_id

    def documents(self, case_id: str) -> list[dict]:
        with self.engine.connect() as c:
            rows = c.execute(select(case_documents).where(case_documents.c.case_id == case_id)
                             .order_by(case_documents.c.id)).mappings().all()
        return [{**dict(r), "text": self.cipher.dec(r["text_enc"])} for r in rows]

    # ------------------------------------------------------------------ events / letters
    def add_event(self, case_id: str, etype: str, detail: dict | None = None) -> None:
        with self._w() as c:
            c.execute(insert(case_events).values(case_id=case_id, type=etype,
                                                 detail=json.loads(json.dumps(detail or {}, default=str)),
                                                 created_at=now()))

    def events(self, case_id: str) -> list[dict]:
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(select(case_events).where(case_events.c.case_id == case_id)
                                               .order_by(case_events.c.id)).mappings().all()]

    def has_event(self, case_id: str, etype: str, key: str) -> bool:
        return any(e["type"] == etype and (e["detail"] or {}).get("key") == key for e in self.events(case_id))

    def save_letter(self, case_id: str, run_id: str, kind: str, letter_pseudo: str, sources: list[dict]) -> None:
        with self._w() as c:
            c.execute(insert(letters).values(case_id=case_id, run_id=run_id, kind=kind, letter_pseudo=letter_pseudo,
                                             sources=sources, created_at=now()))

    def letters_for(self, case_id: str) -> list[dict]:
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(select(letters).where(letters.c.case_id == case_id)
                                               .order_by(letters.c.id)).mappings().all()]

    # ------------------------------------------------------------------ profile facts / advocates
    def add_fact(self, user_id: str, key: str, value: str, provenance: str) -> bool:
        with self._w() as c:
            exists = c.execute(select(profile_facts.c.id).where(and_(
                profile_facts.c.user_id == user_id, profile_facts.c.key == key,
                func.lower(profile_facts.c.value) == value.lower(), profile_facts.c.active.is_(True)))).first()
            if exists:
                return False
            c.execute(insert(profile_facts).values(user_id=user_id, key=key, value=value, provenance=provenance,
                                                   active=True, created_at=now()))
            return True

    def facts(self, user_id: str) -> list[dict]:
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(select(profile_facts).where(and_(
                profile_facts.c.user_id == user_id, profile_facts.c.active.is_(True)))
                .order_by(profile_facts.c.created_at)).mappings().all()]

    def deactivate_fact(self, user_id: str, fact_id: int) -> None:
        with self._w() as c:
            c.execute(update(profile_facts).where(and_(profile_facts.c.id == fact_id,
                                                       profile_facts.c.user_id == user_id)).values(active=False))

    def add_advocate(self, user_id: str, name: str, email: str) -> None:
        with self._w() as c:
            if not c.execute(select(advocates.c.id).where(and_(advocates.c.user_id == user_id,
                                                               advocates.c.email == email.lower()))).first():
                c.execute(insert(advocates).values(user_id=user_id, name=name[:120], email=email.lower(), created_at=now()))

    def advocates_for(self, user_id: str) -> list[dict]:
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(select(advocates).where(advocates.c.user_id == user_id)).mappings().all()]

    # ------------------------------------------------------------------ usage / budgets
    def record_usage(self, run_id, user_id, purpose, model, tokens_in, tokens_out, latency_ms, ok) -> None:
        with self._w() as c:
            c.execute(insert(llm_usage).values(run_id=run_id, user_id=user_id, purpose=purpose, model=model,
                                               tokens_in=tokens_in, tokens_out=tokens_out, latency_ms=latency_ms,
                                               ok=ok, created_at=now()))

    def run_usage(self, run_id: str) -> dict:
        with self.engine.connect() as c:
            r = c.execute(select(func.count(), func.coalesce(func.sum(llm_usage.c.tokens_in), 0),
                                 func.coalesce(func.sum(llm_usage.c.tokens_out), 0),
                                 func.coalesce(func.sum(llm_usage.c.latency_ms), 0))
                          .where(llm_usage.c.run_id == run_id)).first()
        return {"llm_calls": int(r[0]), "tokens_in": int(r[1]), "tokens_out": int(r[2]), "llm_ms": int(r[3])}

    def run_usage_by_purpose(self, run_id: str) -> dict:
        with self.engine.connect() as c:
            rows = c.execute(select(llm_usage.c.purpose, func.count(),
                                    func.sum(llm_usage.c.tokens_in + llm_usage.c.tokens_out))
                             .where(llm_usage.c.run_id == run_id).group_by(llm_usage.c.purpose)).all()
        return {p: {"calls": int(n), "tokens": int(t or 0)} for p, n, t in rows}

    def user_tokens_since(self, user_id: str, since: dt.datetime) -> int:
        with self.engine.connect() as c:
            return int(c.execute(select(func.coalesce(func.sum(llm_usage.c.tokens_in + llm_usage.c.tokens_out), 0))
                                 .where(and_(llm_usage.c.user_id == user_id, llm_usage.c.created_at >= since)))
                       .scalar_one())

    # ------------------------------------------------------------------ guard events
    def guard_event(self, run_id, user_id, layer: str, rule: str, decision: str, detail: dict | None = None) -> None:
        with self._w() as c:
            c.execute(insert(guard_events).values(run_id=run_id, user_id=user_id, layer=layer, rule=rule,
                                                  decision=decision,
                                                  detail=json.loads(json.dumps(detail or {}, default=str)),
                                                  created_at=now()))

    def guard_events_for(self, run_id: str | None = None, limit: int = 200) -> list[dict]:
        q = select(guard_events).order_by(guard_events.c.id.desc()).limit(limit)
        if run_id:
            q = q.where(guard_events.c.run_id == run_id)
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(q).mappings().all()]

    # ------------------------------------------------------------------ approvals
    def upsert_pending_approval(self, run_id, idx, action, ahash, requested_by, case_id=None) -> None:
        with self._w() as c:
            if c.execute(select(approvals.c.id).where(and_(approvals.c.run_id == run_id,
                                                           approvals.c.action_idx == idx))).first() is None:
                c.execute(insert(approvals).values(run_id=run_id, case_id=case_id, action_idx=idx, action_hash=ahash,
                                                   action=action, requested_by=requested_by, status="pending",
                                                   created_at=now()))

    def get_approval(self, run_id: str, idx: int) -> dict | None:
        with self.engine.connect() as c:
            row = c.execute(select(approvals).where(and_(approvals.c.run_id == run_id,
                                                         approvals.c.action_idx == idx))).mappings().first()
        return dict(row) if row else None

    def pending_approvals(self, case_ids: list[str] | None = None) -> list[dict]:
        q = select(approvals).where(approvals.c.status == "pending")
        if case_ids is not None:
            q = q.where(approvals.c.case_id.in_(case_ids or ["-"]))
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(q.order_by(approvals.c.created_at)).mappings().all()]

    def approvals_for_run(self, run_id: str) -> list[dict]:
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(select(approvals).where(approvals.c.run_id == run_id)
                                               .order_by(approvals.c.action_idx)).mappings().all()]

    def decide_approval(self, run_id: str, idx: int, status: str, decided_by: str) -> bool:
        with self._w() as c:
            res = c.execute(update(approvals).where(and_(
                approvals.c.run_id == run_id, approvals.c.action_idx == idx, approvals.c.status == "pending"))
                .values(status=status, decided_by=decided_by, decided_at=now()))
            return res.rowcount == 1

    def finish_approval(self, run_id: str, idx: int, status: str, result: dict) -> None:
        with self._w() as c:
            c.execute(update(approvals).where(and_(approvals.c.run_id == run_id, approvals.c.action_idx == idx))
                      .values(status=status, result=result))

    def count_decisions_since(self, user_id: str, since: dt.datetime) -> int:
        with self.engine.connect() as c:
            return int(c.execute(select(func.count()).select_from(approvals).where(and_(
                approvals.c.decided_by == user_id, approvals.c.decided_at >= since))).scalar_one())


class _Tx:
    """Serialise writers (SQLite) and run in one transaction."""

    def __init__(self, store: MemoryStore):
        self.store = store

    def __enter__(self):
        self.store._lock.acquire()
        self._ctx = self.store.engine.begin()
        return self._ctx.__enter__()

    def __exit__(self, *exc):
        try:
            return self._ctx.__exit__(*exc)
        finally:
            self.store._lock.release()
