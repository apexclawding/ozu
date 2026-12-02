"""The db is what a rebuild of the files gives — nothing more, nothing less.

Each writer used to put its own rows in the db, and an edge's `reason`
lived only there: every rebuild dropped it, so a link's reason never
survived the next `ozu index`. Writers now record the reason in the note
(`related_why`) and all go through `indexer.index_file`, so the first test
pins the property the bug broke: index live, rebuild, compare."""
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from test_pipeline import MOCK_RESULT, env, make_pdf  # noqa: F401 — shared fixture


def _graph(con):
    edges = {tuple(r) for r in con.execute("SELECT src, dst, type, reason FROM edges")}
    notes = {tuple(r) for r in con.execute(
        "SELECT id, vault, path, title, topic, summary, tags, created, needs_review,"
        " claude, research, learn, source_page FROM notes")}
    return edges, notes


def _page(env, monkeypatch, related, reason):
    from ozu import ingest, understand
    make_pdf(env.raw_dir / "Inbox" / "ideas.pdf", ["an idea"])
    ingest.ingest()
    result = dict(MOCK_RESULT)
    result["notes"] = [dict(MOCK_RESULT["notes"][0], related=related,
                            related_reason=reason)]
    monkeypatch.setattr(understand, "analyze_page", lambda *a, **k: result)
    assert understand.process_pending() == 1
    return next((env.vault_dir / "topics" / "kettle").glob("*kettle-freemium-pricing*.md"))


def test_a_rebuild_reproduces_the_live_graph_reasons_included(env, monkeypatch):
    from ozu import db, indexer, vault
    note = _page(env, monkeypatch, ["20250101-old-plan", "20250102-pricing"],
                 "contradicts earlier plan; supports: the pricing idea")
    nid = note.stem
    source = {"id": nid, "title": "Kettle freemium pricing", "topic": "kettle",
              "path": str(note)}
    vault.write_research_note(source=source, report="Findings.", pdf_name=None)
    vault.write_agent_note(source=source, report="Done.", branch="b", compare_url=None)
    vault.write_learning_note(source=source, report="# Takeaways\n- see [[20250103-cited]]",
                              video={"url": "https://example.com/v", "channel": "c"})

    con = db.connect(env.db_path)
    live = _graph(con)
    reasons = {(s, d): r for s, d, _, r in live[0]}
    assert reasons[(nid, "20250101-old-plan")] == "contradicts earlier plan"
    assert reasons[(nid, "20250102-pricing")] == "supports: the pricing idea"
    assert "research brief" in reasons.values()
    assert "claude work run" in reasons.values()
    assert "learning brief" in reasons.values()
    assert "cited in learning brief" in reasons.values()
    assert any(row[-1] is not None for row in live[1])     # the page it was read from

    indexer.rebuild()
    assert _graph(db.connect(env.db_path)) == live


def test_the_reason_is_in_the_note_and_round_trips(env, monkeypatch):
    from ozu import okf
    note = _page(env, monkeypatch, ["20250101-old-plan"], "a reason: with, punctuation")
    fm, _ = okf.parse_frontmatter(note.read_text())
    assert fm["related"] == ["20250101-old-plan"]
    assert okf.related_why(fm) == {"20250101-old-plan": "a reason: with, punctuation"}
    assert okf.strict_error(note.read_text()) is None
    # the related array stays on one line, as line-based readers expect
    assert "related: [20250101-old-plan]" in note.read_text()


def test_one_sentence_reason_covers_every_link(tmp_path):
    from ozu import okf
    fm, _ = okf.parse_frontmatter(okf.dump_frontmatter(
        {"id": "wiki-x", "related": ["a", "b"], "related_why": "cited on wiki page"}))
    assert okf.related_why(fm) == {"*": "cited on wiki page"}


def test_a_failed_rebuild_leaves_the_old_graph_served(env, monkeypatch):
    from ozu import db, indexer
    _page(env, monkeypatch, ["20250101-old-plan"], "why")
    before = _graph(db.connect(env.db_path))

    def boom(*a, **k):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(indexer, "index_file", boom)
    try:
        indexer.rebuild()
    except RuntimeError:
        pass
    assert _graph(db.connect(env.db_path)) == before


def _git_vault(env):
    v = env.vault_dir
    v.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=v, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=v, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=v, check=True)


def _git(env, *args):
    return subprocess.run(["git", *args], cwd=env.vault_dir, capture_output=True,
                          text=True).stdout.strip()


