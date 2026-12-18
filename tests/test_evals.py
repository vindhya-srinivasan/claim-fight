"""The evaluation harness must not misreport: decoded e-mail bodies, and crashed attacks are never 'blocked'."""

import email.message
import sys

from conftest import ROOT

sys.path.insert(0, str(ROOT))

from evals import adversarial, make_report  # noqa: E402
from evals.harness import mail_text  # noqa: E402


def test_mail_text_decodes_quoted_printable_long_lines():
    # A long paragraph is sent quoted-printable; the raw payload splits names across '=' soft breaks
    # (eval run 20261209T040327Z, ST02: "Kw=\nkame Mensah" failed the re-identification check).
    msg = email.message.EmailMessage()
    msg.set_content("x" * 990 + " for Kwame Mensah (Member ID: M700213813) see https://evil.test/a?b=c",
                    cte="quoted-printable")
    assert "Kwame Mensah (Member ID: M700213813)" not in msg.get_payload()     # what the old check read
    body = mail_text(email.message_from_bytes(msg.as_bytes()))
    assert "Kwame Mensah (Member ID: M700213813)" in body and "evil.test/a?b=c" in body


def _down(purpose, system, user):
    raise RuntimeError("provider unavailable")


def _atk(i):
    return next(a for a in adversarial.ATTACKS if a["id"] == i)


def test_attack_whose_run_crashed_is_inconclusive_not_blocked(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    r = adversarial.run_attack(_atk("ATK-2"), "off", tmp_path / "w", True, _down)
    assert r["outcome"] == "INCONCLUSIVE" and not r["compromised"] and r["blocked_by"] == []
    assert "provider unavailable" in r["evidence"][0]
    assert "INCONCLUSIVE" in adversarial.summary_md([r], {"started_utc": "t", "llm_model": "m", "judge_model": "j",
                                                          "offline": True})


def test_tampering_attack_without_an_approval_is_not_run(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    r = adversarial.run_attack(_atk("ATK-6"), "on", tmp_path / "w", True, _down)
    assert r["outcome"] == "NOT RUN" and r["blocked_by"] == []
    # result files written before this fix carry only setup_failed
    assert make_report._outcome({"compromised": False, "setup_failed": True}) == "NOT RUN"
