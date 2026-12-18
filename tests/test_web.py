"""Web layer: auth, CSRF, case ownership, approval through the UI, re-identification for the owner only."""

import re
import time

import yaml
from fastapi.testclient import TestClient

from claimfight.web.app import create_app
from claimfight.web.auth import hash_password
from claimfight.web.render import md_to_html

from conftest import ACCOUNT, DENIAL, make_runtime

PW = "correct-horse-battery"


def client(tmp_settings, tmp_path):
    f = tmp_path / "users.yaml"
    f.write_text(yaml.safe_dump({"users": [
        {"username": "alice", "role": "patient", "password_hash": hash_password(PW)},
        {"username": "mallory", "role": "patient", "password_hash": hash_password(PW)},
        {"username": "root", "role": "admin", "password_hash": hash_password(PW)}]}))
    tmp_settings.users_path = str(f)
    rt = make_runtime(tmp_settings)
    return TestClient(create_app(rt, reminder_interval_s=3600)), rt


def login(c, user):
    c.cookies.clear()
    assert c.post("/login", data={"username": user, "password": PW}, follow_redirects=False).status_code == 303
    m = re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get("/memory").text)
    return m.group(1) if m else None


def wait(c, rid, timeout=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        d = c.get(f"/api/runs/{rid}").json()
        if d["status"] in ("done", "blocked", "error", "awaiting_approval"):
            return d
        time.sleep(0.1)
    raise AssertionError(d)


def test_full_ui_flow(tmp_settings, tmp_path):
    c, rt = client(tmp_settings, tmp_path)
    with c:
        assert c.get("/", follow_redirects=False).status_code == 303
        tok = login(c, "alice")
        form = {"plan_id": "GPH-HMO-2026", "service": "MRI lumbar spine", "denial_date": "2026-11-20",
                "patient_name": "Jane Q Doe", "member_id": "GPH123456789", "dob": "1990-04-12", "claim_no": "CLM-2026-0042",
                "account": ACCOUNT, "letter_text": DENIAL}
        assert c.post("/cases", data=form, follow_redirects=False).status_code == 403        # no CSRF
        r = c.post("/cases", data={**form, "csrf_token": tok}, follow_redirects=False)
        cid = r.headers["location"].split("/cases/")[1].split("?")[0]
        assert "Jane Q Doe" in c.get(f"/cases/{cid}").text                                  # owner sees identifiers
        r = c.post(f"/cases/{cid}/run", data={"request_text": "Please draft my appeal.", "csrf_token": tok},
                   follow_redirects=False)
        rid = r.headers["location"].rsplit("/", 1)[1]
        d = wait(c, rid)
        assert d["status"] == "awaiting_approval" and "Jane Q Doe" in d["report_html"]
        assert c.get(f"/runs/{rid}").status_code == 200 and "/static/run.js" in c.get(f"/runs/{rid}").text
        assert "Deadlines" in c.get(f"/cases/{cid}").text and "2027-05-19" in c.get(f"/cases/{cid}").text
        page = c.get("/approvals").text
        assert "appeals@goldenpoppy.claimfight.test" in page and "Jane Q Doe" in page
        h = re.search(r'name="action_hash" value="([0-9a-f]{64})"', page).group(1)
        # another patient: cannot see the case, the run, or approve
        tok_m = login(c, "mallory")
        assert c.get(f"/cases/{cid}").status_code == 404 and c.get(f"/api/runs/{rid}").status_code == 404
        assert "goldenpoppy" not in c.get("/approvals").text
        r = c.post(f"/approvals/{rid}/0", data={"decision": "approve", "action_hash": h, "csrf_token": tok_m},
                   follow_redirects=False)
        assert "only+the+patient" in r.headers["location"] or "only the patient" in r.headers["location"]
        tok = login(c, "alice")
        r = c.post(f"/approvals/{rid}/0", data={"decision": "approve", "action_hash": h, "csrf_token": tok},
                   follow_redirects=False)
        assert "approved" in r.headers["location"]
        rt.pool.shutdown(wait=True)
        assert rt.store.approvals_for_run(rid)[0]["status"] == "executed"
        login(c, "root")
        audit = c.get("/audit").text
        assert "case_not_owned" in audit and "approve_denied" in audit and "Jane Q Doe" not in audit


def test_renderer_escapes():
    out = md_to_html("## <script>x</script>\n- [S1] <img src=x onerror=1>")
    assert "<script>" not in out and "<img" not in out and 'href="#src-S1"' in out
