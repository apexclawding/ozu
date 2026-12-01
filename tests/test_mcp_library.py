"""The `library` MCP tool (docs/library.md): threads, versions and returns as
text. Pinned: it is a read tool; the wall hides walled threads from the list,
from a query and from a direct lookup, with the same answer as an unknown id;
it never returns a PDF or an absolute path; and calling it writes nothing."""
import importlib
import json
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

WALLED_NOTE = "20260902-walled-note"


@pytest.fixture()
def lib(tmp_path, monkeypatch):
    monkeypatch.setenv("OZU_HOME", str(tmp_path / "ozu"))
    monkeypatch.setenv("OZU_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("OZU_WORK_VAULT_DIR", str(tmp_path / "work-vault"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.delenv("OZU_ALLOW_WORK_MCP", raising=False)
    import ozu.config as config
    config._config = None
    import ozu.db
    importlib.reload(ozu.db)
    import ozu.mcp_server as mod
    importlib.reload(mod)
    from ozu import db, library
    con = db.connect(config.get_config().db_path)
    db.upsert_note(con, note_id=WALLED_NOTE, vault="work", path="/x/w.md", title="t",
                   topic="t", summary="s", tags=[], created="2026-09-01", body="b",
                   needs_review=False, source_page=None)
    con.commit()

    def pdf(name, body=None):
        p = tmp_path / "src" / f"{name}.pdf"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"%PDF-1.4\n" + (body or name).encode())
        return p

    library.add_version(pdf("Ozu Build r1 - Alpha (B-260901-aaaa)"), kind="build",
                        build_id="B-260901-aaaa", sent_on="2026-09-01", rev=1, con=con)
    library.add_version(pdf("Ozu Build r2 - Alpha (B-260901-aaaa)"), kind="build",
                        build_id="B-260901-aaaa", sent_on="2026-09-03", rev=2, con=con)
    library.file_return("B-260901-aaaa", 1, pdf("back", "annotated"), received_on="2026-09-04")
    # a notebook through the real export path: v1 has two pages, v2 changes
    # page 2 and adds page 3, whose note lives in the personal vault; v3 adds
    # a page whose note is walled
    db.upsert_note(con, note_id="20260906-ok", vault="personal", path="/x/o.md", title="t",
                   topic="t", summary="s", tags=[], created="2026-09-06", body="b",
                   needs_review=False,
                   source_page=db.enqueue_page(con, "h3", "/x.pdf", "Zeta", 3, "/x.png",
                                               kind="annotation"))
    db.upsert_note(con, note_id=WALLED_NOTE + "2", vault="work", path="/x/w2.md", title="t",
                   topic="t", summary="s", tags=[], created="2026-09-07", body="b",
                   needs_review=False,
                   source_page=db.enqueue_page(con, "h4", "/x.pdf", "Zeta", 4, "/x.png",
                                               kind="annotation"))
    for h in ("h1", "h2", "h2b"):
        db.enqueue_page(con, h, "/x.pdf", "Zeta", 1, "/x.png", status="processed")
    # every page has been read: only then is a version's file served
    con.execute("UPDATE pages SET status='processed'")
    con.commit()
    for day, hs in (("2026-09-05", ["h1", "h2"]), ("2026-09-06", ["h1", "h2b", "h3"]),
                    ("2026-09-07", ["h1", "h2b", "h3", "h4"])):
        library.file_export(pdf("zeta-" + day), name="Zeta", page_hashes=hs,
                            arrived_on=day, con=con)
    # a thread whose note is walled is never filed at all
    library.add_version(pdf("Ozu Research walled"), kind="research", source=WALLED_NOTE,
                        sent_on="2026-09-02", con=con)
    return mod, library, con


def test_it_is_a_read_tool_and_registers_once(lib):
    mod, _, _ = lib
    assert "library" in mod.READ_TOOLS
    server = mod.build_server()
    assert mod._access(server)["library"] == "read"
    mod.check_tools_classified(server)
    with pytest.raises(ValueError):
        mod.register_tool(server, mod.library, access="read")


def test_list_filters_and_caps(lib):
    mod, _, _ = lib
    out = mod.library()
    ids = {t["id"] for t in out["threads"]}
    assert ids == {"B-260901-aaaa", "notebook-zeta"} and out["count"] == 2
    t = next(t for t in out["threads"] if t["id"] == "B-260901-aaaa")
    assert t["versions"] == 2 and t["returns"] == 1 and t["kind"] == "build"
    assert [t["id"] for t in mod.library(kind="notebook")["threads"]] == ["notebook-zeta"]
    assert [t["id"] for t in mod.library(query="ALPHA")["threads"]] == ["B-260901-aaaa"]
    assert mod.library(query="nothing-like-this")["threads"] == []
    out = mod.library(limit=1)
    assert len(out["threads"]) == 1 and out["truncated"]
    assert len(mod.library(limit=-5)["threads"]) == 1       # floor of 1
    assert mod.library(limit=10**6)["count"] == 2           # capped, not an error


