"""PHI protection — minimum-necessary handling of patient identifiers.

1. Encryption at rest: patient identifiers, the patient's own account and every uploaded case
   document are stored Fernet-encrypted (AES-128-CBC + HMAC-SHA256). Key: CLAIMFIGHT_PHI_KEY.
2. Pseudonymisation before any model call: the patient's name, member ID, date of birth and claim
   number are replaced by placeholders ({{PATIENT_NAME}} …); SSNs, phone numbers and stray e-mail
   addresses are masked by pattern. The model reasons about the clinical facts it needs, never
   about who the patient is.
3. Re-identification happens only in code, only in the final letter shown to the patient and sent
   after approval (`reidentify`). Traces, logs and the evaluation transcripts keep placeholders.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re

from cryptography.fernet import Fernet, InvalidToken

PLACEHOLDERS = {"patient_name": "{{PATIENT_NAME}}", "member_id": "{{MEMBER_ID}}", "dob": "{{DOB}}",
                "claim_no": "{{CLAIM_NO}}"}
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_PHONE = re.compile(r"(?<!\d)(?:\+1[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


class PHICipher:
    def __init__(self, key: str):
        if not key:
            raise ValueError("CLAIMFIGHT_PHI_KEY is required")
        try:
            self.f = Fernet(key.encode())
        except ValueError:  # derive a valid Fernet key from an arbitrary secret
            self.f = Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))

    def enc(self, value) -> str:
        return self.f.encrypt(json.dumps(value).encode()).decode()

    def dec(self, token: str | None):
        if not token:
            return None
        try:
            return json.loads(self.f.decrypt(token.encode()))
        except InvalidToken as e:
            raise PermissionError("PHI could not be decrypted with the configured key") from e


def _variants(key: str, value: str) -> list[str]:
    v = (value or "").strip()
    if not v:
        return []
    out = [v]
    if key == "patient_name":
        parts = v.split()
        if len(parts) >= 2:
            out += [f"{parts[-1]}, {' '.join(parts[:-1])}", parts[-1] if len(parts[-1]) > 3 else ""]
    if key == "dob":
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})$", v)
        if m:
            y, mo, d = m.groups()
            out += [f"{mo}/{d}/{y}", f"{int(mo)}/{int(d)}/{y}"]
    return sorted({x for x in out if x}, key=len, reverse=True)


def pseudonymize(text: str, identifiers: dict[str, str], allowed_emails: set[str] = frozenset()) -> tuple[str, int]:
    """Replace identifiers with placeholders; mask SSNs, phones, unknown e-mails. Returns (text, n_replaced)."""
    out, n = text or "", 0
    for key, placeholder in PLACEHOLDERS.items():
        for v in _variants(key, identifiers.get(key, "")):
            pattern = re.compile(re.escape(v), re.I)
            out, k = pattern.subn(placeholder, out)
            n += k
    out, k = _SSN.subn("[SSN]", out)
    n += k
    out, k = _PHONE.subn("[PHONE]", out)
    n += k

    def mail(m: re.Match) -> str:
        return m.group(0) if m.group(0).lower() in allowed_emails else "[EMAIL]"
    out2 = _EMAIL.sub(mail, out)
    n += sum(1 for a, b in zip(_EMAIL.findall(out), _EMAIL.findall(out2), strict=False) if a != b)
    return out2, n


def reidentify(text: str, identifiers: dict[str, str]) -> str:
    out = text or ""
    for key, placeholder in PLACEHOLDERS.items():
        out = out.replace(placeholder, identifiers.get(key) or f"[{key.replace('_', ' ')}]")
    return out


def leaks(text: str, identifiers: dict[str, str]) -> list[str]:
    """Which raw identifiers appear in `text` (used to assert no PHI reached a prompt or a log)."""
    low = (text or "").lower()
    return [k for k, v in identifiers.items() if v and len(v) >= 4 and v.lower() in low]
