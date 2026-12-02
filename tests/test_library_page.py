"""The library page (library_page.py, docs/library.md): a static site built
from the library's read API and the db.

Pinned here:
  · the site is plain files: no script, nothing fetched from elsewhere, every
    file name derived from a validated thread id, every document text escaped;
  · a returned copy shows only the pages that carry fresh ink, with the
    overlay computed by `ink._fresh`, and what the ink did is read from exact
    links (page hash → pages row → notes → actions) and nothing else;
  · a notebook thread says which pages each export added or changed;
  · the wall: a walled thread, a page whose note is walled, and a thread that
    moved behind the wall since it was built appear in no file, name or image;
  · a rebuild with nothing new writes nothing, and the incremental hook
    rebuilds the threads asked for plus the index and the sweep;
  · the sweep page is the delete list, read-only.
"""
import datetime as dt
import re
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from test_pipeline import env  # noqa: F401 — shared fixture

TODAY = dt.date(2026, 9, 12)


@pytest.fixture
def lib(env, tmp_path):
    import render_library_sample as sample
    from ozu import db
    con = db.connect(env.db_path)
    facts = sample.populate(env, con, tmp_path)
    return env, con, facts, tmp_path / "site"


def texts(site: Path) -> dict[str, str]:
    return {p.relative_to(site).as_posix(): p.read_text(errors="ignore")
            for p in site.rglob("*") if p.is_file() and p.suffix in
            (".html", ".css", ".json")}


def snapshot(site: Path) -> dict[str, tuple]:
    return {p.relative_to(site).as_posix(): (p.stat().st_mtime_ns, p.stat().st_ino)
            for p in site.rglob("*") if p.is_file()}


def test_the_site_is_plain_files_with_nothing_fetched(lib):
    from ozu import library_page
    env, con, facts, site = lib
    rep = library_page.build(site, con, today=TODAY)
    assert rep.threads == 7
    pages = texts(site)
    assert {"index.html", "sweep.html", "style.css"} <= set(pages)
    for name, text in pages.items():
        if name.endswith((".html", ".css")):
            assert "<script" not in text.lower(), name
            assert not re.search(r"(?:src|href|url\()\s*=?\s*[\"']?(?:https?:)?//", text), name
            assert "@import" not in text
    index = pages["index.html"]
    for title in ("Ozu Morning 2026-09-11", "Garden Plans", "Ozu Research 20260705-solar-panels"):
        assert title in index
    assert index.index("Ozu Morning 2026-09-11") < index.index("Ozu Morning 2026-09-09")
    assert "prefers-color-scheme: dark" in pages["style.css"]


def test_a_return_shows_only_pages_with_ink_and_what_the_ink_did(lib, monkeypatch):
    from ozu import ink, library_page
    env, con, facts, site = lib
    calls = []
    real = ink._fresh
    monkeypatch.setattr(ink, "_fresh", lambda A, B: (calls.append(1), real(A, B))[1])
    library_page.build(site, con, today=TODAY)
    assert calls, "the overlay must come from ink._fresh"
    page = (site / "t" / f"{facts['morning']}.html").read_text()
    assert "2 pages of 3 carry fresh ink" in page      # page 2's note is walled
    assert ">p1<" in page and ">p3<" in page and ">p2<" not in page
    assert "20260910-hose" in page and "Garden hose, order two" in page
    assert "2 open actions" in page
    assert "20260910-wall" not in page and "Employer" not in page
    imgs = re.findall(r'src="\.\./(img/ov-[^"]+)"', page)
    assert len(imgs) == 2 and all((site / i).is_file() for i in imgs)
    # the returned copy and the sent copy are both linked, and are in the site
    for href in re.findall(r'href="\.\./(files/[^"]+)"', page):
        assert (site / href).is_file()
    # a Build thread shows its revisions newest first and the paper's lines
    b = (site / "t" / f"{facts['build']}.html").read_text()
    assert b.index("revision 2") < b.index("revision 1")
    assert "r1 revised: the answers beside it were read" in b


def test_a_notebook_says_which_pages_each_export_added_or_changed(lib):
    from ozu import library_page
    env, con, facts, site = lib
    library_page.build(site, con, today=TODAY)
    page = (site / "t" / f"{facts['notebook']}.html").read_text()
    # exports: [1,2] -> [1,3,4] -> [1,3,5]
    assert page.index("v3") < page.index("v2") < page.index("v1")
    assert "2 new (p1–2)" in page
    assert "1 changed (p2)" in page and "1 new (p3)" in page
    assert "1 changed (p3)" in page


