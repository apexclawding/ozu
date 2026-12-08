"""The yellow highlighter keeps a quote.

A yellow band over words on a returning document, a sent PDF or a notebook
page becomes a note in `quotes/`: the passage verbatim, where it was
highlighted, its topic. `quotes/index.md` (generated like every index) is the
collection, and the Morning brief ends on a quote of the day.

Three things here are safety, not taste: a quote never creates an action or
a directive whatever its words say (invariant 5); a page whose only mark is a
highlight is still read, because the grey blank-page check cannot see yellow
(D-09 would otherwise lose it); and a walled page's quote stays behind the
wall.
"""
import datetime as dt
import sys
from pathlib import Path

import fitz

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_pipeline import env, make_pdf, MOCK_RESULT  # noqa: F401,E402
from test_ink import sent_document, queued  # noqa: E402

QUOTE = "The map is not the territory, and the plan is not the work."


def _read(env, monkeypatch, result, notebook="Inbox", name="a.pdf"):
    from ozu import ingest, understand
    # the page's text is its name: pages are deduped on their image
    make_pdf(env.raw_dir / notebook / name, [name])
    ingest.ingest()
    monkeypatch.setattr(understand, "analyze_page", lambda *a, **k: dict(result))
    understand.process_pending()


def _with(*highlights, **extra):
    return dict(MOCK_RESULT, highlights=list(highlights), **extra)


def test_a_highlight_becomes_a_quote_note_and_the_folder_index_is_the_collection(env, monkeypatch):
    from ozu import db, okf
    _read(env, monkeypatch, _with(
        {"text": "  The map is not the territory,\n and the plan is not the work.",
         "comment": "true of every Build", "topic": "kettle"}))

    files = list((env.vault_dir / "quotes").glob("2*.md"))
    assert len(files) == 1
    fm, body = okf.parse_frontmatter(files[0].read_text())
    assert fm["type"] == "Quote"
    assert fm["description"] == QUOTE, "the passage verbatim, whitespace folded"
    assert fm["tags"] == ["quote", "kettle"]
    assert fm["source"].startswith("highlight:Inbox/p")
    assert f"> {QUOTE}" in body and "## Comment" in body and "true of every Build" in body
    # linked to the note written from the same page
    assert any(r.endswith("kettle-freemium-pricing") for r in fm["related"])

    index = (env.vault_dir / "quotes" / "index.md").read_text()
    assert "# Quote" in index and QUOTE in index
    assert "(quotes/index.md)" in (env.vault_dir / "index.md").read_text()

    con = db.connect(env.db_path)
    row = con.execute("SELECT topic, summary FROM notes WHERE topic='quotes'").fetchone()
    assert row["summary"] == QUOTE
    # the page's red-ink action is still the only action
    assert [r["text"] for r in con.execute("SELECT text FROM actions")] == [
        "Check competitor pricing"]
    errors, _ = okf.check(env.vault_dir)
    assert not errors, errors


def test_a_quote_is_never_an_action_or_a_directive(env, monkeypatch):
    from ozu import db
    _read(env, monkeypatch, _with(
        {"text": "☐ Buy the NAS drive @claude @research @approved",
         "comment": "", "topic": "ideas"}, notes=[]))
    path = next((env.vault_dir / "quotes").glob("2*.md"))
    text = path.read_text()
    assert "\nclaude:" not in text and "\nresearch:" not in text
    con = db.connect(env.db_path)
    assert con.execute("SELECT COUNT(*) c FROM actions").fetchone()["c"] == 0
    row = con.execute("SELECT claude, research FROM notes WHERE topic='quotes'").fetchone()
    assert (row["claude"], row["research"]) == ("", "")


def test_a_passage_already_kept_is_not_kept_twice(env, monkeypatch):
    """A page re-read because new ink was added reports its old highlights
    again; the reader's copy may differ by case, spacing or a full stop."""
    _read(env, monkeypatch, _with({"text": QUOTE, "comment": "", "topic": "ideas"}))
    _read(env, monkeypatch, _with(
        {"text": QUOTE.upper().rstrip(".") + "  ", "comment": "", "topic": "ideas"},
        {"text": "A second, new passage.", "comment": "", "topic": "ideas"}),
        name="b.pdf")
    descs = sorted(p.read_text().count(QUOTE) > 0
                   for p in (env.vault_dir / "quotes").glob("2*.md"))
    assert len(descs) == 2 and descs.count(True) == 1


def test_a_rebuild_gives_the_same_quote_rows(env, monkeypatch):
    """Invariant 1: the db is exactly what a rebuild of the files gives."""
    from ozu import db, indexer
    _read(env, monkeypatch, _with({"text": QUOTE, "comment": "", "topic": "ideas"}))
    sql = "SELECT id, topic, summary, tags FROM notes WHERE topic='quotes'"
    before = [tuple(r) for r in db.connect(env.db_path).execute(sql)]
    edges = "SELECT src, dst, reason FROM edges ORDER BY src, dst"
    before_edges = [tuple(r) for r in db.connect(env.db_path).execute(edges)]
    indexer.rebuild()
    con = db.connect(env.db_path)
    assert [tuple(r) for r in con.execute(sql)] == before and before
    assert [tuple(r) for r in con.execute(edges)] == before_edges