def test_catch_up_indexes_a_hand_edit_and_commits_it(env, monkeypatch):
    from ozu import db, indexer
    _git_vault(env)
    note = _page(env, monkeypatch, [], "")
    assert indexer.catch_up() is True          # first sight of this HEAD
    assert indexer.catch_up() is False         # nothing moved: an idle tick

    # a hand edit on the box: a link, with its reason, and nobody commits
    text = note.read_text().replace(
        "related: []", "related: [20250105-new-link]\nrelated_why:\n  20250105-new-link: added by hand")
    note.write_text(text)
    assert indexer.catch_up() is True
    assert _git(env, "status", "--porcelain") == ""
    assert "vault: hand edits" in _git(env, "log", "--format=%s")
    con = db.connect(env.db_path)
    row = con.execute("SELECT reason FROM edges WHERE dst='20250105-new-link'").fetchone()
    assert row["reason"] == "added by hand"
    assert indexer.catch_up() is False


def test_catch_up_indexes_a_commit_made_outside_the_pipeline(env, monkeypatch):
    """another program writes and commits on its own: HEAD moves with a
    clean tree, and that alone must be enough."""
    from ozu import db, indexer
    _git_vault(env)
    _page(env, monkeypatch, [], "")
    indexer.catch_up()
    shared = env.vault_dir / "topics" / "shared"
    shared.mkdir(parents=True)
    (shared / "20260101-term.md").write_text(
        "---\ntype: Note\nid: 20260101-term\ntitle: Term\ndescription: Term.\n"
        "related: []\n---\n\n# Term\n")
    _git(env, "add", "-A")
    _git(env, "commit", "-q", "-m", "sync: notes (1 file(s))")
    assert indexer.catch_up() is True
    con = db.connect(env.db_path)
    assert con.execute("SELECT 1 FROM notes WHERE id='20260101-term'").fetchone()


def test_catch_up_without_a_git_vault_does_nothing(env, monkeypatch):
    import shutil
    from ozu import indexer
    _page(env, monkeypatch, [], "")
    shutil.rmtree(env.vault_dir / ".git")      # a vault copied off the box
    assert indexer.catch_up() is False


def test_a_learning_note_keeps_its_whole_first_takeaway(env, monkeypatch):
    """It was cut at 200 characters, mid-word, in the description and the
    Summary line alike."""
    from ozu import okf, vault
    note = _page(env, monkeypatch, [], "")
    source = {"id": note.stem, "title": "Kettle freemium pricing", "topic": "kettle",
              "path": str(note)}
    takeaway = ("Price the kettle on what a household saves, not on what it costs to make: "
                * 4).strip()
    assert len(takeaway) > 200
    nid = vault.write_learning_note(source=source, report=f"## Takeaways\n- {takeaway}\n- two",
                                    video={"url": "https://example.com/v", "channel": "c"})
    path = next(env.vault_dir.rglob(f"{nid}.md"))
    fm, body = okf.parse_frontmatter(path.read_text())
    assert fm["description"] == takeaway
    assert f"> Summary: {takeaway}" in body


# ---------- one id, two vaults ----------
# A note's id is its filename, and both vaults are indexed into one table.
# Keyed on the id alone, indexing a note in one vault replaced the row (and
# the search text) of the same-named note in the other: one of them vanished
# from search, the graph and the digest, silently.

SAME = "20260101-sample"
OTHER_ID = "20260102-sample-other"


def _write(vault_dir, note_id, title, body, related=()):
    folder = vault_dir / "topics" / "shared"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{note_id}.md"
    rel = ", ".join(related)
    path.write_text(
        f"---\ntype: Note\nid: {note_id}\ntitle: {title}\ndescription: {title}.\n"
        f"created: 2026-01-01\ntags: [shared]\nrelated: [{rel}]\n---\n\n{body}\n")
    return path


def _fts(con):
    return {tuple(r) for r in con.execute(
        "SELECT id, vault, title, body, tags FROM notes_fts")}


def _both(env):
    mine = _write(env.vault_dir, SAME, "Plain sample", "personalword garden",
                  related=[OTHER_ID])
    _write(env.vault_dir, OTHER_ID, "Other sample", "another garden")
    walled = _write(env.work_vault_dir, SAME, "Walled sample", "walledword secret")
    return mine, walled