def test_the_wall_leaves_no_file_name_or_mention(lib):
    from ozu import library_page
    env, con, facts, site = lib
    library_page.build(site, con, today=TODAY)
    for name, text in texts(site).items():
        assert "hidden-topic" not in text and "Employer" not in text, name
        assert "20260801-secret" not in text, name
    assert not any("hidden" in p.as_posix() or "secret" in p.as_posix()
                   for p in site.rglob("*"))
    # a thread built while visible disappears once its note is walled
    # (the file moves vaults: its old row goes, as a rebuild would drop it)
    from ozu import db
    page_id = con.execute("SELECT source_page FROM notes WHERE id='20260910-hose'"
                          ).fetchone()[0]
    con.execute("DELETE FROM notes WHERE id='20260910-hose'")
    db.upsert_note(con, note_id="20260910-hose", vault="work", path="/x", title="t",
                   topic="t", summary="s", tags=[], created="2026-09-10", body="b",
                   needs_review=False, source_page=page_id)
    library_page.build(site, con, today=TODAY)
    page = (site / "t" / f"{facts['morning']}.html").read_text()
    assert "1 page of 3 carries fresh ink" in page and ">p1<" not in page
    assert "20260910-hose" not in page
    from ozu import library
    sha = library.get_thread(facts["morning"], con)["returns"][0]["sha256"][:16]
    assert [p.name for p in (site / "img").iterdir() if p.name.startswith(f"ov-{sha}")
            and "-p1-" in p.name] == []


def test_a_thread_that_moves_behind_the_wall_is_removed(lib):
    from ozu import db, library_page
    env, con, facts, site = lib
    # un-wall the note, build, wall it again: the build removes what it made.
    # A note moves by its file moving vaults, so its old row goes first, as
    # a rebuild would drop it.
    con.execute("DELETE FROM notes WHERE id='20260801-secret'")
    db.upsert_note(con, note_id="20260801-secret", vault="personal", path="/x",
                   title="t", topic="t", summary="s", tags=[], created="2026-08-01",
                   body="b", needs_review=False, source_page=None)
    library_page.build(site, con, today=TODAY)
    assert (site / "t" / "research-20260801-hidden-topic.html").is_file()
    assert (site / "files" / "research-20260801-hidden-topic").is_dir()
    con.execute("DELETE FROM notes WHERE id='20260801-secret'")
    db.upsert_note(con, note_id="20260801-secret", vault="work", path="/x",
                   title="t", topic="t", summary="s", tags=[], created="2026-08-01",
                   body="b", needs_review=False, source_page=None)
    # the incremental hook drops the one named, the full build sweeps the rest
    library_page.refresh(["research-20260801-hidden-topic"], con, site)
    assert not (site / "t" / "research-20260801-hidden-topic.html").exists()
    assert not (site / "files" / "research-20260801-hidden-topic").exists()
    library_page.build(site, con, today=TODAY)
    assert "hidden-topic" not in "".join(texts(site).values())
    assert not any("hidden" in p.as_posix() for p in site.rglob("*"))


def test_a_rebuild_with_nothing_new_writes_nothing_and_is_quick(lib):
    from ozu import library_page
    env, con, facts, site = lib
    first = library_page.build(site, con, today=TODAY)
    assert first.written and first.images_made
    before = snapshot(site)
    time.sleep(0.02)
    t0 = time.perf_counter()
    again = library_page.build(site, con, today=TODAY)
    took = time.perf_counter() - t0
    assert again.written == [] and again.removed == [] and again.images_made == 0
    assert snapshot(site) == before
    assert took < 5


