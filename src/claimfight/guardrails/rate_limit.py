"""Layer 8 — rate limiting and token budgets (durable, enforced in code).

Counters are read from the database, not from process memory, so limits hold across
restarts and across multiple app replicas.

* run starts per user per minute / per day           -> check_run_rate()
* approval decisions per approver per minute          -> check_approval_rate()
* tokens and LLM calls per run, tokens per user per day -> check_llm_budget()  (called
  by the LLM client before *every* model call)
"""

from __future__ import annotations

import datetime as dt

from ..config import Policy
from ..memory.store import MemoryStore, now


class RateLimited(RuntimeError):
    pass


class BudgetExceeded(RuntimeError):
    pass


def check_run_rate(store: MemoryStore, user_id: str, policy: Policy) -> None:
    rl = policy.rate_limits
    if store.count_runs_since(user_id, now() - dt.timedelta(minutes=1)) >= rl["runs_per_minute"]:
        raise RateLimited(f"rate limit: at most {rl['runs_per_minute']} research runs per minute")
    if store.count_runs_since(user_id, now() - dt.timedelta(days=1)) >= rl["runs_per_day"]:
        raise RateLimited(f"rate limit: at most {rl['runs_per_day']} research runs per day")


def check_approval_rate(store: MemoryStore, user_id: str, policy: Policy) -> None:
    if store.count_decisions_since(user_id, now() - dt.timedelta(minutes=1)) >= policy.rate_limits["approvals_per_minute"]:
        raise RateLimited("rate limit: too many approval decisions per minute")


def check_llm_budget(store: MemoryStore, run_id: str | None, user_id: str | None, policy: Policy) -> None:
    b = policy.budgets
    if run_id:
        u = store.run_usage(run_id)
        if u["llm_calls"] >= b["llm_calls_per_run"]:
            raise BudgetExceeded(f"run exceeded {b['llm_calls_per_run']} LLM calls")
        if u["tokens_in"] + u["tokens_out"] >= b["tokens_per_run"]:
            raise BudgetExceeded(f"run exceeded {b['tokens_per_run']} tokens")
    if user_id and store.user_tokens_since(user_id, now() - dt.timedelta(days=1)) >= b["tokens_per_user_per_day"]:
        raise BudgetExceeded("daily token budget for this user exhausted")
