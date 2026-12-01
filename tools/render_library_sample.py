"""Build the library site from a synthetic library, to look at it.

    PYTHONPATH=src .venv/bin/python tools/render_library_sample.py [outdir]

Writes `<outdir>/library` (a made-up library: editions, a Build with two
revisions, a research brief, a notebook exported three times, a Mail, and
returned copies with handwriting drawn on them) and `<outdir>/site` (what
`ozu library build` makes from it). Open `site/index.html` in a browser, or
serve the folder. Nothing real is read: `OZU_HOME` is a scratch directory
before `ozu.config` is imported. `populate()` is also what
`tests/test_library_page.py` builds on.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TODAY_ISO = "2026-09-12"

LINES = [
    "Open actions for the week",
    "☐ Order the garden hose",
    "☐ Call the plumber about the tap",
    "☐ Renew the library card",
    "Notes",
    "The greenhouse vents stick when it is humid.",
    "Tomatoes are ready two weeks after the first frost warning.",
]


def make_pdf(path: Path, title: str, pages: int = 2, *, seed: int = 0,
             marks: dict[int, list] | None = None, seeds: list | None = None) -> Path:
    """A stand-in document: A5 pages with a heading and some printed lines.
    `marks` maps a 1-based page to handwriting strokes drawn on it."""
    import fitz
    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page(width=420, height=595)
        page.insert_text((36, 54), f"{title}", fontsize=15)
        page.insert_text((36, 74), f"page {i + 1}  ·  set {seeds[i] if seeds else seed}", fontsize=9)
        y = 120
        for line in LINES:
            page.insert_text((36, y), line, fontsize=11)
            y += 30
        for stroke in (marks or {}).get(i + 1, []):
            page.draw_polyline(stroke, color=(0, 0, 0), width=2.2, closePath=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    doc.close()
    return path


def tick(x, y):
    return [(x, y), (x + 5, y + 7), (x + 17, y - 9)]


def scrawl(x, y, n=7):
    pts, up = [(x, y)], True
    for i in range(n):
        x += 14
        pts.append((x, y - 9 if up else y + 3))
        up = not up
    return pts


def populate(cfg, con, root: Path, *, extra_editions: int = 0) -> dict:
    """File a made-up history into the library under `cfg` and return the
    facts a test wants to check."""
    from ozu import db, edition, ingest, library
    import fitz
    edition.ensure_ledgers(con)
    src = root / "sent"
    facts: dict = {}

    def deliver(kind, name, sent_on, *, build_id=None, rev=None, pages=2, seed=0,
                source=None, marks=None):
        pdf = make_pdf(src / f"{name}.pdf", name, pages, seed=seed, marks=marks)
        ref = library.add_version(pdf, kind=kind, name=name, sent_on=sent_on,
                                  build_id=build_id, rev=rev, source=source, con=con)
        con.execute("INSERT OR REPLACE INTO delivered (name, kind, sent_on, build_id, rev)"
                    " VALUES (?,?,?,?,?)", (name, kind, sent_on, build_id, rev))
        con.commit()
        return ref

    def hashes(pdf):
        with fitz.open(pdf) as d:
            return [ingest._page_hash(p.get_pixmap(dpi=ingest.DPI)) for p in d]

    def note(nid, title, vault="personal", page_hash=None, page_no=1, actions=()):
        page_id = None
        if page_hash:
            page_id = db.enqueue_page(con, page_hash, "/x.pdf", "n", page_no,
                                      "/x.png", kind="annotation")
        db.upsert_note(con, note_id=nid, vault=vault, path=f"/x/{nid}.md",
                       title=title, topic="garden", summary="s", tags=[],
                       created="2026-09-10", body="b", needs_review=False,
                       source_page=page_id)
        for text in actions:
            db.add_action(con, nid, text)

    # editions: three, the newest is the only one still live
    m1 = deliver("morning", "Ozu Morning 2026-09-09", "2026-09-09", pages=3, seed=1)
    deliver("evening", "Ozu Evening 2026-09-10", "2026-09-10", pages=2, seed=2)
    deliver("morning", "Ozu Morning 2026-09-11", "2026-09-11", pages=3, seed=3)

    # a return on the first Morning: ink on page 1 and 3, page 2 clean
    marks = {1: [tick(30, 143), scrawl(60, 176), scrawl(60, 206, 9)],
             2: [scrawl(40, 300, 10)],
             3: [scrawl(40, 330, 12), tick(30, 233)]}
    back = make_pdf(root / "back" / "m1.pdf", "Ozu Morning 2026-09-09", 3, seed=1,
                    marks=marks)
    library.file_return(m1.thread, m1.version, back, received_on="2026-09-10",
                        name="Ozu Morning 2026-09-09")
    hs = hashes(back)
    note("20260910-hose", "Garden hose, order two", page_hash=hs[0], page_no=1,
         actions=("Order the garden hose", "Measure the bed"))
    note("20260910-vents", "Greenhouse vents", page_hash=hs[2], page_no=3)
    # a page whose note is in the walled vault: not shown, not counted
    note("20260910-wall", "Employer thing", vault="work", page_hash=hs[1], page_no=2)
    facts["morning"] = m1.thread

    # a long run of one-version editions before them, for the index's folding:
    # twice a day back from 2026-09-08, one of them with a returned copy
    import datetime as _dt
    for i in range(extra_editions):
        day = _dt.date(2026, 9, 8) - _dt.timedelta(days=i // 2)
        kind, label = ("evening", "Evening") if i % 2 == 0 else ("morning", "Morning")
        e = deliver(kind, f"Ozu {label} {day.isoformat()}", day.isoformat(),
                    pages=1, seed=200 + i)
        if i == extra_editions // 2:
            back = make_pdf(root / "back" / f"e{i}.pdf", f"Ozu {label} {day.isoformat()}",
                            1, seed=200 + i, marks={1: [tick(30, 143)]})
            library.file_return(e.thread, e.version, back, received_on=day.isoformat(),
                                name=f"Ozu {label} {day.isoformat()}")
            facts["returned_edition"] = e.thread

    # a Build, two revisions, ink on r1
    b = "B-260901-aaaa"
    db.upsert_build(con, build_id=b, path=f"/x/{b}.md", topic="garden", title="Idea",
                    status="revised", rev=2, model=None, branch=None, pr=None,
                    pending="", source_note=None, updated="2026-09-02")
    r1 = deliver("build", f"Ozu Build r1 - Idea ({b})", "2026-09-01", build_id=b,
                 rev=1, seed=4)
    deliver("build", f"Ozu Build r2 - Idea ({b})", "2026-09-02", build_id=b, rev=2,
            seed=5)
    back = make_pdf(root / "back" / "b1.pdf", f"Ozu Build r1 - Idea ({b})", 2, seed=4,
                    marks={1: [tick(30, 143), scrawl(150, 330, 8)]})
    library.file_return(r1.thread, r1.version, back, received_on="2026-09-01",
                        name=f"Ozu Build r1 - Idea ({b})")
    db.add_build_event(con, b, "r1 revised: the answers beside it were read")
    facts["build"] = b

    # research, older than thirty days: finished
    deliver("research", "Ozu Research 20260705-solar-panels", "2026-07-05", seed=6)
    # a mail: dead on sight
    deliver("mail", "Ozu Mail 2026-09-07 1634", "2026-09-07", pages=1, seed=7)

    # a notebook exported three times
    nb = "Garden Plans"
    for n, (day, seeds) in enumerate([("2026-09-03", [1, 2]), ("2026-09-06", [1, 3, 4]),
                                      ("2026-09-10", [1, 3, 5])], 1):
        pdf = make_pdf(src / f"nb{n}.pdf", nb, len(seeds), seeds=seeds)
        hs = hashes(pdf)
        library.file_export(pdf, name=nb, page_hashes=hs, arrived_on=day, con=con)
        for i, h in enumerate(hs, 1):     # read: a version is served only then
            con.execute("INSERT OR IGNORE INTO pages (sha256, pdf_path, notebook,"
                        " page_no, image_path, kind, status, created_at)"
                        " VALUES (?, '/x.pdf', ?, ?, '/x.png', 'ink', 'processed', 0)",
                        (h, nb, i))
    con.commit()
    facts["notebook"] = "notebook-garden-plans"

    # walled: filed while its note was personal, behind the wall since
    note("20260801-secret", "Walled")
    deliver("research", "Ozu Research 20260801-hidden-topic", "2026-08-01",
            source="20260801-secret", seed=99)
    note("20260801-secret", "Walled", vault="work")
    facts["walled_title"] = "hidden-topic"
    facts["walled_note"] = "Employer thing"

    library.reindex(con)
    library.refresh_status(con, __import__("datetime").date.fromisoformat(TODAY_ISO))
    return facts


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "build" / "library-sample"
    out.mkdir(parents=True, exist_ok=True)
    scratch = tempfile.mkdtemp(prefix="ozu-libsample-")
    os.environ["OZU_HOME"] = scratch
    os.environ["OZU_LIBRARY_DIR"] = str(out / "library")
    os.environ["OZU_VAULT_DIR"] = str(Path(scratch) / "vault")
    os.environ.setdefault("ANTHROPIC_API_KEY", "not-used-here")
    sys.path.insert(0, str(ROOT / "src"))
    import datetime as dt
    from ozu import db, library_page
    from ozu.config import get_config
    cfg = get_config()
    con = db.connect(cfg.db_path)
    populate(cfg, con, out, extra_editions=75)
    rep = library_page.build(out / "site", con, today=dt.date.fromisoformat(TODAY_ISO))
    print(rep.line())
    print(f"open {out / 'site' / 'index.html'}")


if __name__ == "__main__":
    main()