def test_the_incremental_hook_rebuilds_only_what_it_is_given(lib):
    from ozu import library, library_page
    env, con, facts, site = lib
    library_page.build(site, con, today=TODAY)
    before = snapshot(site)
    time.sleep(0.02)
    # a new return arrives on the Build
    import render_library_sample as sample
    back = sample.make_pdf(lib[3].parent / "back" / "b2.pdf",
                           "Ozu Build r2 - Idea (B-260901-aaaa)", 2, seed=5,
                           marks={2: [sample.tick(30, 143)]})
    library.file_return(facts["build"], 2, back, received_on="2026-09-03",
                        name="Ozu Build r2 - Idea (B-260901-aaaa)")
    rep = library_page.refresh([facts["build"]], con, site)
    assert not rep.removed
    after = snapshot(site)
    changed = {k for k in after if before.get(k) != after[k]}
    assert f"t/{facts['build']}.html" in changed
    assert "index.html" in changed
    assert not any(k.startswith("t/") and k != f"t/{facts['build']}.html" for k in changed)
    page = (site / "t" / f"{facts['build']}.html").read_text()
    assert page.count('class="return"') == 2


def test_text_from_documents_is_escaped_and_ids_are_validated(env, tmp_path):
    from ozu import db, library, library_page
    import render_library_sample as sample
    con = db.connect(env.db_path)
    nasty = '<script>alert(1)</script> & "q"'
    pdf = sample.make_pdf(tmp_path / "x.pdf", "x")
    ref = library.add_version(pdf, kind="research", name=f"Ozu Research {nasty}",
                              sent_on="2026-09-01", con=con)
    # a hand-written thread whose id climbs out of the library
    evil = env.library_dir / "other" / "evil"
    evil.mkdir(parents=True)
    (evil / "thread.md").write_text(
        '---\nschema: 1\nid: "../../escape"\nkind: other\ntitle: bad\nstatus: live\n'
        'versions: []\nreturns: []\n---\n')
    site = tmp_path / "site"
    library_page.build(site, con, today=TODAY)
    everything = "".join(texts(site).values())
    assert "<script>" not in everything and "&lt;script&gt;" in everything
    assert not (tmp_path / "escape.html").exists()
    assert all(site in p.resolve().parents or p.resolve() == site
               for p in site.rglob("*"))
    assert ref.thread in "".join(p.name for p in (site / "t").iterdir())


def test_the_sweep_is_the_delete_list_and_nothing_else(lib):
    from ozu import library, library_page
    env, con, facts, site = lib
    library_page.build(site, con, today=TODAY)
    page = (site / "sweep.html").read_text()
    names = [d["name"] for d in library.dead_documents(con, TODAY)
             if "hidden" not in d["name"]]
    assert names
    for n in names:
        assert n in page
    assert "Ozu Morning 2026-09-11" not in page            # the live one
    assert page.count('type="checkbox"') == len(names)
    assert "hidden-topic" not in page
    assert "<form" not in page and "<script" not in page


def test_an_unreadable_pdf_or_missing_return_degrades_quietly(env, tmp_path):
    """A stand-in PDF that will not open: the page still builds, with no cover
    and no comparison, and the missing parts are omitted."""
    from ozu import db, library, library_page
    con = db.connect(env.db_path)
    junk = tmp_path / "j.pdf"
    junk.write_bytes(b"%PDF-1.4\nnot really")
    ref = library.add_version(junk, kind="research", name="Ozu Research 20260901-x",
                              sent_on="2026-09-01", con=con)
    back = tmp_path / "back.pdf"
    back.write_bytes(b"%PDF-1.4\nreturned")
    library.file_return(ref.thread, ref.version, back, received_on="2026-09-02")
    site = tmp_path / "site"
    rep = library_page.build(site, con, today=TODAY)
    assert rep.threads == 1
    page = (site / "t" / f"{ref.thread}.html").read_text()
    assert "No comparison with the sent copy is possible" in page
    assert library_page.refresh(["../nope"], con, site).threads == 0


