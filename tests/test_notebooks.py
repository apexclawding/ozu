"""Notebook threads (docs/library.md, contract (b)): every export of a
notebook is a version of `notebook-<slug>`.

Pinned here:
  · "Name", "Name (1)", "Name (2)" are one thread; versions number in the
    order the exports arrived (file mtime), whatever their file names sort as;
  · an export whose bytes or page hashes are already a version adds nothing,
    and running ingest again adds nothing;
  · each version knows its new and changed pages, against the version
    before, and the vault notes those pages produced (`get_thread`);
  · ingest queues exactly the same pages with the library on, off, or
    broken — nothing in `pages`, the dedup or the queue changes;
  · a walled notebook never becomes a thread, and a walled page in a
    personal notebook is never listed or linked;
  · `ozu library backfill --notebooks` files raw/ without ledgering a page.
"""
import os
import sys
from pathlib import Path

import fitz
import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from test_pipeline import env, MOCK_RESULT  # noqa: F401 — shared fixture

THREAD = "notebook-inbox"


def export(path: Path, pages: list[str], *, mtime: int, tag: str = "") -> Path:
    """A stand-in Scribe export: one written line per page. `tag` changes
    the file's bytes (metadata) without changing a pixel of any page."""
    doc = fitz.open()
    for text in pages:
        page = doc.new_page(width=420, height=595)
        page.insert_text((42, 80), text, fontsize=14)
    if tag:
        doc.set_metadata({"subject": tag})
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    doc.close()
    os.utime(path, (mtime, mtime))
    return path


def three_exports(env):
    """The second is a re-export that changed nothing, the third changed
    page 2 and added page 3. The names sort (1), (2), plain; the mtimes say
    plain, (1), (2)."""
    raw = env.raw_dir
    export(raw / "Inbox  - Kindle.pdf", ["first idea", "second idea"], mtime=1_790_000_000)
    export(raw / "Inbox  - Kindle (1).pdf", ["first idea", "second idea"],
           mtime=1_790_100_000, tag="re-export")
    export(raw / "Inbox  - Kindle (2).pdf",
           ["first idea", "second idea, crossed out and rewritten", "a third idea"],
           mtime=1_790_200_000)


def pages_table(env):
    from ozu import db
    con = db.connect(env.db_path)
    return [tuple(r) for r in con.execute(
        "SELECT id, sha256, pdf_path, notebook, page_no, kind, status, error"
        " FROM pages ORDER BY id")]


def test_exports_of_a_notebook_are_versions_of_one_thread(env, monkeypatch):
    from ozu import ingest, library, understand
    three_exports(env)
    assert ingest.ingest() == 4
    t = library.get_thread(THREAD)
    assert [(v["n"], v["origin"], v["status"], v["sent_on"]) for v in t["versions"]] == [
        (1, "export", "superseded", "2026-09-21"),
        (2, "export", "live", "2026-09-23")]
    v1, v2 = t["versions"]
    folder = env.library_dir / "notebook" / THREAD
    assert (folder / "v1.pdf").read_bytes() == (env.raw_dir / "Inbox  - Kindle.pdf").read_bytes()
    assert v1["file"] is None, "not served before the wall has read its pages"
    assert (v1["new_pages"], v1["changed_pages"]) == ([1, 2], [])
    assert (v2["new_pages"], v2["changed_pages"]) == ([3], [2])
    assert (v2["page_count"], v2["new_count"], v2["changed_count"]) == (3, 1, 1)

    # the notes each new or changed page produced, once they are read
    monkeypatch.setattr(understand, "analyze_page", lambda *a, **k: dict(MOCK_RESULT))
    understand.process_pending()
    v1, v2 = library.get_thread(THREAD)["versions"]
    assert sorted(v2["notes"]) == [2, 3] and sorted(v1["notes"]) == [1, 2]
    assert all(len(ids) == 1 for ids in v2["notes"].values())
    assert v2["walled_pages"] == 0 and v2["file"]

    # nothing new: running again, or the same bytes once more, adds nothing
    before = (env.library_dir / "notebook" / THREAD / "thread.md").read_text()
    import shutil
    shutil.copy(env.raw_dir / "Inbox  - Kindle (2).pdf", env.raw_dir / "Inbox  - Kindle (3).pdf")
    ingest.ingest()
    assert (env.library_dir / "notebook" / THREAD / "thread.md").read_text() == before


def test_the_queue_is_the_same_with_the_library_on_off_or_broken(env, monkeypatch, tmp_path):
    """D5: the library is a view of history, not a second way to read pages."""
    import ozu.config as config
    from ozu import ingest, library
    from test_ink import annotate, sent_document

    def world():
        three_exports(config.get_config())
        cfg = config.get_config()
        sent = sent_document(cfg.editions_dir / "Ozu Evening 2026-09-20.pdf")
        annotate(sent, cfg.raw_dir / "Ozu Evening 2026-09-20  - Kindle.pdf", {2: "scrawl"})

    def run(home, mode):
        monkeypatch.setenv("OZU_HOME", str(home))
        config._config = None
        world()
        with monkeypatch.context() as m:
            if mode == "off":
                m.setattr(ingest, "_file_to_library", lambda *a: None)
            if mode == "broken":
                def boom(*a, **k):
                    raise OSError("disk full")
                m.setattr(library, "file_exports", boom)
                m.setattr(library, "file_return", boom)
            queued = [ingest.ingest(), ingest.ingest()]
        rows = pages_table(config.get_config())
        return queued, [(r[0], r[1], Path(r[2]).name, *r[3:]) for r in rows]

    off = run(tmp_path / "off", "off")
    on = run(tmp_path / "on", "on")
    broken = run(tmp_path / "broken", "broken")
    assert off == on == broken
    assert off[0] == [5, 0]
    assert (tmp_path / "on" / "library" / "notebook" / THREAD / "thread.md").is_file()
    assert not (tmp_path / "off" / "library").exists()


