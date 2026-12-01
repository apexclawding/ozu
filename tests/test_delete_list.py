"""The delete list, pinned byte for byte.

`ozu edition delete-list` prints what is finished with on the device. The
rules behind it (edition.py's docstring) are about to move into one place,
and a move must not change a single character of what is printed, nor which
documents an edition names or counts. So this builds a ledger that exercises
every rule and compares the output with a literal written down before the
move:

  · a Build revision superseded by a later one; a done Build; a dropped one
    (every revision); an `error` Build kept (its page re-arms it); a live
    proposal kept;
  · an edition superseded by any newer one, a re-sent edition taking a new
    place in delivery order, an Extra as the newest;
  · a research brief past thirty days, one exactly on the boundary, one kept;
  · every kind that no longer exists as its own document (mail, digest, a
    Build result, a simulated proposal, and an unknown kind).
"""
import datetime as dt
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from test_pipeline import env  # noqa: F401 — shared fixture

TODAY = dt.date(2026, 9, 11)


def _build(con, bid, status, rev=1):
    from ozu import db
    db.upsert_build(con, build_id=bid, path=f"/x/{bid}.md", topic="t",
                    title="T", status=status, rev=rev, model=None,
                    branch=None, pr=None, pending="", source_note=None,
                    updated="2026-09-01")


def ledger(env, monkeypatch, tmp_path):
    """Every rule, in delivery order. HOME is the tmp dir so the digest
    reason prints the folder as `~/…` on every machine."""
    monkeypatch.setenv("HOME", str(tmp_path))
    from ozu import db, edition
    con = db.connect(env.db_path)
    edition.ensure_ledgers(con)
    rec = edition.record
    _build(con, "B-260901-aaaa", "revised", rev=2)
    _build(con, "B-260901-bbbb", "done")
    _build(con, "B-260901-cccc", "error")
    _build(con, "B-260901-dddd", "dropped", rev=2)
    _build(con, "B-260901-eeee", "proposed")
    rec(con, "Ozu Mail 2026-09-07 1634", "mail", sent_on="2026-09-07")
    rec(con, "Ozu Digest 2026-09-06", "digest", sent_on="2026-09-06")
    rec(con, "Ozu Build B-260801-ffff result", "result",
        build_id="B-260801-ffff", sent_on="2026-08-20")
    rec(con, "Ozu Build r1 - Idea (B-260901-aaaa)", "build",
        build_id="B-260901-aaaa", rev=1, sent_on="2026-09-01")
    rec(con, "Ozu Build r2 - Idea (B-260901-aaaa)", "build",
        build_id="B-260901-aaaa", rev=2, sent_on="2026-09-02")
    rec(con, "Ozu Build r1 - Done (B-260901-bbbb)", "build",
        build_id="B-260901-bbbb", rev=1, sent_on="2026-09-01")
    rec(con, "Ozu Build r1 - Broken (B-260901-cccc)", "build",
        build_id="B-260901-cccc", rev=1, sent_on="2026-09-01")
    rec(con, "Ozu Build r1 - Gone (B-260901-dddd)", "build",
        build_id="B-260901-dddd", rev=1, sent_on="2026-09-03")
    rec(con, "Ozu Build r2 - Gone (B-260901-dddd)", "build",
        build_id="B-260901-dddd", rev=2, sent_on="2026-09-04")
    rec(con, "Ozu Build r1 - Fresh (B-260901-eeee)", "build",
        build_id="B-260901-eeee", rev=1, sent_on="2026-09-10")
    rec(con, "Ozu Build r1 - Sim (B-260901-9999)", "simulate",
        build_id="B-260901-9999", sent_on="2026-09-09")
    rec(con, "Ozu Research 20260810-old", "research", sent_on="2026-08-10")
    rec(con, "Ozu Research 20260812-edge", "research", sent_on="2026-08-12")
    rec(con, "Ozu Research 20260813-kept", "research", sent_on="2026-08-13")
    rec(con, "Ozu Learn 2026-09-05", "learn", sent_on="2026-09-05")
    rec(con, "Ozu Morning 2026-09-10", "morning", sent_on="2026-09-10")
    rec(con, "Ozu Evening 2026-09-10", "evening", sent_on="2026-09-10")
    rec(con, "Ozu Morning 2026-09-11", "morning", sent_on="2026-09-11")
    rec(con, "Ozu Extra 2026-09-11 0930", "extra", sent_on="2026-09-11")
    # re-sent: INSERT OR REPLACE moves it to the end of delivery order, so
    # it is the newest edition and the Extra above becomes the earlier one
    rec(con, "Ozu Evening 2026-09-10", "evening", sent_on="2026-09-10")
    return con


