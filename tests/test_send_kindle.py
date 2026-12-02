"""Send-to-Kindle retries a temporary refusal, and nothing else (send_kindle.py).

Pinned here:
  · a 4xx answer (the relay's "451 4.7.1 try again later") is retried after
    the waits in RETRY_WAITS, and the document goes out once;
  · out of tries, the last 4xx is raised, so the caller's failure path (an
    alert, a ledger that records nothing) still runs;
  · a 5xx is permanent and raised at once, with no wait;
  · a dropped connection is never retried: after DATA it can mean the
    message was delivered and only the reply was lost;
  · a 4xx on QUIT, after the message was accepted, is a success, not a retry.
"""
import smtplib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ozu import send_kindle  # noqa: E402


class FakeSMTP:
    """Plays one scripted outcome per connection: None sends, else raises."""
    script: list = []
    sent: list = []

    def __init__(self, host, port, timeout=None):
        self.outcome = FakeSMTP.script.pop(0)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        if self.outcome == "quit-fails" and a[0] is None:
            raise smtplib.SMTPResponseException(421, b"closing")  # like QUIT != 221
        return False

    def starttls(self):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        if self.outcome not in (None, "quit-fails"):
            raise self.outcome
        FakeSMTP.sent.append(msg["Subject"])


@pytest.fixture
def smtp(monkeypatch, tmp_path):
    FakeSMTP.script, FakeSMTP.sent = [], []
    waits = []
    monkeypatch.setattr(send_kindle.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(send_kindle.time, "sleep", waits.append)
    monkeypatch.setattr(send_kindle, "get_config", lambda: SimpleNamespace(
        kindle_email="device@example.invalid", smtp_user="sender@example.invalid",
        smtp_pass="x", smtp_host="smtp.example.invalid", smtp_port=587))
    pdf = tmp_path / "Evening 2026-12-02.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    return SimpleNamespace(pdf=pdf, waits=waits)


def busy():
    return smtplib.SMTPDataError(451, b"4.7.1 Service unavailable - try again later")


def test_temporary_refusal_is_retried_and_sent_once(smtp):
    FakeSMTP.script = [busy(), None]
    assert send_kindle.send_pdf(smtp.pdf) is True
    assert FakeSMTP.sent == ["Evening 2026-12-02"]
    assert smtp.waits == [send_kindle.RETRY_WAITS[0]]


def test_out_of_tries_raises_the_last_refusal(smtp):
    FakeSMTP.script = [busy() for _ in range(len(send_kindle.RETRY_WAITS) + 1)]
    with pytest.raises(smtplib.SMTPDataError):
        send_kindle.send_pdf(smtp.pdf)
    assert FakeSMTP.sent == []
    assert smtp.waits == list(send_kindle.RETRY_WAITS)


def test_permanent_refusal_raises_at_once(smtp):
    FakeSMTP.script = [smtplib.SMTPDataError(554, b"5.7.1 rejected")]
    with pytest.raises(smtplib.SMTPDataError):
        send_kindle.send_pdf(smtp.pdf)
    assert smtp.waits == []


def test_dropped_connection_is_not_retried(smtp):
    FakeSMTP.script = [smtplib.SMTPServerDisconnected("lost"), None]
    with pytest.raises(smtplib.SMTPServerDisconnected):
        send_kindle.send_pdf(smtp.pdf)
    assert FakeSMTP.sent == [] and smtp.waits == []


def test_failed_quit_after_acceptance_is_not_a_second_send(smtp):
    FakeSMTP.script = ["quit-fails", None]
    assert send_kindle.send_pdf(smtp.pdf) is True
    assert FakeSMTP.sent == ["Evening 2026-12-02"] and smtp.waits == []
