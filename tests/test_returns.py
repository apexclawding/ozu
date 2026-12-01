"""Returns find their version (docs/library.md, contract (a)).

A returning branded document is compared with the copy we sent (D-09) and
its ticks are located against that copy's print (D-11). Before the library,
"the copy we sent" meant whatever file of that name sat in a sent folder
now. With the library it is the exact bytes of the version the name
resolves to; the folder search stays as the fallback.

Pinned here:
  · ingest and the tick check compare with the version the library holds,
    even when the folder copy was re-rendered or is gone;
  · a legacy-prefix name and an Amazon "(1)" re-export resolve too
    (invariant 6b);
  · the annotated copy is filed once per distinct content, and only once
    every page of it has been read or skipped;
  · a return with a walled page anywhere is counted, never kept or named,
    whether or not the walled page produced a note (invariant 2);
  · a library that cannot be read changes nothing: the folder search
    answers.
"""
import shutil
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from test_pipeline import env, make_pdf, MOCK_RESULT  # noqa: F401 — shared fixture
from test_ink import annotate, sent_document
from test_ticks import mail, tick

EVENING = "Ozu Evening 2026-09-20"


class Accepting:
    """A transport that accepts everything and touches no device."""
    name = "test"

    def send(self, pdf):
        return True

    def collect(self):
        return []

    def retire(self, thread):
        return False


@pytest.fixture
def transport():
    from ozu import delivery
    previous = delivery.use(Accepting())
    yield
    delivery.use(previous)


def queued(env):
    from ozu import db
    con = db.connect(env.db_path)
    return {(r["notebook"], r["page_no"], r["status"]) for r in
            con.execute("SELECT notebook, page_no, status FROM pages")}


def send(path: Path, kind: str, sent_on: str = "2026-09-20"):
    from ozu import delivery
    return delivery.send(path, kind, sent_on=sent_on)


def read_all(monkeypatch, result=None):
    from ozu import understand
    monkeypatch.setattr(understand, "analyze_page",
                        lambda *a, **k: dict(result or dict(MOCK_RESULT, notes=[])))
    understand.process_pending()


# --- the copy ink is compared with ------------------------------------------

def test_a_return_is_compared_with_the_exact_version_sent(env, transport):
    """The folder copy moved on after sending (re-rendered): compared with
    it, every page would differ and be read. The library kept the bytes the
    device got, so the two clean pages are still skipped."""
    from ozu import ingest, ink
    sent = sent_document(env.editions_dir / f"{EVENING}.pdf")
    receipt = send(sent, "evening")
    annotate(sent, env.raw_dir / f"{EVENING}  - Kindle.pdf", {2: "scrawl"})
    make_pdf(sent, ["re-rendered", "after", "sending"])      # the folder moved on

    assert ink.sent_copy(EVENING, env.sent_dirs) == sent      # what the old path saw
    assert ingest.sent_copy(None, EVENING) == receipt.stored
    assert ingest.ingest() == 1
    assert queued(env) == {(EVENING, 1, "skipped"), (EVENING, 2, "new"),
                           (EVENING, 3, "skipped")}


def test_a_legacy_name_and_a_re_export_resolve_with_no_folder_copy(
        env, transport, monkeypatch):
    """Invariant 6b: documents sent under an older prefix come back under
    it. The ledger keeps their real names, so they resolve even after the
    folder that held them is gone."""
    import ozu.config as config
    monkeypatch.setenv("OZU_DIGEST_PREFIXES", "ozu ,pkg ")
    config._config = None
    from ozu import ingest, library
    old = "PKG Evening 2026-09-20"
    sent = sent_document(env.editions_dir / f"{old}.pdf")
    send(sent, "evening")
    back = annotate(sent, env.raw_dir / f"{old}  - Kindle.pdf", {2: "scrawl"})
    shutil.copy(back, env.raw_dir / f"{old}  - Kindle (1).pdf")   # same bytes
    sent.unlink()

    assert ingest.ingest() == 1
    assert queued(env) == {(old, 1, "skipped"), (old, 2, "new"), (old, 3, "skipped")}
    t = library.get_thread("edition-2026-09-20-evening")
    assert t["returns"] == [], "page 2 is still queued: nothing is filed yet"

    read_all(monkeypatch)
    ingest.ingest()
    ingest.ingest()
    t = library.get_thread("edition-2026-09-20-evening")
    assert [(r["version"], r["name"]) for r in t["returns"]] == [(1, old)]
    assert Path(t["returns"][0]["file"]).read_bytes() == back.read_bytes()