EXPECTED = """\
Ozu Build r1 - Done (B-260901-bbbb)
    built — the result is in the edition that reported it
Ozu Build r1 - Gone (B-260901-dddd)
    dropped — nothing was executed
Ozu Build r1 - Idea (B-260901-aaaa)
    superseded by r2
Ozu Build r2 - Gone (B-260901-dddd)
    dropped — nothing was executed
Ozu Digest 2026-09-06
    an old digest — the Markdown is in ~/ozu/digests
Ozu Extra 2026-09-11 0930
    an earlier edition — its ink, if any, has been read
Ozu Learn 2026-09-05
    no longer needed on the device
Ozu Mail 2026-09-07 1634
    an old Ozu Mail — everything on it is in the vault
Ozu Morning 2026-09-10
    an earlier edition — its ink, if any, has been read
Ozu Morning 2026-09-11
    an earlier edition — its ink, if any, has been read
Ozu Research 20260810-old
    a brief older than 30 days — still in the vault and over MCP
Ozu Research 20260812-edge
    a brief older than 30 days — still in the vault and over MCP
Ozu Build B-260801-ffff result
    the Build is done — its report is in the Build note
Ozu Build r1 - Sim (B-260901-9999)
    a simulated proposal — nothing behind it"""


def test_the_delete_list_is_byte_identical(env, monkeypatch, tmp_path):
    from ozu import edition
    con = ledger(env, monkeypatch, tmp_path)
    assert edition.delete_list(con, TODAY) == EXPECTED


def test_named_for_a_week_then_counted_in_the_same_order(env, monkeypatch, tmp_path):
    """`gather_dead` feeds an edition: which names it prints, and in which
    order `new_names` reaches `mark_dead`, must survive the move too."""
    from ozu import edition
    con = ledger(env, monkeypatch, tmp_path)
    first = edition.gather_dead(con, TODAY)
    assert [d["name"] for d in first["recent"]] == EXPECTED.splitlines()[::2]
    assert first["new_names"] == [
        "Ozu Mail 2026-09-07 1634", "Ozu Digest 2026-09-06",
        "Ozu Build B-260801-ffff result",
        "Ozu Build r1 - Idea (B-260901-aaaa)",
        "Ozu Build r1 - Done (B-260901-bbbb)",
        "Ozu Build r1 - Gone (B-260901-dddd)",
        "Ozu Build r2 - Gone (B-260901-dddd)",
        "Ozu Build r1 - Sim (B-260901-9999)",
        "Ozu Research 20260810-old", "Ozu Research 20260812-edge",
        "Ozu Learn 2026-09-05", "Ozu Morning 2026-09-10",
        "Ozu Morning 2026-09-11", "Ozu Extra 2026-09-11 0930"]
    assert first["older"] == 0
    edition.mark_dead(con, first["new_names"][:3], TODAY - dt.timedelta(days=10))
    later = edition.gather_dead(con, TODAY)
    assert later["older"] == 3
    assert len(later["recent"]) == 11
    assert later["new_names"] == first["new_names"][3:]


def test_nothing_finished_says_so(env, monkeypatch, tmp_path):
    from ozu import db, edition
    con = db.connect(env.db_path)
    edition.ensure_ledgers(con)
    edition.record(con, "Ozu Morning 2026-09-11", "morning", sent_on="2026-09-11")
    assert edition.delete_list(con, TODAY) == "Nothing on the Scribe is finished with."
