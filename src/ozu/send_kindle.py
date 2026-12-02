"""Send-to-Kindle delivery for the weekly digest PDF.

The only outbound message the pipeline sends, and it goes to the owner's own
device: one email, PDF attached, to their @kindle.com address via SMTP
credentials in ~/ozu-data/.env. All three of OZU_KINDLE_EMAIL, OZU_SMTP_USER and
OZU_SMTP_PASS must be set or this is a no-op and the digest stays a local
file — the sender address must also be on Amazon's approved list
(amazon.com/sendtokindle → Manage Your Content and Devices → Preferences).
"""
from __future__ import annotations

import logging
import smtplib
import time
from email.message import EmailMessage
from pathlib import Path

from .config import get_config

log = logging.getLogger("ozu.send_kindle")

# Seconds to wait before each further try after a temporary (4xx) refusal.
# A relay answering "451 4.7.1 try again later" means exactly that, and one
# such answer at 20:00 used to lose the whole evening document until someone
# re-ran it by hand. The waits are short on purpose: the caller usually holds
# the pipeline lock while it sends, so every minute here is a minute the
# five-minute tick queues behind it. The worst case is about six minutes.
RETRY_WAITS = (60, 300)


def _temporary(exc: Exception) -> bool:
    """True only for an explicit 4xx answer from the server.

    That is the one failure known not to have delivered: the server said no,
    and said it in words. A dropped connection or a timeout is *not* retried,
    because after DATA it can mean the message went through and only the
    reply was lost, and a retry would put a second copy on the device.
    """
    code = getattr(exc, "smtp_code", None)
    return isinstance(exc, smtplib.SMTPResponseException) and \
        isinstance(code, int) and 400 <= code < 500


def send_pdf(path: Path) -> bool:
    """Email one PDF to the Kindle. Returns False when not configured."""
    cfg = get_config()
    if not (cfg.kindle_email and cfg.smtp_user and cfg.smtp_pass):
        log.info("send-to-kindle not configured; digest stays local")
        return False
    msg = EmailMessage()
    msg["From"] = cfg.smtp_user
    msg["To"] = cfg.kindle_email
    msg["Subject"] = path.stem
    # The body is never read on the device — Send-to-Kindle keeps the
    # attachment and discards it — but "Weekly Ozu digest attached" on a Build
    # result or a research brief is wrong in the sender's own Sent folder, which
    # is where a delivery is chased when one goes missing.
    msg.set_content(f"{path.stem} attached.")
    msg.add_attachment(path.read_bytes(), maintype="application",
                       subtype="pdf", filename=path.name)
    waits = list(RETRY_WAITS)
    while True:
        accepted = False
        try:
            with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=60) as smtp:
                smtp.starttls()
                smtp.login(cfg.smtp_user, cfg.smtp_pass)
                smtp.send_message(msg)
                accepted = True
            break
        except smtplib.SMTPException as exc:
            if accepted:
                # The message is in; only the goodbye failed (the context
                # manager's QUIT raises on anything but 221). Retrying here
                # would deliver a second copy.
                log.warning("%s: accepted, but QUIT failed: %s", path.name, exc)
                break
            if not (_temporary(exc) and waits):
                raise          # permanent, ambiguous, or out of tries: say so
            wait = waits.pop(0)
            log.warning("%s: server answered %s, trying again in %ss",
                        path.name, exc.smtp_code, wait)
            time.sleep(wait)
    # The file, never the address: the @kindle.com address is half of a
    # delivery credential (whoever has it and passes as an approved sender
    # puts documents on the device), and anything that greps the journal
    # would print it.
    log.info("%s sent to Send-to-Kindle", path.name)
    return True