def test_a_notebook_version_with_a_walled_page_has_no_pdf_no_cover_and_no_page(lib):
    """The notebook detail is the read API's: a version that holds a walled
    page has `file: None`, so the thread page links no PDF for it, draws no
    cover, and lists nothing of the walled page."""
    import fitz
    from ozu import db, ingest, library, library_page
    import render_library_sample as sample
    env, con, facts, site = lib
    src = site.parent / "wb"

    def export(n, seeds):
        pdf = sample.make_pdf(src / f"x{n}.pdf", "Walled Book", len(seeds), seeds=seeds)
        with fitz.open(pdf) as d:
            hs = [ingest._page_hash(p.get_pixmap(dpi=ingest.DPI)) for p in d]
        library.file_export(pdf, name="Walled Book", page_hashes=hs,
                            arrived_on=f"2026-09-0{n}", con=con)
        return hs

    export(1, [11, 12])
    hs = export(2, [11, 12, 13])          # page 3 is new in v2
    for i, h in enumerate(hs[:2], 1):     # every page read: v1 is served
        db.enqueue_page(con, h, "/x.pdf", "Walled Book", i, "/x.png",
                        status="processed")
    pid = db.enqueue_page(con, hs[2], "/x.pdf", "Walled Book", 3, "/x.png",
                          status="processed")
    db.upsert_note(con, note_id="20260905-employer", vault="work", path="/x/e.md",
                   title="Employer thing", topic="t", summary="s", tags=[],
                   created="2026-09-05", body="b", needs_review=False, source_page=pid)
    con.commit()
    t = library.get_thread("notebook-walled-book", con)
    v1, v2 = t["versions"]
    assert v1["file"] and v2["file"] is None and v2["walled_pages"] == 1
    library_page.build(site, con, today=TODAY)
    page = (site / "t" / "notebook-walled-book.html").read_text()
    assert "Employer" not in page and "p3" not in page
    assert "files/notebook-walled-book/v1.pdf" in page
    assert "v2.pdf" not in page
    assert not (site / "files" / "notebook-walled-book" / "v2.pdf").exists()
    assert "2 pages" in page              # v2: three pages, one walled


def test_the_site_ledger_fails_closed_and_knows_walled_images(env, tmp_path):
    """Whether a returned page may be shown is decided by `_Ledger.about`.
    A lookup that fails must hide every page it was asked about, not show
    them all; and a walled page that left only its image in the walled
    vault (no note row) is walled here too, as `library.walled_pages` says."""
    from ozu import db, library_page
    con = db.connect(env.db_path)
    img = tmp_path / "Ozu Evening-p002-abcdef12.png"
    db.enqueue_page(con, "hw", "/x.pdf", "Ozu Evening", 2, str(img),
                    kind="annotation", status="processed")
    db.enqueue_page(con, "hp", "/x.pdf", "Ozu Evening", 3, "/x3.png",
                    kind="annotation", status="processed")
    kept = env.work_vault_dir / "assets" / "2026-09" / img.name
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"png")
    about = library_page._Ledger(con).about(["hw", "hp"])
    assert about["walled"] == {"hw"}

    class Broken:
        def execute(self, *a, **k):
            raise RuntimeError("database is locked")
    about = library_page._Ledger(Broken()).about(["hw", "hp"])
    assert about["walled"] == {"hw", "hp"} and about["notes"] == {}


# ---------------------------------------------------------------------------
# the index: threads with history first, editions folded

def _editions(env, con, tmp_path, n, returned=()):
    from ozu import library
    from test_library import pdf
    out = []
    for i in range(n):
        day = dt.date(2026, 8, 1) + dt.timedelta(days=i)
        name = f"Ozu Morning {day.isoformat()}"
        ref = library.add_version(pdf(tmp_path / "e" / f"{name}.pdf"), kind="morning",
                                  name=name, sent_on=day.isoformat(), con=con)
        if i in returned:
            library.file_return(ref.thread, ref.version,
                                pdf(tmp_path / "r" / f"{i}.pdf", f"back {i}"),
                                received_on=day.isoformat(), name=name)
        out.append(ref.thread)
    return out


def test_the_index_puts_history_first_and_folds_old_editions(env, tmp_path):
    from ozu import db, library, library_page
    from test_library import pdf
    con = db.connect(env.db_path)
    ids = _editions(env, con, tmp_path, 40, returned={3})
    library.add_version(pdf(tmp_path / "b.pdf"), kind="build",
                        name="Ozu Build r1 - Idea (B-260901-aaaa)",
                        sent_on="2026-09-01", build_id="B-260901-aaaa", rev=1, con=con)
    library.add_version(pdf(tmp_path / "r.pdf"), kind="research",
                        name="Ozu Research 20260901-x", sent_on="2026-09-01", con=con)
    site = tmp_path / "site"
    library_page.build(site, con, today=TODAY)
    page = (site / "index.html").read_text()
    heads = [h for h in re.findall(r"<h2>([A-Za-z]+) ", page)]
    assert heads == ["Builds", "Research", "Editions"]
    # the newest 14 are rows; the other 26 are in month groups, none lost
    rows = re.findall(r'<li class="row[^"]*">.*?href="t/(edition-[^"]+)\.html"', page)
    newest = sorted(ids, reverse=True)
    assert [r for r in rows if r in newest[:14]] == newest[:14]
    assert "<details" in page and "<script" not in page
    for tid in ids:
        assert f'href="t/{tid}.html"' in page
    # an old edition with a returned copy is still its own row, marked
    back = next(t for t in ids if t.endswith("2026-08-04-morning"))
    assert re.search(rf'<li class="row [^"]*back">.*?href="t/{back}\.html"', page, re.S)
    assert "1 returned" in page
    # the same build again writes nothing
    before = snapshot(site)
    rep = library_page.build(site, con, today=TODAY)
    assert rep.written == [] and snapshot(site) == before


