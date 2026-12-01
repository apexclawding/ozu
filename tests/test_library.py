"""The library (library.py, docs/library.md): every document sent is a
version of a thread, kept byte for byte with the copies that came back.

Pinned here:
  · thread ids are derived from what the ledger knows, are stable, unique
    across kinds and safe as folder names, under any configured prefix;
  · thread.md is strict YAML written through okf.dump_frontmatter, whatever
    the name; versions number in order, a send is never deduplicated and a
    notebook export can be;
  · a returned copy is filed against its version, once per byte content;
  · a returning name resolves to the exact bytes sent, through the ledger
    and through the files;
  · the back-fill copies (never moves), reports what it could not find and
    why, changes nothing the second time, and `reindex` rebuilds the
    ledger's thread/version columns from the files alone;
  · statuses come from the same rules as the delete list;
  · the wall: a walled name or source never becomes a thread, never shows in
    the read API, and a walled return is counted and nothing else;
  · `delivered` gains its columns in place, rows intact.
"""
import datetime as dt
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from test_pipeline import env  # noqa: F401 — shared fixture

TODAY = dt.date(2026, 9, 11)


def pdf(path: Path, body: str = "") -> Path:
    """A stand-in PDF: the library never parses one, it only keeps bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4\n" + (body or path.stem).encode())
    return path


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()} if root.exists() else {}


def _build(con, bid, status, rev=1):
    from ozu import db
    db.upsert_build(con, build_id=bid, path=f"/x/{bid}.md", topic="t",
                    title="T", status=status, rev=rev, model=None,
                    branch=None, pr=None, pending="", source_note=None,
                    updated="2026-09-01")


def _note(con, note_id, vault):
    from ozu import db
    db.upsert_note(con, note_id=note_id, vault=vault, path=f"/x/{note_id}.md",
                   title="t", topic="t", summary="s", tags=[], created="2026-09-01",
                   body="b", needs_review=False, source_page=None)


# ---------------------------------------------------------------------------
# ids

def test_thread_ids_come_from_the_ledger_facts(env):
    from ozu.library import thread_id
    assert thread_id("morning", "Ozu Morning 2026-09-11") == "edition-2026-09-11-morning"
    assert thread_id("evening", "Ozu Evening 2026-09-11") == "edition-2026-09-11-evening"
    assert thread_id("extra", "Ozu Extra 2026-09-11 0930") == "edition-2026-09-11-extra-0930"
    assert thread_id("build", "Ozu Build r2 - Idea (B-260901-aaaa)",
                     "B-260901-aaaa") == "B-260901-aaaa"
    # the id is read from the name when the row does not carry it
    assert thread_id("build", "Ozu Build r1 - Idea (B-260901-aaaa)") == "B-260901-aaaa"
    assert thread_id("simulate", "Ozu Build r1 - Sim (B-260901-9999)",
                     "B-260901-9999") == "B-260901-9999"
    assert thread_id("result", "Ozu Build B-260801-ffff result",
                     "B-260801-ffff") == "B-260801-ffff-result"
    assert thread_id("research", "Ozu Research 20260823-solar-panels") == \
        "research-20260823-solar-panels"
    assert thread_id("mail", "Ozu Mail 2026-09-07 1634") == "mail-2026-09-07-1634"
    assert thread_id("digest", "Ozu Digest 2026-09-06") == "digest-2026-09-06"
    assert thread_id("notebook", "Garden Plans") == "notebook-garden-plans"


def test_thread_ids_strip_every_configured_prefix(env, monkeypatch):
    import ozu.config as config
    monkeypatch.setenv("OZU_BRAND", "Acme")
    monkeypatch.setenv("OZU_DIGEST_PREFIXES", "acme,old")
    config._config = None
    from ozu.library import thread_id
    assert thread_id("research", "Acme Research 20260823-x") == "research-20260823-x"
    # a name sent under the deployment's older prefix is the same thread
    assert thread_id("research", "OLD Research 20260823-x") == "research-20260823-x"
    assert thread_id("morning", "OLD Morning 2026-09-11") == "edition-2026-09-11-morning"


def test_thread_ids_are_safe_folder_names(env):
    from ozu import library
    weird = library.thread_id("mail", "Ozu Mail ../../etc/passwd: #1 «ok»")
    assert library._SAFE_ID.match(weird) and "/" not in weird and ".." not in weird
    assert library.thread_id("learn", "Ozu Learn") == "learn-untitled"
    with pytest.raises(ValueError):
        library.thread_dir("build", "../escape")


# ---------------------------------------------------------------------------
# versions and the thread file

def test_versions_number_in_order_and_the_file_is_strict_yaml(env, tmp_path):
    from ozu import library, okf
    r1 = library.add_version(pdf(tmp_path / "Ozu Build r1 - Idea (B-260901-aaaa).pdf"),
                             kind="build", build_id="B-260901-aaaa", rev=1,
                             sent_on="2026-09-01")
    r2 = library.add_version(pdf(tmp_path / "Ozu Build r2 - Idea (B-260901-aaaa).pdf"),
                             kind="build", build_id="B-260901-aaaa", rev=2,
                             sent_on="2026-09-02")
    assert (r1.kind, r1.thread, r1.version) == ("build", "B-260901-aaaa", 1)
    assert r2.version == 2
    folder = env.library_dir / "build" / "B-260901-aaaa"
    assert r2.path == folder / "v2.pdf"
    assert (folder / "v1.pdf").read_bytes() == (tmp_path / "Ozu Build r1 - Idea (B-260901-aaaa).pdf").read_bytes()

    text = (folder / "thread.md").read_text()
    assert okf.strict_error(text) is None
    fm, _ = okf.parse_frontmatter(text)
    assert fm["id"] == "B-260901-aaaa" and fm["kind"] == "build"
    assert fm["schema"] == 1 and fm["created"] == "2026-09-01"
    assert fm["title"] == "Ozu Build r2 - Idea (B-260901-aaaa)"
    assert [(v["n"], v["rev"], v["status"], v["origin"]) for v in fm["versions"]] == [
        (1, 1, "superseded", "sent"), (2, 2, "live", "sent")]
    assert fm["versions"][0]["sha256"] == library.sha256_of(folder / "v1.pdf")
    assert fm["returns"] == []


def test_awkward_names_stay_strict_yaml(env, tmp_path):
    from ozu import library, okf
    for name in ('Ozu Mail: "quoted" #tag', "Ozu Mail - [x] {y}: z",
                 "Ozu Mail 2026-09-07"):
        ref = library.add_version(pdf(tmp_path / "f.pdf", name), kind="mail", name=name)
        text = (ref.path.parent / "thread.md").read_text()
        assert okf.strict_error(text) is None, text
        fm, _ = okf.parse_frontmatter(text)
        assert fm["versions"][-1]["name"] == name


def test_a_send_is_never_deduplicated_a_notebook_export_can_be(env, tmp_path):
    from ozu import library
    same = pdf(tmp_path / "Ozu Morning 2026-09-11.pdf")
    a = library.add_version(same, kind="morning")
    b = library.add_version(same, kind="morning")          # sent twice: two copies
    assert (a.version, b.version) == (1, 2)

    export = pdf(tmp_path / "Garden.pdf", "page one")
    v1 = library.add_version(export, kind="notebook", name="Garden", dedupe=True)
    again = library.add_version(export, kind="notebook", name="Garden", dedupe=True)
    assert again == v1                                      # nothing new exported
    pdf(export, "page one, page two")
    v2 = library.add_version(export, kind="notebook", name="Garden", dedupe=True,
                             pages_changed=1)
    assert (v1.thread, v1.version, v2.version) == ("notebook-garden", 1, 2)
    t = library.get_thread("notebook-garden")
    assert t["kind"] == "notebook" and t["versions"][-1]["pages_changed"] == 1
    assert [v["status"] for v in t["versions"]] == ["superseded", "live"]
    # a version is one flat YAML item: a list would be written as a string
    with pytest.raises(TypeError):
        library.add_version(export, kind="notebook", name="Garden", pages=["a"])


def test_unknown_keys_survive_a_rewrite(env, tmp_path):
    """A later agent may add fields; the writer must not drop them."""
    from ozu import library, okf
    ref = library.add_version(pdf(tmp_path / "Ozu Digest 2026-09-06.pdf"), kind="digest")
    path = ref.path.parent / "thread.md"
    path.write_text(path.read_text().replace("versions:", "notes: [n1, n2]\nversions:", 1))
    library.add_version(pdf(tmp_path / "Ozu Digest 2026-09-06.pdf", "v2"), kind="digest")
    fm, _ = okf.parse_frontmatter(path.read_text())
    assert fm["notes"] == ["n1", "n2"] and len(fm["versions"]) == 2


# ---------------------------------------------------------------------------
# returns

def test_a_return_is_filed_against_its_version_once(env, tmp_path):
    from ozu import library
    ref = library.add_version(pdf(tmp_path / "Ozu Evening 2026-09-10.pdf"), kind="evening")
    back = pdf(tmp_path / "raw" / "Ozu Evening 2026-09-10  - Kindle.pdf", "with ink")
    kept = library.file_return(ref.thread, ref.version, back, received_on="2026-09-11",
                               name="Ozu Evening 2026-09-10")
    sha = library.sha256_of(back)
    assert kept == ref.path.parent / "returns" / f"2026-09-11-{sha[:8]}.pdf"
    assert kept.read_bytes() == back.read_bytes()
    assert library.file_return(ref.thread, ref.version, back) == kept   # idempotent
    t = library.get_thread(ref.thread)
    assert [(r["version"], r["received_on"], r["name"]) for r in t["returns"]] == [
        (1, "2026-09-11", "Ozu Evening 2026-09-10")]
    assert library.file_return("edition-1999-01-01-morning", 1, back) is None


def test_a_walled_return_is_counted_never_named_or_kept(env, tmp_path):
    from ozu import library
    ref = library.add_version(pdf(tmp_path / "Ozu Evening 2026-09-10.pdf"), kind="evening")
    back = pdf(tmp_path / "back.pdf", "work ink")
    assert library.file_return(ref.thread, 1, back, is_walled=True) is None
    # ingest meets the same export on every tick: counted once per content
    assert library.file_return(ref.thread, 1, back, is_walled=True) is None
    other = pdf(tmp_path / "back2.pdf", "more work ink")
    assert library.file_return(ref.thread, 1, other, name="Work standup") is None
    t = library.get_thread(ref.thread)
    assert t["returns"] == [] and t["walled_returns"] == 2
    fm = library.read_thread(ref.path.parent)
    assert fm["walled_seen"] == [library.sha256_of(back)[:16],
                                 library.sha256_of(other)[:16]]
    assert not (ref.path.parent / "returns").exists()
    text = (ref.path.parent / "thread.md").read_text()
    assert "standup" not in text.lower() and "work ink" not in text


# ---------------------------------------------------------------------------
# the wall

def test_walled_documents_never_become_threads(env, tmp_path):
    from ozu import db, library
    con = db.connect(env.db_path)
    assert library.add_version(pdf(tmp_path / "Work notebook.pdf"), kind="notebook",
                               name="Work notebook") is None
    _note(con, "20260901-walled", "work")
    assert library.add_version(pdf(tmp_path / "Ozu Research 20260901-walled.pdf"),
                               kind="research", source="20260901-walled", con=con) is None
    assert tree(env.library_dir) == {}


def test_the_read_api_never_serves_a_walled_thread(env, tmp_path):
    from ozu import db, library
    con = db.connect(env.db_path)
    _note(con, "20260902-later-walled", "personal")
    ref = library.add_version(pdf(tmp_path / "Ozu Research 20260902-later-walled.pdf"),
                              kind="research", source="20260902-later-walled", con=con)
    assert library.get_thread(ref.thread, con) is not None
    # the note behind it moved behind the wall after it was filed
    _note(con, "20260902-later-walled", "work")
    assert library.get_thread(ref.thread, con) is None
    assert library.list_threads(con) == []
    # a thread.md written by hand under a walled name is not served either
    folder = env.library_dir / "notebook" / "notebook-x"
    folder.mkdir(parents=True)
    (folder / "thread.md").write_text(
        "---\nschema: 1\nid: notebook-x\nkind: notebook\ntitle: Work plans\n"
        "versions:\n  - n: 1\n    name: Work plans\n---\n")
    assert library.get_thread("notebook-x") is None
    assert library.list_threads() == []
    assert library.get_thread("../notebook/notebook-x") is None
    assert library.resolve(con, "Work plans") is None


# ---------------------------------------------------------------------------
# resolving a returning name to the exact bytes sent

def test_a_returning_name_resolves_to_the_exact_bytes_sent(env, tmp_path):
    from ozu import db, delivery, library, send_kindle
    con = db.connect(env.db_path)
    send_kindle_sent = []
    orig = send_kindle.send_pdf
    send_kindle.send_pdf = lambda p: send_kindle_sent.append(p) or True
    try:
        first = pdf(tmp_path / "Ozu Morning 2026-09-11.pdf", "first render")
        delivery.send(first, "morning", sent_on="2026-09-11", con=con)
        sent_bytes = first.read_bytes()
        pdf(first, "re-rendered after sending")          # the folder copy moved on
        ref = library.resolve(con, "Ozu Morning 2026-09-11  - Kindle (1)")
    finally:
        send_kindle.send_pdf = orig
    assert (ref.thread, ref.version) == ("edition-2026-09-11-morning", 1)
    assert ref.path.read_bytes() == sent_bytes
    # without the ledger pointer, the files answer; case is forgiven
    con.execute("UPDATE delivered SET thread=NULL, version=NULL")
    assert library.resolve(con, "ozu morning 2026-09-11") == ref
    assert library.resolve(None, "Ozu Morning 2026-09-11") == ref
    assert library.resolve(con, "Ozu Morning 1999-01-01") is None


# ---------------------------------------------------------------------------
# the back-fill

def _old_world(env, tmp_path, monkeypatch):
    """Documents sent before the library existed: ledger rows, and the PDFs
    in the folders the pipeline wrote them to — one in a legacy folder only
    OZU_LIBRARY_SOURCES names, one lost."""
    import ozu.config as config
    legacy = tmp_path / "legacy-sent"
    monkeypatch.setenv("OZU_LIBRARY_SOURCES", str(legacy))
    config._config = None
    from ozu import config as c, db, edition
    cfg = c.get_config()
    con = db.connect(cfg.db_path)
    edition.ensure_ledgers(con)
    _build(con, "B-260901-aaaa", "revised", rev=2)
    rows = [
        (cfg.builds_dir, "Ozu Build r1 - Idea (B-260901-aaaa)", "build", "2026-09-01", 1),
        (cfg.builds_dir, "Ozu Build r2 - Idea (B-260901-aaaa)", "build", "2026-09-02", 2),
        (cfg.editions_dir, "Ozu Morning 2026-09-10", "morning", "2026-09-10", None),
        (cfg.research_dir, "Ozu Research 20260905-kept", "research", "2026-09-05", None),
        (legacy, "Ozu Weekly 2026-09-08", "weekly", "2026-09-08", None),
        (None, "Ozu Mail 2026-09-07 1634", "mail", "2026-09-07", None),
    ]
    for folder, name, kind, sent_on, rev in rows:
        if folder is not None:
            pdf(folder / f"{name}.pdf")
        edition.record(con, name, kind, sent_on=sent_on, rev=rev,
                       build_id="B-260901-aaaa" if rev else None)
    return cfg, con, legacy


def test_backfill_copies_reports_and_is_idempotent(env, tmp_path, monkeypatch):
    from ozu import library
    cfg, con, legacy = _old_world(env, tmp_path, monkeypatch)
    sources_before = {d: tree(d) for d in cfg.library_sources}

    dry = library.backfill(con, dry_run=True)
    assert tree(cfg.library_dir) == {}, "a dry run writes nothing"
    report = library.backfill(con)
    assert dry == report
    assert (report["rows"], report["resolved"], report["already"]) == (6, 5, 0)
    assert report["missing"] == {library.MISSING_NO_FILE: ["Ozu Mail 2026-09-07 1634"]}

    t = library.get_thread("B-260901-aaaa", con, today=TODAY)
    assert [(v["n"], v["name"], v["origin"], v["status"]) for v in t["versions"]] == [
        (1, "Ozu Build r1 - Idea (B-260901-aaaa)", "backfill", "superseded"),
        (2, "Ozu Build r2 - Idea (B-260901-aaaa)", "backfill", "live")]
    assert library.get_thread("weekly-2026-09-08")["versions"][0]["sent_on"] == "2026-09-08"
    rows = {r["name"]: (r["thread"], r["version"])
            for r in con.execute("SELECT name, thread, version FROM delivered")}
    assert rows["Ozu Morning 2026-09-10"] == ("edition-2026-09-10-morning", 1)
    assert rows["Ozu Mail 2026-09-07 1634"] == (None, None)

    # copied, never moved: every source folder is exactly as it was
    assert {d: tree(d) for d in cfg.library_sources} == sources_before

    # twice changes nothing
    library_before = tree(cfg.library_dir)
    again = library.backfill(con)
    assert (again["resolved"], again["already"]) == (0, 5)
    assert again["missing"] == report["missing"]
    assert tree(cfg.library_dir) == library_before


def test_reindex_rebuilds_the_ledger_columns_from_the_files(env, tmp_path, monkeypatch):
    from ozu import library
    _, con, _ = _old_world(env, tmp_path, monkeypatch)
    library.backfill(con)
    def cols():
        return sorted(tuple(r) for r in con.execute(
            "SELECT name, thread, version FROM delivered"))
    before = cols()
    con.execute("UPDATE delivered SET thread=NULL, version=NULL")
    con.execute("UPDATE delivered SET thread='bogus', version=9 WHERE name LIKE '%Mail%'")
    assert library.reindex(con) == 6
    assert cols() == before
    assert library.reindex(con) == 0


def test_an_old_thread_keeps_delivery_order_when_it_grows(env, tmp_path, monkeypatch):
    """r1 went out before the library existed and nothing back-filled it
    yet; r2 goes out through the door. r1 must still be v1."""
    from ozu import delivery, library, send_kindle
    cfg, con, _ = _old_world(env, tmp_path, monkeypatch)
    monkeypatch.setattr(send_kindle, "send_pdf", lambda p: True)
    r3 = pdf(cfg.builds_dir / "Ozu Build r3 - Idea (B-260901-aaaa).pdf")
    receipt = delivery.send(r3, "build", build_id="B-260901-aaaa", rev=3, con=con)
    assert (receipt.thread, receipt.version) == ("B-260901-aaaa", 3)
    t = library.get_thread("B-260901-aaaa")
    assert [(v["n"], v.get("rev"), v["origin"]) for v in t["versions"]] == [
        (1, 1, "backfill"), (2, 2, "backfill"), (3, 3, "sent")]
    assert con.execute("SELECT version FROM delivered WHERE name=?",
                       ("Ozu Build r1 - Idea (B-260901-aaaa)",)).fetchone()[0] == 1


# ---------------------------------------------------------------------------
# status, from the delete list's own rules

def test_statuses_follow_the_delete_list_rules(env, tmp_path, monkeypatch):
    from ozu import db, delivery, library, send_kindle
    monkeypatch.setattr(send_kindle, "send_pdf", lambda p: True)
    con = db.connect(env.db_path)
    _build(con, "B-260901-bbbb", "proposed")
    for name, kind, kw in (
            ("Ozu Build r1 - Done (B-260901-bbbb)", "build",
             {"build_id": "B-260901-bbbb", "rev": 1}),
            ("Ozu Research 20260801-old", "research", {}),
            ("Ozu Morning 2026-09-10", "morning", {}),
            ("Ozu Evening 2026-09-10", "evening", {})):
        delivery.send(pdf(tmp_path / f"{name}.pdf"), kind, con=con,
                      sent_on="2026-08-01" if kind == "research" else "2026-09-10", **kw)
    stored = {t["id"]: t["status"] for t in library.list_threads()}
    assert stored == {"B-260901-bbbb": "live", "research-20260801-old": "finished",
                      "edition-2026-09-10-morning": "superseded",
                      "edition-2026-09-10-evening": "live"}

    _build(con, "B-260901-bbbb", "done")                     # executed since
    folder = env.library_dir / "build" / "B-260901-bbbb"
    assert library.read_thread(folder)["status"] == "live"   # the file's snapshot
    assert library.get_thread("B-260901-bbbb", con)["status"] == "finished"
    assert library.refresh_status(con, dt.date.today()) == 1
    assert library.read_thread(folder)["status"] == "finished"
    assert library.refresh_status(con, dt.date.today()) == 0

    # the delete list and the statuses are one decision
    dead = {d["name"] for d in library.dead_documents(con, dt.date.today())}
    for name, v in library.status(con, dt.date.today()).items():
        assert (name in dead) == (v["status"] != "live")


def test_list_threads_newest_first_and_by_kind(env, tmp_path):
    from ozu import library
    for name, kind, day in (("Ozu Morning 2026-09-10", "morning", "2026-09-10"),
                            ("Ozu Research 20260901-x", "research", "2026-09-12"),
                            ("Ozu Evening 2026-09-11", "evening", "2026-09-11")):
        library.add_version(pdf(tmp_path / f"{name}.pdf"), kind=kind, sent_on=day)
    assert [t["id"] for t in library.list_threads()] == [
        "research-20260901-x", "edition-2026-09-11-evening", "edition-2026-09-10-morning"]
    assert [t["id"] for t in library.list_threads(kind="edition")] == [
        "edition-2026-09-11-evening", "edition-2026-09-10-morning"]
    one = library.list_threads()[0]
    assert set(one) == {"id", "kind", "title", "status", "updated", "versions",
                        "returns", "names", "cover"}
    assert library.get_thread("nope") is None


# ---------------------------------------------------------------------------
# the ledger migrates in place

def test_delivered_gains_its_columns_in_place(env):
    from ozu import db
    env.db_path.parent.mkdir(parents=True, exist_ok=True)
    old = sqlite3.connect(env.db_path)
    old.execute("CREATE TABLE delivered (name TEXT PRIMARY KEY, kind TEXT NOT NULL,"
                " sent_on TEXT NOT NULL, build_id TEXT, rev INTEGER, dead_on TEXT,"
                " reason TEXT)")
    old.execute("INSERT INTO delivered VALUES ('Ozu Morning 2026-09-10', 'morning',"
                " '2026-09-10', NULL, NULL, '2026-09-11', NULL)")
    old.commit()
    old.close()
    con = db.connect(env.db_path)
    row = con.execute("SELECT * FROM delivered").fetchone()
    assert (row["name"], row["dead_on"], row["thread"], row["version"]) == (
        "Ozu Morning 2026-09-10", "2026-09-11", None, None)


def test_the_library_lives_where_the_config_says(env, tmp_path, monkeypatch):
    import ozu.config as config
    assert env.library_dir == env.home / "library"
    monkeypatch.setenv("OZU_LIBRARY_DIR", str(tmp_path / "elsewhere"))
    config._config = None
    from ozu import library
    ref = library.add_version(pdf(tmp_path / "Ozu Digest 2026-09-06.pdf"), kind="digest")
    assert ref.path.is_relative_to(tmp_path / "elsewhere")
    assert config.get_config().library_sources[:6] == config.get_config().sent_dirs


def test_backfill_counts_a_walled_name_and_never_prints_it(env, capsys):
    """The CLI prints every name it could not file, so a person can find the
    file; a walled name is counted and nothing else (invariant 2)."""
    from ozu import db, edition, pipeline
    con = db.connect(env.db_path)
    edition.ensure_ledgers(con)
    edition.record(con, "Work plan 2026-09-07", "mail", sent_on="2026-09-07")
    edition.record(con, "Ozu Mail 2026-09-08 0700", "mail", sent_on="2026-09-08")
    pipeline._library(env, ["backfill"])
    out = capsys.readouterr().out
    assert "missing, walled: never filed: 1" in out
    assert "Work plan" not in out
    assert "    Ozu Mail 2026-09-08 0700" in out       # an ordinary miss is named


# ---------------------------------------------------------------------------
# reading cost: the caches follow the files and never the wall

def test_the_name_index_is_kept_and_follows_the_files(env, tmp_path):
    from ozu import library
    a = library.add_version(pdf(tmp_path / "Ozu Morning 2026-09-10.pdf"),
                            kind="morning", sent_on="2026-09-10")
    first = library._names()
    assert library._names() == first and library._names() is not library._names()
    library.add_version(pdf(tmp_path / "Ozu Evening 2026-09-10.pdf"),
                        kind="evening", sent_on="2026-09-10")
    assert set(library._names()) == {"Ozu Morning 2026-09-10", "Ozu Evening 2026-09-10"}
    shutil.rmtree(library.find_thread(a.thread))
    assert set(library._names()) == {"Ozu Evening 2026-09-10"}


def test_a_thread_walled_after_the_caches_were_built_disappears(env, tmp_path):
    from ozu import db, library
    con = db.connect(env.db_path)
    db.upsert_note(con, note_id="n1", vault="personal", path="/x", title="t", topic="t",
                   summary="s", tags=[], created="2026-09-01", body="b",
                   needs_review=False, source_page=None)
    library.add_version(pdf(tmp_path / "Ozu Research 20260901-x.pdf"), kind="research",
                        name="Ozu Research 20260901-x", sent_on="2026-09-01",
                        source="n1", con=con)
    assert [t["id"] for t in library.list_threads(con)] == ["research-20260901-x"]
    assert library.get_thread("research-20260901-x", con) is not None
    library._names()                                   # every cache is warm
    db.upsert_note(con, note_id="n1", vault="work", path="/x", title="t", topic="t",
                   summary="s", tags=[], created="2026-09-01", body="b",
                   needs_review=False, source_page=None)
    assert library.list_threads(con) == []
    assert library.get_thread("research-20260901-x", con) is None