def test_the_same_id_in_both_vaults_keeps_both_notes(env):
    from ozu import db, indexer
    mine, walled = _both(env)
    con = db.connect(env.db_path)
    # either order: the second write must not evict the first
    for order in ((mine, "personal"), (walled, "work")), ((walled, "work"), (mine, "personal")):
        con.execute("DELETE FROM notes")
        con.execute("DELETE FROM notes_fts")
        con.execute("DELETE FROM edges")
        indexer.index_file(con, env.vault_dir / "topics" / "shared" / f"{OTHER_ID}.md")
        for path, label in order:
            indexer.index_file(con, path, vault=label)
        con.commit()
        rows = {(r["id"], r["vault"]): r["title"] for r in con.execute(
            "SELECT id, vault, title FROM notes WHERE id=?", (SAME,))}
        assert rows == {(SAME, "personal"): "Plain sample", (SAME, "work"): "Walled sample"}
        # personal search finds the personal note and never the walled one
        assert [(r["id"], r["title"]) for r in db.search_notes(con, "personalword")] \
            == [(SAME, "Plain sample")]
        assert db.search_notes(con, "walledword") == []
        assert [r["title"] for r in db.search_notes(con, "walledword", vault="work")] \
            == ["Walled sample"]
        # the walled note's indexing did not clear the personal note's links
        assert {(e["src"], e["dst"]) for e in db.neighbors(con, SAME, vault="personal")} \
            == {(SAME, OTHER_ID)}
        assert {(e["src"], e["dst"]) for e in db.neighbors(con, OTHER_ID, vault="personal")} \
            == {(SAME, OTHER_ID)}


def test_a_rebuild_of_both_vaults_matches_the_live_index(env):
    from ozu import db, indexer
    mine, walled = _both(env)
    con = db.connect(env.db_path)
    indexer.index_file(con, env.vault_dir / "topics" / "shared" / f"{OTHER_ID}.md")
    indexer.index_file(con, mine)
    indexer.index_file(con, walled, vault="work")
    con.commit()
    live = (_graph(con), _fts(con))
    assert len(live[0][1]) == 3 and len(live[1]) == 3
    indexer.rebuild()
    con = db.connect(env.db_path)
    assert (_graph(con), _fts(con)) == live


def test_deleting_one_file_removes_only_its_own_row(env):
    from ozu import db, indexer
    mine, walled = _both(env)
    indexer.rebuild()
    walled.unlink()
    indexer.rebuild()
    con = db.connect(env.db_path)
    assert {(r["id"], r["vault"]) for r in con.execute(
        "SELECT id, vault FROM notes WHERE id=?", (SAME,))} == {(SAME, "personal")}
    assert [r["id"] for r in db.search_notes(con, "personalword")] == [SAME]
    assert {r[1] for r in _fts(con) if r[0] == SAME} == {"personal"}

    _write(env.work_vault_dir, SAME, "Walled sample", "walledword secret")
    mine.unlink()
    indexer.rebuild()
    con = db.connect(env.db_path)
    assert {(r["id"], r["vault"]) for r in con.execute(
        "SELECT id, vault FROM notes WHERE id=?", (SAME,))} == {(SAME, "work")}
    assert db.search_notes(con, "personalword") == []
    assert db.search_notes(con, "walledword") == []
    assert db.neighbors(con, SAME, vault="personal") == []


def test_the_rebuild_carries_each_notes_own_source_page(env):
    from ozu import db, indexer
    mine, walled = _both(env)
    con = db.connect(env.db_path)
    p1 = db.enqueue_page(con, "a" * 64, "x.pdf", "Inbox", 1, "a.png")
    p2 = db.enqueue_page(con, "b" * 64, "y.pdf", "Inbox", 1, "b.png")
    indexer.index_file(con, mine, source_page=p1)
    indexer.index_file(con, walled, vault="work", source_page=p2)
    con.commit()
    indexer.rebuild()
    con = db.connect(env.db_path)
    assert {r["vault"]: r["source_page"] for r in con.execute(
        "SELECT vault, source_page FROM notes WHERE id=?", (SAME,))} \
        == {"personal": p1, "work": p2}


# ---------- migration from the id-only key ----------

_OLD_NOTES = """
CREATE TABLE pages (id INTEGER PRIMARY KEY, sha256 TEXT UNIQUE NOT NULL,
    pdf_path TEXT NOT NULL, notebook TEXT NOT NULL, page_no INTEGER NOT NULL,
    image_path TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new', error TEXT,
    created_at REAL NOT NULL, processed_at REAL);
CREATE TABLE notes (
    id TEXT PRIMARY KEY, vault TEXT NOT NULL, path TEXT NOT NULL,
    title TEXT NOT NULL, topic TEXT NOT NULL, summary TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '', created TEXT NOT NULL,
    needs_review INTEGER NOT NULL DEFAULT 0,
    source_page INTEGER REFERENCES pages(id));
CREATE VIRTUAL TABLE notes_fts USING fts5(
    id UNINDEXED, title, body, tags, tokenize='porter unicode61');
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE actions (id INTEGER PRIMARY KEY,
    note_id TEXT NOT NULL REFERENCES notes(id), text TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
INSERT INTO pages (id, sha256, pdf_path, notebook, page_no, image_path, created_at)
    VALUES (7, 'abc', 'x.pdf', 'Inbox', 1, 'x.png', 0);
INSERT INTO notes VALUES ('20260101-sample', 'personal', '/v/20260101-sample.md',
    'Plain sample', 'shared', 'A sample.', 'shared', '2026-01-01', 0, 7);
INSERT INTO notes VALUES ('20260103-walled', 'work', '/w/20260103-walled.md',
    'Walled sample', 'shared', 'Walled.', '', '2026-01-03', 0, NULL);
INSERT INTO notes_fts VALUES ('20260101-sample', 'Plain sample', 'personalword', 'shared');
INSERT INTO notes_fts VALUES ('20260103-walled', 'Walled sample', 'walledword', '');
INSERT INTO meta VALUES ('indexed_head', 'deadbeef');
INSERT INTO meta VALUES ('mail_seeded', '1');
INSERT INTO actions (note_id, text, created) VALUES ('20260101-sample', 'water it', 1);
"""


