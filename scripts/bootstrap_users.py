"""First-start bootstrap: create demo accounts if the users file does not exist yet.

Accounts: alice, bob (patient) · maria (advocate) · admin (admin), all with
CLAIMFIGHT_DEMO_PASSWORD. Re-running never overwrites an existing users file.
"""
import os
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from claimfight.web.auth import hash_password  # noqa: E402

path = Path(os.environ.get("CLAIMFIGHT_USERS_PATH", "config/users.yaml"))
if path.exists():
    print(f"users file {path} exists; not touching it")
    sys.exit(0)
pw = os.environ.get("CLAIMFIGHT_DEMO_PASSWORD", "")
if len(pw) < 10:
    sys.exit("CLAIMFIGHT_DEMO_PASSWORD must be set (>= 10 chars) to create demo users")
users = [{"username": u, "role": r, "password_hash": hash_password(pw)}
         for u, r in (("alice", "patient"), ("bob", "patient"), ("maria", "advocate"), ("admin", "admin"))]
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(yaml.safe_dump({"users": users}, sort_keys=False))
os.chmod(path, 0o600)
print(f"created demo users in {path}")
