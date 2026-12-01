"""One door for paper (delivery.py).

Pinned here:
  · `send_kindle.send_pdf` is called from delivery.py and nowhere else;
  · nothing is recorded for a document the transport refused, and once it
    is accepted the library copy and the `delivered` row both exist and
    point at each other;
  · a library failure never costs the ledger row;
  · `retire` on the Kindle returns False — it never claims a deletion;
  · `collect` returns what the pull brought in, and nothing it already had;
  · every sender (editions, Build proposals, simulations, research briefs)
    goes through the door and lands in its thread.

**Downstream forks.** A fork that still has a module calling `send_pdf`
directly while it reroutes it lists that module's file name, one per line,
in `tests/send_pdf_callers.txt` (absent upstream). The test then allows it,
and only it.
"""
import ast
import datetime as dt
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(Path(__file__).parent / "fixtures"))

from test_pipeline import env, make_pdf  # noqa: F401 — shared fixture
from test_builds import make_build, sent, runs  # noqa: F401

ALLOWED = {"delivery.py"}
LOCAL_ALLOWLIST = Path(__file__).parent / "send_pdf_callers.txt"


def _allowed() -> set[str]:
    extra = set()
    if LOCAL_ALLOWLIST.is_file():
        extra = {line.split("#", 1)[0].strip()
                 for line in LOCAL_ALLOWLIST.read_text().splitlines()} - {""}
    return ALLOWED | extra