def test_a_walled_notebook_never_becomes_a_thread(env):
    from ozu import ingest, library
    export(env.raw_dir / "Work plans  - Kindle.pdf", ["walled"], mtime=1_790_000_000)
    ingest.ingest()
    assert library.list_threads(kind="notebook") == []
    assert not (env.library_dir / "notebook").exists()


def test_a_walled_page_in_a_personal_notebook_is_never_listed(env, monkeypatch):
    """Invariant 2: a page with work content is walled in full. Its number,
    its notes and the bytes that carry it stay out of the read API."""
    from ozu import ingest, library, understand
    export(env.raw_dir / "Inbox  - Kindle.pdf", ["mine", "theirs", "mine too"],
           mtime=1_790_000_000)
    ingest.ingest()
    def read(image, notebook, page_no, **k):
        note = dict(MOCK_RESULT["notes"][0], slug=f"idea-on-page-{page_no}")
        return dict(MOCK_RESULT, work_flag=page_no == 2, notes=[note])
    monkeypatch.setattr(understand, "analyze_page", read)
    understand.process_pending()
    v1 = library.get_thread(THREAD)["versions"][0]
    assert v1["new_pages"] == [1, 3] and sorted(v1["notes"]) == [1, 3]
    assert v1["walled_pages"] == 1 and v1["file"] is None


def test_a_version_is_served_only_once_the_wall_has_read_every_page(
        env, monkeypatch, tmp_path):
    """An export is filed the moment ingest queues its pages, before the
    vision pass has decided which vault they belong to. Until then neither
    the read API nor the site may serve its bytes or a cover of page 1, which
    may be the very page that turns out to be walled. A version whose
    sidecar is gone cannot be checked, and is not served either — nor is
    the one after it, which has nothing to be compared with."""
    from ozu import ingest, library, library_page, understand
    export(env.raw_dir / "Inbox  - Kindle.pdf", ["theirs", "mine"],
           mtime=1_790_000_000)
    ingest.ingest()                                 # page 1 queued, unread
    v1 = library.get_thread(THREAD)["versions"][0]
    assert v1["file"] is None
    site = tmp_path / "site"
    library_page.build(site)
    assert not list(site.glob("files/**/*.pdf")) and not list(site.glob("img/*.jpg"))

    def read(image, notebook, page_no, **k):
        note = dict(MOCK_RESULT["notes"][0], slug=f"idea-on-page-{page_no}")
        return dict(MOCK_RESULT, work_flag=page_no == 1, notes=[note])
    monkeypatch.setattr(understand, "analyze_page", read)
    understand.process_pending()
    library_page.build(site)
    assert library.get_thread(THREAD)["versions"][0]["file"] is None
    assert not list(site.glob("files/**/*.pdf")) and not list(site.glob("img/*.jpg"))

    # a personal notebook, fully read: served. Then its v1 sidecar goes
    # missing: v1 cannot be checked, and v2 has no version to compare with,
    # but its own pages are still checked and it is still served.
    export(env.raw_dir / "Ideas  - Kindle.pdf", ["one"], mtime=1_790_000_000)
    export(env.raw_dir / "Ideas  - Kindle (1).pdf", ["one", "two"], mtime=1_790_100_000)
    monkeypatch.setattr(understand, "analyze_page",
                        lambda *a, **k: dict(MOCK_RESULT))
    ingest.ingest()
    understand.process_pending()
    v1, v2 = library.get_thread("notebook-ideas")["versions"]
    assert v1["file"] and v2["file"]
    (env.library_dir / "notebook" / "notebook-ideas" / "v1.pages.json").unlink()
    v1, v2 = library.get_thread("notebook-ideas")["versions"]
    assert v1["file"] is None and v2["file"]


def test_a_version_after_a_lost_sidecar_is_still_checked_for_the_wall(env, monkeypatch):
    """The version after a sidecar-less one has nothing to be compared with,
    which once also skipped its wall check and served its bytes."""
    from ozu import ingest, library, understand
    export(env.raw_dir / "Inbox  - Kindle.pdf", ["mine"], mtime=1_790_000_000)
    export(env.raw_dir / "Inbox  - Kindle (1).pdf", ["mine", "theirs"],
           mtime=1_790_100_000)
    ingest.ingest()

    def read(image, notebook, page_no, **k):
        note = dict(MOCK_RESULT["notes"][0], slug=f"idea-{notebook}-{page_no}")
        return dict(MOCK_RESULT, work_flag=page_no == 2, notes=[note])
    monkeypatch.setattr(understand, "analyze_page", read)
    understand.process_pending()
    (env.library_dir / "notebook" / THREAD / "v1.pages.json").unlink()
    v1, v2 = library.get_thread(THREAD)["versions"]
    assert v1["file"] is None and v2["file"] is None


def test_backfill_files_raw_without_ledgering_a_page(env, monkeypatch, capsys):
    from ozu import library, pipeline
    three_exports(env)
    export(env.raw_dir / "Work plans  - Kindle.pdf", ["walled"], mtime=1_790_000_000)
    monkeypatch.setattr(sys, "argv", ["ozu", "library", "backfill", "--notebooks"])
    pipeline.main()
    out = capsys.readouterr().out
    assert "4 notebook export(s): 2 new version(s), 1 already" in out and "1 walled" in out
    assert pages_table(env) == []
    assert [v["n"] for v in library.get_thread(THREAD)["versions"]] == [1, 2]
    pipeline.main()
    assert "0 new version(s), 3 already" in capsys.readouterr().out
