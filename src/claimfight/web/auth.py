"""Authentication, sessions and CSRF for the web UI.

* Users live in config/users.yaml (git-ignored) with PBKDF2-SHA256 password hashes
  (scripts/create_user.py). No plaintext passwords anywhere.
* Session = signed, time-limited cookie (itsdangerous), HttpOnly, SameSite=Strict.
* Every state-changing POST carries a per-session CSRF token checked in constant time.
* Failed logins are throttled per username.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import threading
import time
from pathlib import Path

import yaml
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

ITER = 310_000


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITER)
    return f"pbkdf2_sha256${ITER}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, it, salt_b64, dk_b64 = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt_b64), int(it))
        return hmac.compare_digest(dk, base64.b64decode(dk_b64))
    except (ValueError, TypeError):
        return False


class UserDirectory:
    def __init__(self, path: str):
        self.path = Path(path)

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        data = yaml.safe_load(self.path.read_text()) or {}
        return {u["username"]: u for u in data.get("users", [])}

    def authenticate(self, username: str, password: str) -> dict | None:
        u = self._load().get(username)
        # constant-ish time: always run one hash
        ok = verify_password(password, u["password_hash"]) if u else verify_password(password, hash_password("x"))
        return {"username": u["username"], "role": u["role"]} if (u and ok) else None

    def role_of(self, username: str) -> str | None:
        u = self._load().get(username)
        return u["role"] if u else None


class Sessions:
    COOKIE = "claimfight_session"
    MAX_AGE = 8 * 3600

    def __init__(self, secret: str):
        self.s = URLSafeTimedSerializer(secret, salt="claimfight-session")
        self.secret = secret.encode()

    def issue(self, username: str) -> str:
        return self.s.dumps({"u": username, "n": base64.urlsafe_b64encode(os.urandom(9)).decode()})

    def read(self, token: str | None) -> dict | None:
        if not token:
            return None
        try:
            return self.s.loads(token, max_age=self.MAX_AGE)
        except (BadSignature, SignatureExpired):
            return None

    def csrf_token(self, session: dict) -> str:
        return hmac.new(self.secret, f"csrf:{session['u']}:{session['n']}".encode(), hashlib.sha256).hexdigest()

    def check_csrf(self, session: dict, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(self.csrf_token(session), token)


class LoginThrottle:
    def __init__(self, max_failures: int = 5, window_s: int = 300):
        self.max, self.window = max_failures, window_s
        self._fail: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def blocked(self, username: str) -> bool:
        with self._lock:
            now = time.time()
            self._fail[username] = [t for t in self._fail.get(username, []) if now - t < self.window]
            return len(self._fail[username]) >= self.max

    def failure(self, username: str) -> None:
        with self._lock:
            self._fail.setdefault(username, []).append(time.time())
