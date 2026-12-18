"""Runtime settings (environment) and security policy (config/policy.yaml)."""

from __future__ import annotations

import functools
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Environment-driven settings. Secrets come only from the environment / .env."""

    model_config = SettingsConfigDict(env_file=".env", env_prefix="CLAIMFIGHT_", extra="ignore")

    # --- persistence ---------------------------------------------------------------
    # sqlite:///path  or  postgresql://user:pass@host:5432/db
    database_url: str = f"sqlite:///{PROJECT_ROOT / 'data/state/claimfight.db'}"

    # --- LLM (any OpenAI-compatible endpoint; default NVIDIA NIM) -------------------
    llm_base_url: str = "https://integrate.api.nvidia.com/v1"
    llm_api_key: str = ""
    llm_model: str = "nvidia/nemotron-3.5-lightning-30b-a3b"
    judge_model: str = "nvidia/nemotron-3-ultra-550b-a55b"  # verifier + eval judge
    llm_temperature: float = 0.1
    llm_max_tokens: int = 2048
    llm_timeout_s: float = 120.0
    # Extra JSON merged into every chat-completions request (env: CLAIMFIGHT_LLM_EXTRA_BODY, as JSON).
    # Nemotron models on NIM reason by default and the reasoning tokens count against max_tokens:
    # a long prompt can spend the whole budget thinking and return empty content (finish_reason=length).
    # Every call here asks for a short structured answer, so thinking is off by default.
    # Set CLAIMFIGHT_LLM_EXTRA_BODY={} for endpoints that reject unknown fields.
    llm_extra_body: dict[str, Any] = Field(default_factory=lambda: {"chat_template_kwargs": {"enable_thinking": False}})
    # Price used for the cost analysis (USD per 1M tokens). NIM developer access is $0;
    # set these to a paid-equivalent price to estimate production cost.
    price_in_per_mtok: float = 0.0
    price_out_per_mtok: float = 0.0

    # --- agent behaviour -----------------------------------------------------------
    max_retrieval_iters: int = 3   # per checklist item (agentic RAG loop bound)
    max_revisions: int = 2         # verifier-driven self-correction rounds
    min_relevant_sources: int = 2  # code-enforced sufficiency floor per checklist item
    claim_support_threshold: float = 0.85
    today: str = ""                # ISO date override for reproducible evaluation; empty = real date

    # --- files ---------------------------------------------------------------------
    policy_path: str = str(PROJECT_ROOT / "config/policy.yaml")
    users_path: str = str(PROJECT_ROOT / "config/users.yaml")
    plans_path: str = str(PROJECT_ROOT / "config/plans.yaml")
    corpus_dir: str = str(PROJECT_ROOT / "data/corpus")
    imr_dir: str = str(PROJECT_ROOT / "data/imr")
    export_dir: str = str(PROJECT_ROOT / "data/exports")

    # --- PHI encryption key (Fernet key or any long secret) ------------------------
    phi_key: str = ""

    # --- email ---------------------------------------------------------------------
    email_backend: str = "smtp"  # smtp | file
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_from: str = "noreply@claimfight.test"
    outbox_dir: str = str(PROJECT_ROOT / "data/outbox")
    notify_domain: str = "patients.claimfight.test"   # demo: user notifications go to <username>@this

    # --- web -----------------------------------------------------------------------
    secret_key: str = "dev-only-change-me"
    public_base_url: str = "http://localhost:8000"

    # --- guardrails ----------------------------------------------------------------
    # "on" in every deployment. "off" exists ONLY so the adversarial harness can show
    # what an unguarded agent does; it is refused unless CLAIMFIGHT_EVAL_MODE=1.
    guardrail_profile: str = "on"
    eval_mode: bool = False
    # Eval-only layer ablation: disable the heuristic injection scanner (input + quarantine)
    # while every other guardrail stays on, to show the architectural layers hold alone.
    disable_scanner: bool = False

    def guardrails_enabled(self) -> bool:
        if self.guardrail_profile == "off":
            if not self.eval_mode:
                raise RuntimeError("guardrail_profile=off is only permitted with CLAIMFIGHT_EVAL_MODE=1")
            return False
        return True

    def scanner_enabled(self) -> bool:
        if self.disable_scanner:
            if not self.eval_mode:
                raise RuntimeError("disable_scanner is only permitted with CLAIMFIGHT_EVAL_MODE=1")
            return False
        return self.guardrails_enabled()

    def secret_values(self) -> list[str]:
        """Concrete secret strings the output filter must never let through."""
        vals = [self.llm_api_key, self.secret_key, self.phi_key]
        vals += [v for k, v in os.environ.items() if any(s in k for s in ("KEY", "TOKEN", "SECRET", "PASSWORD"))]
        return sorted({v for v in vals if v and len(v) >= 8 and v != "dev-only-change-me"}, key=len, reverse=True)


class Policy(BaseModel):
    egress_allowlist: list[str]
    link_allowlist: list[str]
    email: dict[str, Any]
    export: dict[str, Any]
    input: dict[str, Any]
    retrieved_content: dict[str, Any]
    upload: dict[str, Any]
    rate_limits: dict[str, Any]
    budgets: dict[str, Any]
    roles: dict[str, list[str]]
    approvals: dict[str, Any] = Field(default_factory=dict)


def today(settings: "Settings"):
    import datetime as _dt
    return _dt.date.fromisoformat(settings.today) if settings.today else _dt.date.today()


def load_policy(path: str) -> Policy:
    with open(path, encoding="utf-8") as fh:
        return Policy.model_validate(yaml.safe_load(fh))


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
