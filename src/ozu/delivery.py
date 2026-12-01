"""One door for paper: every document leaves through `send`, and every
returning export arrives through `collect`.

A transport moves files to and from the reading device. There is one, the
Kindle: Send-to-Kindle email out (`send_kindle.send_pdf`), the Drive folder
the device exports to in (`ingest.pull`). Callers never talk to it
directly; they call

    send(pdf, kind, …) -> Receipt   after the transport accepts the file:
                                     the library version, then the
                                     `delivered` row, then statuses
    collect() -> [Path]             the exports that arrived or changed
    retire(thread) -> bool          remove a thread's documents from the
                                     device — the Kindle cannot, says so,
                                     and returns False

The ordering is the contract every ledger here relies on: nothing is
recorded for a document the transport did not accept, so a failed send is
never listed as safe to delete and its contents ride the next document. And
the library never stops a delivery from being recorded: if filing the copy
fails, the ledger row is still written (with no thread) and `ozu library
backfill` files it later.

`tests/test_delivery.py` holds that `send_kindle.send_pdf` is called from
this module only.
"""
from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .config import get_config

log = logging.getLogger("ozu.delivery")


@dataclass(frozen=True)
class Receipt:
    """What `send` did. Truthy exactly when the transport accepted the file,
    so `if delivery.send(...)` reads as it did with a bare bool."""
    accepted: bool
    name: str
    transport: str
    thread: str | None = None
    version: int | None = None
    stored: Path | None = None      # the library copy, when one was filed

    def __bool__(self) -> bool:
        return self.accepted


class Transport(Protocol):
    name: str

    def send(self, pdf: Path) -> bool:
        """Hand one PDF to the device. False when not configured."""

    def collect(self) -> list[Path]:
        """Fetch what the device exported; the new or changed files."""

    def retire(self, thread: str) -> bool:
        """Remove a thread's documents from the device. True only when it
        actually did — a transport must never claim a deletion."""


class Kindle:
    """Send-to-Kindle out, the Drive export folder in. Retiring is not
    something Amazon offers a sender: finished documents go on the delete
    list instead (`library.dead_documents`)."""
    name = "kindle"

    def send(self, pdf: Path) -> bool:
        from . import send_kindle          # looked up per call: tests patch it
        return send_kindle.send_pdf(pdf)

    def collect(self) -> list[Path]:
        from . import ingest
        raw = get_config().raw_dir

        def snapshot() -> dict[Path, tuple[int, int]]:
            # A file that vanishes mid-walk, or a dangling link, is left
            # out: the snapshot only names what changed, and must never be
            # what stops the pull itself (it runs before the pull, every tick).
            out: dict[Path, tuple[int, int]] = {}
            if not raw.is_dir():
                return out
            for p in raw.rglob("*.pdf"):
                try:
                    st = p.stat()
                except OSError:
                    continue
                out[p] = (st.st_mtime_ns, st.st_size)
            return out

        before = snapshot()
        ingest.pull()
        after = snapshot()
        return sorted(p for p, sig in after.items() if before.get(p) != sig)

    def retire(self, thread: str) -> bool:
        log.info("the Kindle cannot remove a sent document; %s stays on the "
                 "delete list", thread)
        return False


_transport: Transport = Kindle()


def transport() -> Transport:
    return _transport


def use(t: Transport) -> Transport:
    """Swap the transport (tests, or a deployment with another device);
    returns the previous one so it can be put back."""
    global _transport
    previous, _transport = _transport, t
    return previous


def send(pdf: Path, kind: str, *, build_id: str | None = None,
         rev: int | None = None, source: str | None = None,
         sent_on: str | None = None, con=None) -> Receipt:
    """Send one document and, only once the transport accepted it, keep it:
    the library version first, then the `delivered` row pointing at it.

    `kind` is the ledger kind (`morning`, `build`, `research`, …), `build_id`
    and `rev` the Build facts the delete list needs, `source` the vault note
    the document came from (the wall reads it). `con` lets a caller that
    holds a connection with its own pending writes share it."""
    from . import db, edition, library
    pdf = Path(pdf)
    name = pdf.stem
    t = _transport
    if not t.send(pdf):
        return Receipt(False, name, t.name)
    con = con if con is not None else db.connect(get_config().db_path)
    sent_on = sent_on or dt.date.today().isoformat()
    ref = None
    try:
        edition.ensure_ledgers(con)
        library.backfill_thread(con, library.thread_id(kind, name, build_id),
                                skip=name)
        ref = library.add_version(pdf, kind=kind, name=name, sent_on=sent_on,
                                  build_id=build_id, rev=rev, source=source,
                                  con=con)
    except Exception:  # noqa: BLE001 — the ledger row matters more
        log.warning("library: could not file %s; the ledger row is written "
                    "without it — `ozu library backfill` files it later",
                    name, exc_info=True)
    edition.record(con, name, kind, build_id=build_id, rev=rev,
                   sent_on=sent_on, thread=ref.thread if ref else None,
                   version=ref.version if ref else None)
    try:
        library.refresh_status(con, dt.date.today())
    except Exception:  # noqa: BLE001
        log.warning("library: status refresh failed", exc_info=True)
    if ref is not None:
        try:   # the site follows the library; it never fails a send
            from . import library_page
            library_page.refresh([ref.thread], con)
        except Exception:  # noqa: BLE001
            log.warning("library: page refresh failed", exc_info=True)
    return Receipt(True, name, t.name, ref.thread if ref else None,
                   ref.version if ref else None, ref.path if ref else None)


def collect() -> list[Path]:
    """Fetch the device's exports through the transport."""
    return _transport.collect()


def retire(thread: str) -> bool:
    """Ask the transport to remove a thread from the device. The Kindle
    cannot; False means the thread stays on the delete list."""
    return _transport.retire(thread)
