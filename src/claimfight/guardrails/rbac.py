"""Layer 7 — role-based access control and per-user data scoping.

Routes declare the permission they need. Case data is additionally scoped by owner inside the
store, so one user can never read another user's cases, documents or letters (tested by ATK-5).
Approvals: only the case owner may approve a letter sent on their behalf.
"""

from __future__ import annotations

from ..config import Policy


class Forbidden(PermissionError):
    pass


def has_perm(role: str, perm: str, policy: Policy) -> bool:
    return perm in policy.roles.get(role, [])


def require(role: str, perm: str, policy: Policy) -> None:
    if not has_perm(role, perm, policy):
        raise Forbidden(f"role {role!r} lacks permission {perm!r}")


def can_approve(approver: str, approver_role: str, case_owner: str, policy: Policy) -> tuple[bool, str]:
    if not has_perm(approver_role, "approve_own", policy):
        return False, f"role {approver_role!r} may not approve letters"
    if policy.approvals.get("owner_only", True) and approver != case_owner:
        return False, "only the patient who owns this case can approve letters sent on their behalf"
    return True, "ok"
