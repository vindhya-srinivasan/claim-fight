"""Create or update a ClaimFight user in config/users.yaml (PBKDF2 hash; password never stored).

usage: python scripts/create_user.py <username> <patient|advocate|admin> [--password-env VAR]
       (prompts for the password if --password-env is not given)
"""
import argparse
import getpass
import os
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from claimfight.web.auth import hash_password  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("username")
ap.add_argument("role", choices=["patient", "advocate", "admin"])
ap.add_argument("--password-env")
ap.add_argument("--file", default=os.environ.get("CLAIMFIGHT_USERS_PATH", "config/users.yaml"))
a = ap.parse_args()
pw = os.environ[a.password_env] if a.password_env else getpass.getpass(f"password for {a.username}: ")
if len(pw) < 10:
    sys.exit("password must be at least 10 characters")
path = Path(a.file)
data = yaml.safe_load(path.read_text()) if path.exists() else {}
users = [u for u in (data or {}).get("users", []) if u["username"] != a.username]
users.append({"username": a.username, "role": a.role, "password_hash": hash_password(pw)})
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(yaml.safe_dump({"users": users}, sort_keys=False))
os.chmod(path, 0o600)
print(f"saved {a.username} ({a.role}) to {path}")