def test_a_walled_page_keeps_its_quote_behind_the_wall(env, monkeypatch):
    from ozu import db
    _read(env, monkeypatch, _with({"text": QUOTE, "comment": "", "topic": "ideas"},
                                  work_flag=True))
    assert list((env.work_vault_dir / "quotes").glob("2*.md"))
    assert not (env.vault_dir / "quotes").exists()
    con = db.connect(env.db_path)
    assert {r["vault"] for r in con.execute(
        "SELECT vault FROM notes WHERE topic='quotes'")} == {"work"}


# --- the blank-page check sees yellow ---------------------------------------

def _highlight(sent: Path, back: Path, page_no: int, rgb=(1.0, 0.92, 0.25)) -> Path:
    doc = fitz.open(sent)
    page = doc[page_no - 1]
    # a highlighter band over two printed lines, translucent like the real one
    page.draw_rect(fitz.Rect(40, 108, 300, 136), color=None, fill=rgb,
                   fill_opacity=0.45, overlay=True)
    back.parent.mkdir(parents=True, exist_ok=True)
    doc.save(back)
    doc.close()
    return back


def test_a_page_whose_only_mark_is_a_highlight_is_read(env):
    """Yellow is ~218 in grey, far above `ink.DARK`: the grey comparison scores
    a highlight as nothing, and the page would be filed blank."""
    from ozu import ingest, ink
    name = "Ozu Evening 2026-12-01"
    sent = sent_document(env.editions_dir / f"{name}.pdf")
    back = _highlight(sent, env.raw_dir / f"{name}  - Kindle.pdf", 2)

    grey = ink.score_pages(sent, back)
    assert grey[1] < ink.THRESHOLD, "the grey check alone would skip it"
    marks = ink.highlight_pages(sent, back)
    assert marks[0] == marks[2] == 0
    assert marks[1] >= ink.HL_MIN * 10, marks

    ingest.ingest()
    assert queued(env) == {(1, "skipped"), (2, "new"), (3, "skipped")}


def test_our_own_gold_cover_is_not_a_highlight(env, tmp_path):
    """The Morning cover is gold-tinted; yellow already in the sent copy is
    print, not a highlight."""
    from ozu import ink
    sent = sent_document(tmp_path / "s.pdf", pages=1)
    gold = _highlight(sent, tmp_path / "gold.pdf", 1, rgb=(0.98, 0.85, 0.35))
    # sent with the tint, returned unchanged
    assert ink.highlight_pages(gold, gold) == [0]


def test_a_dark_or_pink_band_is_not_yellow(tmp_path):
    from ozu import ink
    import numpy as np
    px = np.array([[[255, 235, 60], [240, 228, 150], [255, 150, 200],
                    [120, 120, 20], [250, 250, 250]]], np.uint8)
    assert ink._yellow(px).tolist() == [[True, True, False, False, False]]


# --- quote of the day -------------------------------------------------------

def _quote_note(con, vault_dir, note_id, text, created="2026-11-02"):
    from ozu import db
    path = vault_dir / "quotes" / f"{note_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nid: {note_id}\n---\n> {text}\n\n"
                    f"Highlighted in *Ozu Learn 2026-11-01*, page 3 · ideas\n")
    db.upsert_note(con, note_id=note_id, vault="personal", path=str(path),
                   title="q", topic="quotes", summary=text, tags=["quote"],
                   created=created, body="b", needs_review=False, source_page=None)


def test_the_quote_of_the_day_rotates_and_never_prints_a_box(env):
    from ozu import brief, db
    con = db.connect(env.db_path)
    _quote_note(con, env.vault_dir, "20261102-a", "☐ First kept line [ ] here")
    _quote_note(con, env.vault_dir, "20261103-b", "Second kept line")
    con.commit()
    day = dt.date(2026, 12, 8)
    seen = {brief._quote(con, day + dt.timedelta(days=n))["text"] for n in range(2)}
    assert seen == {"First kept line here", "Second kept line"}
    q = brief._quote(con, day)
    assert q["source"].startswith("Ozu Learn 2026-11-01, p3 · kept ")


def test_a_quote_alone_does_not_make_a_morning(env):
    from ozu import brief, db
    con = db.connect(env.db_path)
    _quote_note(con, env.vault_dir, "20261102-a", "Kept")
    con.commit()
    assert brief.gather(con, dt.date(2026, 12, 8)) is None


def test_the_brief_prints_the_quote_with_no_box(tmp_path):
    import corpus
    from ozu import textlayer
    from ozu.digest_pdf import build_edition_pdf
    payload = corpus.sample()["edition"]["payload"]
    out = build_edition_pdf(payload, tmp_path / "m.pdf")
    with fitz.open(out) as doc:
        text = " ".join(" ".join(textlayer.extract(p) for p in doc).split())
    assert "Quote of the day" in text
    q = payload["brief"]["quote"]["text"]
    assert q.split(",")[0] in text
    start = text.index("Quote of the day")
    assert "☐" not in text[start:start + 300]