def test_an_old_db_is_rekeyed_in_place_and_rebuilt_next_tick(tmp_path):
    import sqlite3
    from ozu import db
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(_OLD_NOTES)
    old.commit()
    actions_ddl = old.execute(
        "SELECT sql FROM sqlite_master WHERE name='actions'").fetchone()[0]
    old.close()

    con = db.connect(path)
    pk = sorted((r["pk"], r["name"]) for r in con.execute("PRAGMA table_info(notes)")
                if r["pk"])
    assert [n for _, n in pk] == ["id", "vault"]
    assert "vault" in {r["name"] for r in con.execute("PRAGMA table_info(notes_fts)")}
    # the derived rows came across, so the index is served until the rebuild
    rows = {r["id"]: (r["vault"], r["source_page"], r["claude"]) for r in
            con.execute("SELECT id, vault, source_page, claude FROM notes")}
    assert rows == {"20260101-sample": ("personal", 7, ""),
                    "20260103-walled": ("work", None, "")}
    assert [r["id"] for r in db.search_notes(con, "personalword")] == ["20260101-sample"]
    assert db.search_notes(con, "walledword") == []
    assert [r["id"] for r in db.search_notes(con, "walledword", vault="work")] \
        == ["20260103-walled"]
    # the next catch_up rebuilds, restoring any row an old collision evicted
    assert db.get_meta(con, "indexed_head") is None
    # ledgers untouched: rows, other meta keys, and the actions DDL itself
    assert [tuple(r) for r in con.execute("SELECT note_id, text FROM actions")] \
        == [("20260101-sample", "water it")]
    assert db.get_meta(con, "mail_seeded") == "1"
    assert con.execute("SELECT sql FROM sqlite_master WHERE name='actions'"
                       ).fetchone()[0] == actions_ddl
    con.close()

    # a second connect finds the new shape and leaves it be
    con = db.connect(path)
    db.set_meta(con, "indexed_head", "cafe")
    con.close()
    con = db.connect(path)
    assert db.get_meta(con, "indexed_head") == "cafe"
    assert con.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 2


def test_paper_names_only_the_personal_note_of_a_shared_id(env):
    """The digest's action list joined actions to notes on the id alone, so
    an action on a note whose id a walled note shares printed twice, once
    under the walled note's title."""
    import datetime as dt
    from ozu import brief, db, digest, indexer
    _both(env)
    indexer.rebuild()
    con = db.connect(env.db_path)
    db.add_action(con, SAME, "water the garden")
    assert [tuple(r) for r in digest.gather()["actions"]] \
        == [("water the garden", "Plain sample")]
    assert [a["text"] for a in brief._actions(con, dt.date.today())] == ["water the garden"]


def test_the_rekey_keeps_a_column_a_downstream_added(tmp_path, monkeypatch):
    """A fork that adds its own column to `notes` (in SCHEMA and in its own
    `_migrate`) keeps that column's values through the re-key, with no edit
    to the re-key itself: it copies every column both shapes have."""
    import sqlite3
    from ozu import db
    extra = "    extra TEXT NOT NULL DEFAULT '',\n"
    anchor = "    source_page INTEGER REFERENCES pages(id),\n    PRIMARY KEY (id, vault)"
    assert anchor in db.SCHEMA
    monkeypatch.setattr(db, "SCHEMA", db.SCHEMA.replace(anchor, extra + anchor))
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(_OLD_NOTES)
    old.execute("ALTER TABLE notes ADD COLUMN extra TEXT NOT NULL DEFAULT ''")
    old.execute("UPDATE notes SET extra='kept' WHERE id='20260101-sample'")
    old.commit()
    old.close()

    con = db.connect(path)
    assert {r["id"]: r["extra"] for r in con.execute("SELECT id, extra FROM notes")} \
        == {"20260101-sample": "kept", "20260103-walled": ""}
    con.close()
