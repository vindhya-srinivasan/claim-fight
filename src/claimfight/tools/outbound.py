"""Side-effecting tools. `send_email` is reachable only from agent/actions.py::approval_node after a
recorded patient approval whose hash matches the letter, and after a second policy check.
`notify_user` sends internal notifications (approval needed, deadline reminders) to the user's own
notification address — it never carries a letter or case document.
"""

from __future__ import annotations

import smtplib
from email.message import EmailMessage
from pathlib import Path

from ..config import Settings


def send_email(settings: Settings, to: list[str], subject: str, body: str) -> dict:
    msg = EmailMessage()
    msg["From"] = settings.smtp_from
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg.set_content(body)
    if settings.email_backend == "file":
        out = Path(settings.outbox_dir)
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"{len(list(out.glob('*.eml'))) + 1:05d}.eml"
        path.write_bytes(bytes(msg))
        return {"backend": "file", "path": str(path), "to": to}
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20) as s:
        s.send_message(msg)
    return {"backend": "smtp", "to": to}


def notify_user(settings: Settings, username: str, subject: str, text: str) -> None:
    try:
        send_email(settings, [f"{username}@{settings.notify_domain}"], f"[ClaimFight] {subject}",
                   f"{text}\n\nOpen ClaimFight: {settings.public_base_url}\n")
    except Exception:  # noqa: BLE001 - a notification failure must never affect a case
        pass
