"""The library page follows the library (docs/library.md, "The site").

Pinned here:
  · a send refreshes the page of the thread it filed, once;
  · an ingest pass that files a return, or a notebook export, refreshes the
    threads it changed in one call, however many pages or exports it met;
  · the nightly run ends with a full build;
  · a page build that raises never fails a send, an ingest or the run.
"""
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from test_pipeline import env, make_pdf  # noqa: F401 — shared fixture
from test_ink import annotate, sent_document
from test_notebooks import three_exports, THREAD
from test_returns import Accepting, EVENING, read_all  # noqa: F401


def spy(monkeypatch, *, boom=False):
    from ozu import library_page
    calls = []

    def refresh(thread_ids, con=None, out=None):
        calls.append(sorted(thread_ids))
        if boom:
            raise RuntimeError("page build broke")
    monkeypatch.setattr(library_page, "refresh", refresh)
    return calls


def accepting():
    from ozu import delivery
    return delivery.use(Accepting())


def test_a_send_refreshes_the_thread_it_filed(env, tmp_path, monkeypatch):
    from ozu import delivery
    calls = spy(monkeypatch)
    prev = accepting()
    try:
        pdf = tmp_path / "Ozu Research 20260901-x.pdf"
        make_pdf(pdf, ["brief"])
        receipt = delivery.send(pdf, "research", sent_on="2026-09-01")
    finally:
        delivery.use(prev)
    assert receipt and calls == [["research-20260901-x"]]


def test_a_refused_send_refreshes_nothing(env, tmp_path, monkeypatch):
    from ozu import delivery
    calls = spy(monkeypatch)
    pdf = tmp_path / "Ozu Research 20260901-x.pdf"
    make_pdf(pdf, ["brief"])
    assert not delivery.send(pdf, "research")
    assert calls == []


def test_a_page_build_that_raises_does_not_fail_a_send(env, tmp_path, monkeypatch):
    from ozu import db, delivery
    calls = spy(monkeypatch, boom=True)
    prev = accepting()
    try:
        pdf = tmp_path / "Ozu Research 20260901-x.pdf"
        make_pdf(pdf, ["brief"])
        receipt = delivery.send(pdf, "research", sent_on="2026-09-01")
    finally:
        delivery.use(prev)
    assert receipt and receipt.thread == "research-20260901-x" and calls
    assert db.connect(env.db_path).execute(
        "SELECT COUNT(*) FROM delivered").fetchone()[0] == 1


def test_an_ingest_that_files_a_return_refreshes_that_thread_once(env, monkeypatch):
    from ozu import delivery, ingest
    prev = accepting()
    try:
        sent = sent_document(env.editions_dir / f"{EVENING}.pdf")
        delivery.send(sent, "evening", sent_on="2026-09-20")
    finally:
        delivery.use(prev)
    annotate(sent, env.raw_dir / f"{EVENING}  - Kindle.pdf", {2: "scrawl"})
    calls = spy(monkeypatch)
    ingest.ingest()
    assert calls == [], "page 2 is still queued: nothing is filed yet"
    read_all(monkeypatch)
    ingest.ingest()
    assert calls == [["edition-2026-09-20-evening"]]
    ingest.ingest()
    assert len(calls) == 1, "an export already filed changes nothing"


def test_an_ingest_that_files_notebook_exports_refreshes_in_one_call(env, monkeypatch):
    from ozu import ingest
    three_exports(env)
    calls = spy(monkeypatch)
    ingest.ingest()
    assert calls == [[THREAD]]
    ingest.ingest()
    assert len(calls) == 1


def test_a_page_build_that_raises_does_not_fail_an_ingest(env, monkeypatch):
    from ozu import ingest, library
    three_exports(env)
    calls = spy(monkeypatch, boom=True)
    assert ingest.ingest() == 4
    assert calls
    assert len(library.get_thread(THREAD)["versions"]) == 2


def test_the_nightly_run_ends_with_a_full_build_and_survives_its_failure(env, monkeypatch):
    from types import SimpleNamespace as NS
    from ozu import delivery, library_page, pipeline
    built = []
    monkeypatch.setattr(library_page, "build", lambda *a, **k: built.append(1))
    ok = NS(sync_from_origin=lambda d: False, rebuild=lambda: None,
            catch_up=lambda: None, ingest=lambda: 0, process_pending=lambda: 0,
            work_pending=lambda: None, run_pending=lambda: None)
    monkeypatch.setattr(delivery, "collect", lambda: [])
    for m in ("research", "learn", "wiki"):
        monkeypatch.setattr(f"ozu.{m}.work_pending", lambda: None)
    import ozu.board
    monkeypatch.setattr(ozu.board, "run_if_due", lambda: None)
    args = (env, ok, ok, ok, ok, ok, ok)
    pipeline._nightly(*args)
    assert built == [1]

    def boom(*a, **k):
        raise RuntimeError("page build broke")
    monkeypatch.setattr(library_page, "build", boom)
    pipeline._nightly(*args)          # does not raise