def _callers() -> set[str]:
    """Every module under src/ozu that calls or imports `send_pdf`."""
    out = set()
    for path in sorted((SRC / "ozu").glob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            called = isinstance(node, ast.Call) and (
                isinstance(node.func, ast.Attribute) and node.func.attr == "send_pdf"
                or isinstance(node.func, ast.Name) and node.func.id == "send_pdf")
            imported = isinstance(node, ast.ImportFrom) and any(
                a.name == "send_pdf" for a in node.names)
            referenced = (isinstance(node, ast.Attribute) and node.attr == "send_pdf"
                          and path.name != "send_kindle.py")
            if called or imported or referenced:
                out.add(path.name)
    return out


def test_send_pdf_is_called_only_through_the_door():
    callers = _callers()
    assert "delivery.py" in callers, "the scan must see the one real caller"
    assert callers <= _allowed(), (
        f"send_kindle.send_pdf used outside delivery.py: "
        f"{sorted(callers - _allowed())} — send through delivery.send()")


def test_the_scan_catches_every_way_of_reaching_it(tmp_path, monkeypatch):
    """The scan is only worth something if it would fail: a module that
    imports the function, or holds it without calling it, counts too."""
    fake = tmp_path / "ozu"
    fake.mkdir()
    (fake / "a.py").write_text("from .send_kindle import send_pdf\n")
    (fake / "b.py").write_text("from . import send_kindle\nf = send_kindle.send_pdf\n")
    (fake / "c.py").write_text("x = 1\n")
    monkeypatch.setattr(sys.modules[__name__], "SRC", tmp_path)
    assert _callers() == {"a.py", "b.py"}


# ---------------------------------------------------------------------------
# the door

def test_a_refused_document_records_nothing(env, tmp_path):
    from ozu import db, delivery
    pdf = tmp_path / "Ozu Research 20260901-x.pdf"
    make_pdf(pdf, ["brief"])
    receipt = delivery.send(pdf, "research")       # not configured in tests
    assert not receipt and receipt.thread is None
    assert db.connect(env.db_path).execute(
        "SELECT COUNT(*) FROM delivered").fetchone()[0] == 0
    assert not env.library_dir.exists()


def test_an_accepted_document_is_kept_and_ledgered(env, tmp_path, monkeypatch):
    from ozu import db, delivery, library, send_kindle
    monkeypatch.setattr(send_kindle, "send_pdf", lambda p: True)
    pdf = tmp_path / "Ozu Research 20260901-x.pdf"
    make_pdf(pdf, ["brief"])
    receipt = delivery.send(pdf, "research", source="20260901-x", sent_on="2026-09-01")
    assert receipt and receipt.transport == "kindle"
    assert (receipt.name, receipt.thread, receipt.version) == (
        "Ozu Research 20260901-x", "research-20260901-x", 1)
    assert receipt.stored.read_bytes() == pdf.read_bytes()
    row = db.connect(env.db_path).execute("SELECT * FROM delivered").fetchone()
    assert (row["kind"], row["sent_on"], row["thread"], row["version"]) == (
        "research", "2026-09-01", "research-20260901-x", 1)
    assert library.get_thread("research-20260901-x")["source"] == "20260901-x"


def test_a_library_failure_never_costs_the_ledger_row(env, tmp_path, monkeypatch):
    from ozu import db, delivery, library, send_kindle
    monkeypatch.setattr(send_kindle, "send_pdf", lambda p: True)
    monkeypatch.setattr(library, "add_version",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    pdf = tmp_path / "Ozu Morning 2026-09-11.pdf"
    make_pdf(pdf, ["m"])
    receipt = delivery.send(pdf, "morning")
    assert receipt and receipt.thread is None
    row = db.connect(env.db_path).execute("SELECT * FROM delivered").fetchone()
    assert row["name"] == "Ozu Morning 2026-09-11" and row["thread"] is None


def test_the_kindle_never_claims_to_retire_anything(env, tmp_path, monkeypatch):
    from ozu import delivery
    assert delivery.retire("edition-2026-09-10-morning") is False
    assert delivery.transport().retire("B-260901-aaaa") is False


def test_another_transport_can_be_used_and_put_back(env, tmp_path):
    from ozu import delivery

    class Shelf:
        name = "shelf"
        def __init__(self): self.got = []
        def send(self, pdf): self.got.append(pdf); return True
        def collect(self): return []
        def retire(self, thread): return False

    shelf = Shelf()
    previous = delivery.use(shelf)
    try:
        pdf = tmp_path / "Ozu Digest 2026-09-06.pdf"
        make_pdf(pdf, ["d"])
        receipt = delivery.send(pdf, "digest")
        assert receipt.transport == "shelf" and shelf.got == [pdf]
    finally:
        delivery.use(previous)
    assert delivery.transport() is previous


def test_collect_returns_what_the_pull_brought(env, monkeypatch):
    from ozu import delivery, ingest
    old = env.raw_dir / "Inbox" / "Inbox  - Kindle.pdf"
    make_pdf(old, ["old"])

    def fake_pull():
        make_pdf(env.raw_dir / "Ozu Evening 2026-09-10  - Kindle.pdf", ["back"])
    monkeypatch.setattr(ingest, "pull", fake_pull)
    assert delivery.collect() == [env.raw_dir / "Ozu Evening 2026-09-10  - Kindle.pdf"]
    monkeypatch.setattr(ingest, "pull", lambda: None)
    assert delivery.collect() == []


def test_a_file_the_snapshot_cannot_stat_never_stops_the_pull(env, monkeypatch):
    """`ozu tick` used to call `ingest.pull()` directly. The door stats raw/
    before and after it; a dangling link (or a file removed mid-walk) made
    that stat raise before the pull ran, on every tick, for good."""
    from ozu import delivery, ingest
    env.raw_dir.mkdir(parents=True, exist_ok=True)
    (env.raw_dir / "gone  - Kindle.pdf").symlink_to(env.raw_dir / "nowhere.pdf")
    pulled = []

    def fake_pull():
        pulled.append(1)
        make_pdf(env.raw_dir / "Ozu Evening 2026-09-10  - Kindle.pdf", ["back"])
    monkeypatch.setattr(ingest, "pull", fake_pull)
    assert delivery.collect() == [env.raw_dir / "Ozu Evening 2026-09-10  - Kindle.pdf"]
    assert pulled == [1]


# ---------------------------------------------------------------------------
# every sender goes through it

def test_an_edition_lands_in_its_thread(env, monkeypatch):
    from ozu import db, edition, library, send_kindle
    from test_edition import seed_receipt
    monkeypatch.setattr(send_kindle, "send_pdf", lambda p: True)
    seed_receipt(env, monkeypatch)
    friday = dt.date(2026, 9, 11)
    assert edition.send("evening", friday) is True
    row = db.connect(env.db_path).execute("SELECT * FROM delivered").fetchone()
    assert (row["thread"], row["version"]) == ("edition-2026-09-11-evening", 1)
    t = library.get_thread("edition-2026-09-11-evening")
    assert t["kind"] == "edition" and t["versions"][0]["sent_on"] == "2026-09-11"
    assert Path(t["versions"][0]["file"]).read_bytes() == \
        (env.editions_dir / "Ozu Evening 2026-09-11.pdf").read_bytes()


def test_a_build_proposal_lands_in_its_thread(env, monkeypatch, sent, runs, tmp_path):
    from ozu import library
    bid, _ = make_build(env, monkeypatch, sent, runs, tmp_path)
    t = library.get_thread(bid)
    assert t and t["kind"] == "build" and t["source"] == bid
    assert [(v["n"], v["rev"], v["name"]) for v in t["versions"]] == [
        (1, 1, sent[-1].stem)]


def test_a_simulated_proposal_lands_in_its_thread(env, monkeypatch, sent):
    from ozu import builds, db, library
    con = db.connect(env.db_path)
    db.upsert_note(con, note_id="20260901-idea", vault="personal",
                   path=str(env.vault_dir / "20260901-idea.md"), title="Idea",
                   topic="ideas", summary="s", tags=[], created="2026-09-01",
                   body="b", needs_review=False, source_page=None)
    (env.vault_dir).mkdir(parents=True, exist_ok=True)
    (env.vault_dir / "20260901-idea.md").write_text("---\ntitle: Idea\n---\nbody\n")
    pdf = builds.simulate("20260901-idea")
    row = db.connect(env.db_path).execute(
        "SELECT * FROM delivered WHERE name=?", (pdf.stem,)).fetchone()
    assert row["kind"] == "simulate"
    t = library.get_thread(row["thread"])
    assert t["kind"] == "simulate" and t["versions"][0]["name"] == pdf.stem
