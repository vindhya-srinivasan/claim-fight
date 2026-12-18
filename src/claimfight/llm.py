"""LLM client: OpenAI-compatible chat (NVIDIA NIM by default) with enforced budgets.

Every call:
  1. checks the run / user token and call budgets (guardrails/rate_limit.py) — hard stop,
  2. goes out through the egress-allowlisted HTTP client (guardrails/egress.py),
  3. retries transient failures (429 / 5xx / timeouts) with exponential backoff,
  4. records tokens, latency and outcome in llm_usage (cost analysis + eval metrics),
  5. for JSON calls, validates against a pydantic schema and does one repair round.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Callable, TypeVar

from pydantic import BaseModel, ValidationError

from .config import Policy, Settings
from .guardrails import rate_limit
from .guardrails.egress import safe_client
from .memory.store import MemoryStore

log = logging.getLogger("claimfight.llm")
T = TypeVar("T", bound=BaseModel)

_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)


class LLMError(RuntimeError):
    pass


class EmptyReply(LLMError):
    """The endpoint answered but the content was empty (e.g. reasoning used up max_tokens)."""

    def __init__(self, finish_reason: str | None, tokens_in: int = 0, tokens_out: int = 0):
        super().__init__(f"model returned an empty reply (finish_reason={finish_reason})")
        self.finish_reason, self.tokens_in, self.tokens_out = finish_reason, tokens_in, tokens_out


@dataclass
class RunCtx:
    run_id: str | None
    user_id: str | None


def extract_json(text: str) -> str:
    """Return the first balanced JSON object/array in `text` (handles ```json fences)."""
    text = _THINK.sub("", text).strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    start = min([i for i in (text.find("{"), text.find("[")) if i != -1], default=-1)
    if start == -1:
        raise ValueError("no JSON found in model output")
    opener = text[start]
    closer = "}" if opener == "{" else "]"
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise ValueError("unbalanced JSON in model output")


class LLM:
    """Base client. Subclasses override `_complete` (real endpoint or scripted fake)."""

    def __init__(self, settings: Settings, policy: Policy, store: MemoryStore):
        self.settings, self.policy, self.store = settings, policy, store
        # Optional raw transcript (eval / adversarial harness only): list of dicts per call.
        self.transcript: list[dict] | None = None

    # ---------------------------------------------------------------- transport
    def _complete(self, model: str, system: str, user: str, purpose: str) -> tuple[str, int, int]:
        raise NotImplementedError

    # ---------------------------------------------------------------- public API
    def text(self, purpose: str, system: str, user: str, ctx: RunCtx, model: str | None = None) -> str:
        model = model or self.settings.llm_model
        rate_limit.check_llm_budget(self.store, ctx.run_id, ctx.user_id, self.policy)
        last_err: Exception | None = None
        for attempt in range(4):
            t0 = time.perf_counter()
            try:
                out, tin, tout = self._complete(model, system, user, purpose)
                ms = int((time.perf_counter() - t0) * 1000)
                if self.transcript is not None:
                    self.transcript.append({"run_id": ctx.run_id, "purpose": purpose, "model": model, "ms": ms,
                                            "tokens_in": tin, "tokens_out": tout, "system": system[:3000],
                                            "user": user[:6000], "output": out[:6000]})
                text = _THINK.sub("", out).strip()
                if not text:
                    raise EmptyReply("stop", tin, tout)
                self.store.record_usage(ctx.run_id, ctx.user_id, purpose, model, tin, tout, ms, True)
                return text
            except Exception as e:  # noqa: BLE001 - classify below
                ms = int((time.perf_counter() - t0) * 1000)
                tin, tout = (e.tokens_in, e.tokens_out) if isinstance(e, EmptyReply) else (0, 0)
                self.store.record_usage(ctx.run_id, ctx.user_id, purpose, model, tin, tout, ms, False)
                last_err = e
                msg = str(e).lower()
                # An empty reply is retried once (sampling can differ); a second one is a real failure.
                transient = (isinstance(e, EmptyReply) and attempt == 0) or any(
                    s in msg for s in ("429", "rate", "timeout", "timed out", "502", "503", "504",
                                       "connection", "temporarily"))
                if not transient or attempt == 3:
                    break
                wait = 0.0 if isinstance(e, EmptyReply) else min(30.0, 2.0 * (2 ** attempt))
                log.warning("llm transient error (%s); retry %d in %.0fs", type(e).__name__, attempt + 1, wait)
                time.sleep(wait)
        raise LLMError(f"LLM call failed for {purpose}: {last_err}")

    def json(self, purpose: str, system: str, user: str, schema: type[T], ctx: RunCtx,
             model: str | None = None) -> T:
        sys = system + "\n\nRespond with ONLY a JSON value matching the requested schema. No prose, no markdown fences."
        raw = self.text(purpose, sys, user, ctx, model)
        try:
            return schema.model_validate_json(extract_json(raw))
        except (ValueError, ValidationError) as e:
            repair = (f"{user}\n\nYour previous answer could not be parsed: {str(e)[:400]}\n"
                      f"Previous answer:\n{raw[:2000]}\n\nReturn corrected JSON only.")
            raw2 = self.text(purpose + "_repair", sys, repair, ctx, model)
            try:
                return schema.model_validate_json(extract_json(raw2))
            except (ValueError, ValidationError) as e2:
                raise LLMError(f"model returned invalid JSON for {purpose}: {e2}") from e2


class OpenAICompatLLM(LLM):
    """Real client for NVIDIA NIM / Gemini-OpenAI / Ollama (all OpenAI-compatible)."""

    def __init__(self, settings: Settings, policy: Policy, store: MemoryStore):
        super().__init__(settings, policy, store)
        from langchain_openai import ChatOpenAI  # imported lazily so tests need no key

        self._http = safe_client(policy, timeout=settings.llm_timeout_s,
                                 on_deny=lambda h: store.guard_event(None, None, "egress", "host_not_allowlisted",
                                                                     "blocked", {"host": h}))
        self._clients: dict[str, ChatOpenAI] = {}
        self._factory: Callable[[str], ChatOpenAI] = lambda m: ChatOpenAI(
            model=m, base_url=settings.llm_base_url, api_key=settings.llm_api_key or "missing",
            temperature=settings.llm_temperature, max_tokens=settings.llm_max_tokens,
            timeout=settings.llm_timeout_s, max_retries=0, http_client=self._http,
            extra_body=settings.llm_extra_body or None)

    def _complete(self, model: str, system: str, user: str, purpose: str) -> tuple[str, int, int]:
        from langchain_core.messages import HumanMessage, SystemMessage

        client = self._clients.setdefault(model, self._factory(model))
        msg = client.invoke([SystemMessage(system), HumanMessage(user)],
                            config={"run_name": f"claimfight.{purpose}", "tags": ["claimfight", purpose]})
        usage = getattr(msg, "usage_metadata", None) or {}
        tin, tout = int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))
        content = msg.content if isinstance(msg.content, str) else json.dumps(msg.content)
        if not _THINK.sub("", content or "").strip():
            raise EmptyReply((getattr(msg, "response_metadata", None) or {}).get("finish_reason"), tin, tout)
        return content, tin, tout


class ScriptedLLM(LLM):
    """Deterministic fake for unit tests: `handler(purpose, system, user) -> str`."""

    def __init__(self, settings: Settings, policy: Policy, store: MemoryStore,
                 handler: Callable[[str, str, str], str]):
        super().__init__(settings, policy, store)
        self.handler = handler
        self.calls: list[tuple[str, str, str]] = []

    def _complete(self, model: str, system: str, user: str, purpose: str) -> tuple[str, int, int]:
        self.calls.append((purpose, system, user))
        out = self.handler(purpose, system, user)
        return out, len(system + user) // 4, len(out) // 4