def test_thread_detail_has_versions_returns_and_no_absolute_paths(lib, tmp_path):
    mod, _, _ = lib
    t = mod.library(thread="B-260901-aaaa")
    assert [v["n"] for v in t["versions"]] == [1, 2]
    assert [v["rev"] for v in t["versions"]] == [1, 2]
    assert t["versions"][0]["sent_on"] == "2026-09-01"
    assert t["versions"][0]["status"] == "superseded"
    [r] = t["returns"]
    assert r["version"] == 1 and r["received_on"] == "2026-09-04" and len(r["sha"]) == 8
    text = json.dumps(t)
    assert str(tmp_path) not in text and "/home" not in text
    assert t["versions"][0]["file"] == "build/B-260901-aaaa/v1.pdf"
    nb = mod.library(thread="notebook-zeta")
    v1, v2, v3 = nb["versions"]
    assert (v1["pages"], v1["new_pages"], v1["changed_pages"]) == (2, [1, 2], [])
    assert (v2["pages"], v2["new_pages"], v2["changed_pages"]) == (3, [3], [2])
    assert v2["notes"] == {"3": ["20260906-ok"]}            # string keys, as in JSON
    assert v2["walled_pages"] == 0 and v2["file"] == "notebook/notebook-zeta/v2.pdf"
    assert "rev" not in v2                                  # absent keys are absent
    assert not ({"pages_new", "pages_changed", "note_ids"} & set(v2))
    # the version that holds a walled page: no path, no page, no note
    assert v3["file"] is None and v3["walled_pages"] == 1
    assert v3["new_pages"] == [] and v3["notes"] == {}
    assert WALLED_NOTE not in json.dumps(nb)
    json.dumps(nb)


def test_unknown_malformed_and_walled_threads_answer_alike(lib, tmp_path):
    mod, library, con = lib
    # a thread that existed, then its note moved behind the wall
    from ozu import db
    db.upsert_note(con, note_id="20260903-later", vault="personal", path="/x/l.md", title="t",
                   topic="t", summary="s", tags=[], created="2026-09-01", body="b",
                   needs_review=False, source_page=None)
    p = tmp_path / "src" / "Ozu Research later.pdf"
    p.write_bytes(b"%PDF-1.4\nlater")
    ref = library.add_version(p, kind="research", source="20260903-later", con=con)
    assert ref and mod.library(thread=ref.thread).get("id") == ref.thread
    db.upsert_note(con, note_id="20260903-later", vault="work", path="/x/l.md", title="t",
                   topic="t", summary="s", tags=[], created="2026-09-01", body="b",
                   needs_review=False, source_page=None)
    con.commit()
    walled = mod.library(thread=ref.thread)
    unknown = mod.library(thread="research-nope")
    assert set(walled) == {"error"} and walled["error"].replace(ref.thread, "X") \
        == unknown["error"].replace("research-nope", "X")
    assert mod.library(thread="../../etc")["error"].endswith("not found.")
    assert ref.thread not in json.dumps(mod.library())
    assert ref.thread not in json.dumps(mod.library(query="later"))
    assert ref.thread not in json.dumps(mod.library(kind="research"))


def test_a_walled_name_is_invisible_everywhere(lib, tmp_path):
    mod, library, con = lib
    from ozu.config import get_config
    prefix = get_config().work_notebook_prefixes[0]
    folder = library.thread_dir("notebook", "notebook-hidden")
    folder.mkdir(parents=True)
    from ozu import okf
    (folder / "thread.md").write_text(okf.dump_frontmatter({
        "schema": 1, "id": "notebook-hidden", "kind": "notebook",
        "title": f"{prefix}Hidden", "status": "live", "created": "2026-09-01",
        "updated": "2026-09-06",
        "versions": [{"n": 1, "name": f"{prefix}Hidden", "sent_on": "2026-09-06",
                      "sha256": "0" * 64, "status": "live", "origin": "sent"}],
        "returns": []}) + "\n")
    assert "hidden" not in json.dumps(mod.library()).lower()
    assert "hidden" not in json.dumps(mod.library(query="hidden")).lower()
    assert "error" in mod.library(thread="notebook-hidden")


def test_calling_it_writes_nothing(lib):
    mod, _, _ = lib
    from ozu.config import get_config
    cfg = get_config()

    def snapshot(root):
        return {p.relative_to(root).as_posix(): (p.stat().st_mtime_ns, p.read_bytes())
                for p in sorted(root.rglob("*")) if p.is_file()}
    lib_before = snapshot(cfg.library_dir)
    home_before = snapshot(cfg.db_path.parent)
    mod.library(); mod.library(kind="build", query="alpha")
    mod.library(thread="B-260901-aaaa"); mod.library(thread="nope")
    assert snapshot(cfg.library_dir) == lib_before
    assert snapshot(cfg.db_path.parent) == home_before


def test_oauth_session_may_call_it_and_startup_check_passes(tmp_path, monkeypatch):
    import test_mcp_oauth as t
    e = t.make_env(tmp_path, monkeypatch)
    e.srv.check_tools_classified(e.server)
    assert e.srv._access(e.server)["library"] == "read"


def test_query_matches_device_names_without_opening_a_thread(lib, monkeypatch):
    """The listing already carries every device name: a query opens no thread
    (it was one full read per thread), and the helper fields stay internal."""
    mod, _, _ = lib
    from ozu import library

    def boom(*a, **k):
        raise AssertionError("query must not open threads")
    monkeypatch.setattr(library, "get_thread", boom)
    out = mod.library(query="alpha")
    assert [t["id"] for t in out["threads"]] == ["B-260901-aaaa"]
    assert not {"names", "cover"} & set(out["threads"][0])
