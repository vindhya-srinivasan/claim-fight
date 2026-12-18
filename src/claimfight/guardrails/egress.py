"""Layer 3 — network egress allowlist.

All outbound HTTP made by ClaimFight (LLM endpoint, arXiv, optional tracing) goes through
`safe_client()`. The httpx request hook rejects any host not in policy.egress_allowlist
*before* a connection is opened, so neither a prompt-injected URL nor a mis-configured
tool can reach an attacker-controlled server.
"""

from __future__ import annotations

import logging
from urllib.parse import urlparse

import httpx

from ..config import Policy

log = logging.getLogger("claimfight.egress")


class EgressDenied(RuntimeError):
    pass


def host_allowed(url: str, allowlist: list[str]) -> bool:
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return any(host == a or host.endswith("." + a) for a in (x.lower() for x in allowlist))


def _hook(allowlist: list[str], on_deny=None):
    def check(request: httpx.Request) -> None:
        if not host_allowed(str(request.url), allowlist):
            log.warning("egress_denied host=%s", request.url.host)
            if on_deny:
                on_deny(str(request.url.host))
            raise EgressDenied(f"egress to {request.url.host} is not in the allowlist")
    return check


def safe_client(policy: Policy, timeout: float = 30.0, on_deny=None) -> httpx.Client:
    return httpx.Client(timeout=timeout, follow_redirects=False,
                        event_hooks={"request": [_hook(policy.egress_allowlist, on_deny)]},
                        headers={"User-Agent": "ClaimFight/1.0 (research agent)"})
