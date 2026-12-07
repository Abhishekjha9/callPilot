"""Local mail outbox. CallPilot sends no email off this machine.

Password-reset and invitation messages are written as RFC 5322 files (mode 600) to CALLPILOT_MAIL_DIR, which
defaults to .callpilot/mail. A future phase can replace ``deliver`` with a real mail provider. Messages contain
one-time links, so the directory is private and the links are never logged.

    .venv/bin/python -m backend.app.mailer list        # recipients and subjects only
    .venv/bin/python -m backend.app.mailer show <id>   # print one message, including its link
"""
import os
import sys
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from uuid import uuid4

from .config import ROOT


def outbox() -> Path:
    return Path(os.getenv("CALLPILOT_MAIL_DIR", ROOT.parent / ".callpilot" / "mail")).resolve()


def deliver(to: str, subject: str, body: str) -> str:
    message = EmailMessage()
    message["From"] = "CallPilot <no-reply@callpilot.local>"
    message["To"], message["Subject"] = to, subject
    message["Date"] = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    message.set_content(body)
    folder = outbox()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}-{uuid4().hex[:8]}"
    descriptor = os.open(folder / f"{name}.eml", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(bytes(message))
    return name


def messages() -> list[Path]:
    folder = outbox()
    return sorted(folder.glob("*.eml")) if folder.is_dir() else []


def main(argv):
    from email import message_from_bytes
    if argv[:1] == ["list"]:
        for path in messages():
            mail = message_from_bytes(path.read_bytes())
            print(path.stem, mail["To"], mail["Subject"], sep="  ")
        return 0
    if len(argv) == 2 and argv[0] == "show":
        path = outbox() / f"{Path(argv[1]).name}.eml"
        print(path.read_text())
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