# ---------------------------------------------------------------------------
# the sweep, the lock, the temp names

def test_the_sweep_skips_a_document_the_wall_owns_even_if_never_filed(lib):
    from ozu import library_page
    env, con, facts, site = lib
    wall = env.work_notebook_prefixes[0]
    con.execute("INSERT OR REPLACE INTO delivered (name, kind, sent_on) VALUES (?,?,?)",
                (f"{wall} Weekly Hose Plan", "mail", "2026-09-01"))
    con.commit()
    library_page.build(site, con, today=TODAY)
    assert "Hose Plan" not in (site / "sweep.html").read_text()


def test_a_second_build_waits_for_the_lock_and_a_refresh_skips(lib):
    import fcntl
    import os
    from ozu import library_page
    env, con, facts, site = lib
    library_page.build(site, con, today=TODAY)
    fd = os.open(site / library_page.LOCK_NAME, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        t0 = time.monotonic()
        with pytest.raises(library_page.BuildBusy):
            library_page.build(site, con, today=TODAY, wait=0.3)
        assert time.monotonic() - t0 >= 0.3
        # refresh gives up at once, does not raise, and writes nothing
        before = snapshot(site)
        rep = library_page.refresh([facts["morning"]], con, site)
        assert rep.written == [] and snapshot(site) == before
    finally:
        os.close(fd)                       # releases the lock
    assert library_page.build(site, con, today=TODAY, wait=0.3).written == []


def test_link_uses_a_temp_name_of_its_own(tmp_path):
    from ozu import library_page
    src = tmp_path / "a.pdf"
    src.write_bytes(b"%PDF-1.4\nx")
    site = library_page._Site(tmp_path / "site", library_page.Report())
    # a stale fixed-name temp left by another build must not matter
    (tmp_path / "site" / "files").mkdir(parents=True)
    (tmp_path / "site" / "files" / ".tmp-a.pdf").write_bytes(b"other build")
    assert site.link("files/a.pdf", src)
    assert (tmp_path / "site" / "files" / "a.pdf").read_bytes() == src.read_bytes()
    assert (tmp_path / "site" / "files" / ".tmp-a.pdf").read_bytes() == b"other build"
    assert [p.name for p in (tmp_path / "site" / "files").iterdir()
            if p.name.startswith(".tmp-") and p.name != ".tmp-a.pdf"] == []


def test_a_return_pointing_outside_its_thread_is_not_followed(env, tmp_path):
    from ozu import db, library, library_page
    from test_library import pdf
    con = db.connect(env.db_path)
    ref = library.add_version(pdf(tmp_path / "x.pdf"), kind="research",
                              name="Ozu Research 20260901-x", sent_on="2026-09-01", con=con)
    secret = pdf(tmp_path / "secret.pdf", "private")
    folder = library.find_thread(ref.thread)
    fm = library.read_thread(folder)
    fm["returns"] = [
        {"file": "../../../secret.pdf", "received_on": "2026-09-02", "sha256": "a"},
        {"file": str(secret), "received_on": "2026-09-02", "sha256": "b"},
        {"file": "returns/2026-09-03-ok.pdf", "received_on": "2026-09-03", "sha256": "c"}]
    library._write_thread(folder, fm)
    t = library.get_thread(ref.thread, con)
    assert [r["file"] for r in t["returns"]] == [
        (folder / "returns/2026-09-03-ok.pdf").resolve().as_posix()]
    assert library.list_threads(con)[0]["returns"] == 1
    site = tmp_path / "site"
    library_page.build(site, con, today=TODAY)
    assert not any("secret" in p.name for p in site.rglob("*"))