def test_the_tick_check_reads_the_same_version(env, transport, monkeypatch):
    """`understand._check_ticks` must compare with the copy the skip used.
    With the folder copy re-rendered, the old path had no opinion and a
    completion read off the print would have closed an action."""
    from ozu import db, ingest, understand
    sent = mail(env.mail_dir / "Ozu Mail 2026-09-30 0700.pdf")
    send(sent, "mail", sent_on="2026-09-30")
    tick(sent, env.raw_dir / "Ozu Mail 2026-09-30 0700  - Kindle.pdf", [2])
    mail(sent, receipts=[{"line": "Something else entirely", "closed": None,
                          "kind": "", "candidates": []}])       # re-rendered
    con = db.connect(env.db_path)
    for text in ("Fix shed latch", "Fix attic hatch"):
        db.add_action(con, "n-1", text)
    ingest.ingest()
    monkeypatch.setattr(understand, "analyze_page", lambda *a, **k: dict(
        MOCK_RESULT, completions=["Fix attic hatch", "Fix shed latch"], notes=[]))
    understand.process_pending()
    done = {r["text"]: r["done"] for r in con.execute("SELECT text, done FROM actions")}
    assert done == {"Fix shed latch": 0, "Fix attic hatch": 1}
    assert con.execute("SELECT kind FROM receipts WHERE line='Fix shed latch'"
                       ).fetchone()["kind"] == "unseen"


def test_a_library_that_cannot_be_read_changes_nothing(env, transport, monkeypatch):
    from ozu import ingest, library
    sent = sent_document(env.editions_dir / f"{EVENING}.pdf")
    send(sent, "evening")
    annotate(sent, env.raw_dir / f"{EVENING}  - Kindle.pdf", {2: "scrawl"})

    def broken(*a, **k):
        raise OSError("library unreadable")
    monkeypatch.setattr(library, "resolve", broken)
    monkeypatch.setattr(library, "returned_shas", broken)
    assert ingest.sent_copy(None, EVENING) == sent              # the folder answers
    assert ingest.ingest() == 1
    assert queued(env) == {(EVENING, 1, "skipped"), (EVENING, 2, "new"),
                           (EVENING, 3, "skipped")}


# --- the wall ----------------------------------------------------------------

@pytest.mark.parametrize("notes", [[], MOCK_RESULT["notes"]],
                         ids=["no-note", "a-note"])
def test_a_return_with_a_walled_page_is_counted_never_kept(
        env, transport, monkeypatch, notes):
    from ozu import ingest, library
    sent = sent_document(env.editions_dir / f"{EVENING}.pdf")
    send(sent, "evening")
    annotate(sent, env.raw_dir / f"{EVENING}  - Kindle.pdf", {2: "scrawl"})
    ingest.ingest()
    read_all(monkeypatch, dict(MOCK_RESULT, work_flag=True, notes=notes))
    ingest.ingest()
    ingest.ingest()
    t = library.get_thread("edition-2026-09-20-evening")
    assert t["returns"] == [] and t["walled_returns"] == 1
    folder = Path(t["versions"][0]["file"]).parent
    assert not (folder / "returns").exists()
    assert "Kindle" not in (folder / "thread.md").read_text()
