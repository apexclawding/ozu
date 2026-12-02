"""The library: every document sent is a version of a thread, kept here.

The device cannot replace or delete a document it was sent, so the history
of what was sent cannot live on it. It lives here instead: every PDF that a
transport accepted, byte for byte, and every annotated copy that came back,
filed under a *thread* — the one document it is a version of. Docs:
`docs/library.md`.

**Threads.** A thread id is derived from what the ledger already knows
(`thread_id`): `edition-<date>-<morning|evening>` (an Extra adds its time),
a Build by its id `B-…` (each revision a version), a research brief
`research-<note id>`, a notebook `notebook-<name>`, any other kind
`<kind>-<name>`. The same function serves a fresh send, the back-fill and a
returning name, so the three can never disagree.

**Files first** (the vault's invariant 1, applied here). The store is

    <library>/<kind>/<thread>/thread.md
                              v1.pdf, v2.pdf, …          exactly what was sent
                              returns/<date>-<sha8>.pdf  what came back

and `thread.md`'s strict-YAML frontmatter lists the versions and returns.
Those files are the truth. The `delivered` ledger's `thread`/`version`
columns are derived from them (`reindex`), and so is everything the read
API returns. PDFs are immutable and never in git or the vault.

**Status in one place** (`verdicts`). Whether a delivered document is
live, superseded or finished — and so whether the delete list names it — is
decided here and nowhere else. The rules:

  - a Build revision is dead once a later revision exists, or once the Build
    is done or dropped (an `error` Build is kept — its page re-arms it);
  - an edition is dead once a newer edition has been delivered, so the two
    most recent are the ones on the device;
  - a research brief is dead after thirty days (it is in the vault and over
    MCP for good);
  - every document of a kind that no longer exists as its own document (a
    Mail, a Digest, a Build result, a simulated proposal) is dead on sight.

**The wall.** A walled name (a work-notebook prefix) or a thread whose
source note sits in the walled vault never becomes a thread and never
appears in the read API; a walled return is counted, never named or kept.
"""
from __future__ import annotations

import datetime as dt
import copy
import hashlib
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .config import brand, get_config, incoming_prefix_re
from . import okf

log = logging.getLogger("ozu.library")

SCHEMA_VERSION = 1
EDITION_KINDS = ("morning", "evening", "extra")
STATUSES = ("live", "superseded", "finished")
RESEARCH_KEEP_DAYS = 30
THREAD_FILE = "thread.md"
RETURNS = "returns"
WALLED_SEEN_LEN = 16
PAGES_SIDECAR = "v{n}.pages.json"

_BUILD_ID = re.compile(r"B-\d{6}-[0-9a-f]{4}")
_EDITION_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:\s+(\d{4}))?\s*$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_SLUG_MAX = 80


@dataclass(frozen=True)
class Ref:
    """One version of one thread, and where its exact bytes are."""
    kind: str          # library kind: the folder under the library
    thread: str
    version: int
    path: Path         # v<n>.pdf


# ---------------------------------------------------------------------------
# ids

def library_kind(kind: str) -> str:
    """The folder a ledger kind files under: the three editions share one."""
    return "edition" if kind in EDITION_KINDS else kind


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:_SLUG_MAX].rstrip("-") or "untitled"


def _bare(name: str, kind: str) -> str:
    """A device name without the brand (any configured prefix) and without
    the kind word that follows it: `Ozu Research 20260823-x` → `20260823-x`."""
    rest = re.sub(rf"^(?:{incoming_prefix_re()}|{re.escape(brand())})\s+", "",
                  name.strip(), count=1, flags=re.IGNORECASE)
    return re.sub(rf"^{re.escape(kind)}\b\s*", "", rest, count=1,
                  flags=re.IGNORECASE)


def thread_id(kind: str, name: str, build_id: str | None = None) -> str:
    """The stable id of the thread a document is a version of, from the
    ledger's own facts (kind, the name the device shows, the Build id).
    Ids are unique across kinds by construction, and safe as folder names."""
    if kind in EDITION_KINDS:
        m = _EDITION_DATE.search(name)
        if m:
            return f"edition-{m.group(1)}-{kind}" + (f"-{m.group(2)}" if m.group(2) else "")
        return f"edition-{_slug(_bare(name, kind))}-{kind}"
    bid = build_id or (m.group(0) if (m := _BUILD_ID.search(name)) else None)
    if kind in ("build", "simulate") and bid:
        return bid
    if kind == "result" and bid:
        return f"{bid}-result"
    if kind == "notebook":
        return f"notebook-{_slug(name)}"
    return f"{kind}-{_slug(_bare(name, kind))}"


def walled(name: str) -> bool:
    """A name the governance wall owns: it never becomes a thread."""
    return str(name).strip().lower().startswith(get_config().work_notebook_prefixes)


def _source_walled(con, source: str | None) -> bool:
    """True when the note a thread came from is in the walled vault. An id
    stored under both labels is walled too: which one a thread came from
    cannot be told from the id, and the wall fails closed."""
    if con is None or not source:
        return False
    return con.execute("SELECT 1 FROM notes WHERE id=? AND vault != 'personal'",
                       (source,)).fetchone() is not None


# ---------------------------------------------------------------------------
# files

def root() -> Path:
    return get_config().library_dir


def thread_dir(kind: str, thread: str) -> Path:
    if not (_SAFE_ID.match(thread) and _SAFE_ID.match(kind)):
        raise ValueError(f"not a library id: {kind!r}/{thread!r}")
    return root() / kind / thread


def find_thread(thread: str) -> Path | None:
    """The folder of a thread by id alone, whatever its kind."""
    if not _SAFE_ID.match(thread or ""):
        return None
    base = root()
    if not base.is_dir():
        return None
    for kind_dir in sorted(base.iterdir()):
        cand = kind_dir / thread
        if (cand / THREAD_FILE).is_file():
            return cand
    return None


# Parsed thread.md files, by path and (mtime, size, inode): a pass that reads
# every thread parses only those that changed. The cache holds what is on
# disk and nothing about the wall: visibility is decided at every read, from
# the db, never from here. Callers get a copy (`_apply` mutates).
_PARSED: dict[str, tuple[tuple, dict | None]] = {}


def _stat_key(path: Path) -> tuple | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def read_thread(folder: Path) -> dict | None:
    """A thread's frontmatter, or None when it is missing or not strict YAML
    (logged: a hand edit that broke it must be seen, not half-read)."""
    path = folder / THREAD_FILE
    key = _stat_key(path)
    if key is None:
        _PARSED.pop(str(path), None)
        return None
    hit = _PARSED.get(str(path))
    if hit is not None and hit[0] == key:
        return copy.deepcopy(hit[1])
    fm = _parse_thread(path)
    _PARSED[str(path)] = (key, fm)
    return copy.deepcopy(fm)


def _parse_thread(path: Path) -> dict | None:
    text = path.read_text()
    err = okf.strict_error(text)
    if err:
        log.warning("library: %s: %s", path, err)
        return None
    fm, _ = okf.parse_frontmatter(text)
    fm.setdefault("versions", [])
    fm.setdefault("returns", [])
    return fm


def _thread_files() -> list[Path]:
    base = root()
    if not base.is_dir():
        return []
    return sorted(base.glob(f"*/*/{THREAD_FILE}"))


def _all_threads() -> list[tuple[Path, dict]]:
    out = []
    for path in _thread_files():
        fm = read_thread(path.parent)
        if fm is not None:
            out.append((path.parent, fm))
    return out


def _inside(folder: Path, rel) -> Path | None:
    """`rel` under `folder`, or None when it leaves it (a `../`, an absolute
    path, a symlink pointing out). A hand-written thread.md names files; the
    read side never follows one outside its own thread folder."""
    try:
        base = folder.resolve()
        p = (folder / str(rel)).resolve()
        p.relative_to(base)
    except (ValueError, OSError):
        return None
    return p if p != base else None


_ORDER = ("schema", "id", "kind", "title", "source", "status", "created",
          "updated", "versions", "returns", "walled_returns", "walled_seen")


def _write_thread(folder: Path, fm: dict) -> None:
    """Atomically, in a fixed key order; unknown keys are kept (after the
    known ones), so a later agent can add fields without this losing them."""
    fields = {k: fm[k] for k in _ORDER if k in fm}
    fields.update({k: v for k, v in fm.items() if k not in fields})
    if not fields.get("walled_returns"):
        fields.pop("walled_returns", None)
    if not fields.get("walled_seen"):
        fields.pop("walled_seen", None)
    body = (f"\n# {fields.get('title') or fields['id']}\n\n"
            "Written by the library (docs/library.md). The frontmatter is the\n"
            "record; the PDFs beside this file are never edited.\n")
    folder.mkdir(parents=True, exist_ok=True)
    _atomic(folder / THREAD_FILE, (okf.dump_frontmatter(fields) + body).encode())


def _atomic(dest: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _copy(src: Path, dest: Path) -> None:
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-")
    os.close(fd)
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# writing: versions and returns

def add_version(pdf: Path, *, kind: str, name: str | None = None,
                sent_on: str | None = None, build_id: str | None = None,
                source: str | None = None, origin: str = "sent",
                dedupe: bool = False, con=None, **extra) -> Ref | None:
    """File `pdf` as the next version of its thread and return where it is.

    `kind` is the ledger kind (`morning`, `build`, `research`, `notebook`…);
    `name` the name the device shows (default: the file stem); `source` the
    vault note it came from, used for the wall. `origin` says how the copy
    got here (`sent` by a transport, `backfill` from an old folder).
    `dedupe` returns the newest version instead of adding one when the bytes
    are identical to it — what a notebook export wants, and what a send
    does not (sending the same file twice is two deliveries). Extra keyword
    arguments (`rev=2`, `pages_changed=3`) are stored on the version as
    given; they must be scalars, because a version is one flat YAML item.

    Returns None, and files nothing, for a walled name or source."""
    bad = sorted(k for k, v in extra.items() if isinstance(v, (list, dict, set, tuple)))
    if bad:
        raise TypeError(f"version fields must be scalars, not {bad}")
    name = name or pdf.stem
    if walled(name) or _source_walled(con, source or build_id):
        log.info("library: a walled document was not filed")
        return None
    lk, tid = library_kind(kind), thread_id(kind, name, build_id)
    folder = thread_dir(lk, tid)
    today = dt.date.today().isoformat()
    sent_on = sent_on or today
    fm = read_thread(folder) or {
        "schema": SCHEMA_VERSION, "id": tid, "kind": lk, "source": source,
        "created": sent_on, "versions": [], "returns": []}
    sha = sha256_of(pdf)
    versions = fm["versions"]
    if dedupe and versions and versions[-1].get("sha256") == sha:
        n = int(versions[-1]["n"])
        return Ref(lk, tid, n, folder / f"v{n}.pdf")
    n = max((int(v["n"]) for v in versions), default=0) + 1
    folder.mkdir(parents=True, exist_ok=True)
    _copy(pdf, folder / f"v{n}.pdf")
    for v in versions:
        if v.get("status") == "live":
            v["status"] = "superseded"
    versions.append({"n": n, "name": name, "sent_on": sent_on, "sha256": sha,
                     "status": "live", "origin": origin,
                     **{k: v for k, v in extra.items() if v is not None}})
    fm.update(title=name, status="live", updated=sent_on)
    if source and not fm.get("source"):
        fm["source"] = source
    _write_thread(folder, fm)
    return Ref(lk, tid, n, folder / f"v{n}.pdf")


def file_return(thread: str, version: int | None, pdf: Path, *,
                received_on: str | None = None, name: str | None = None,
                is_walled: bool = False) -> Path | None:
    """Keep an annotated copy that came back, against the version it was
    annotated on (None when that is unknown). Idempotent on the bytes: the
    same file filed twice is one return. A walled return — `is_walled`, or a
    walled name — is counted on the thread and nothing else: no file, no
    name. Its count is idempotent on the bytes too, because `ingest` meets
    the same export on every tick: a short prefix of its hash goes in
    `walled_seen`, which identifies the bytes without keeping or naming
    anything. Returns the kept file, or None when nothing was kept."""
    folder = find_thread(thread)
    fm = read_thread(folder) if folder else None
    if fm is None:
        return None
    sha = sha256_of(pdf)
    if is_walled or (name and walled(name)):
        seen = [str(s) for s in fm.get("walled_seen") or []]
        if sha[:WALLED_SEEN_LEN] not in seen:
            fm["walled_seen"] = [*seen, sha[:WALLED_SEEN_LEN]]
            fm["walled_returns"] = int(fm.get("walled_returns") or 0) + 1
            _write_thread(folder, fm)
        return None
    for r in fm["returns"]:
        if r.get("sha256") == sha:
            return folder / r["file"]
    received_on = received_on or dt.date.today().isoformat()
    rel = f"{RETURNS}/{received_on}-{sha[:8]}.pdf"
    (folder / RETURNS).mkdir(parents=True, exist_ok=True)
    _copy(pdf, folder / rel)
    fm["returns"].append({"file": rel, "version": version,
                          "received_on": received_on, "sha256": sha,
                          "name": name})
    _write_thread(folder, fm)
    return folder / rel


def walled_pages(con, page_hashes) -> set[str]:
    """The page hashes, among `page_hashes`, whose page the wall owns: a
    note it produced is in the walled vault, or its image was kept there
    (a walled page that produced no note still leaves its image). Read from
    the `pages` ledger, the notes index and the walled vault's assets."""
    hashes = list(dict.fromkeys(page_hashes))
    if con is None or not hashes:
        return set()
    out: set[str] = set()
    assets = get_config().work_vault_dir / "assets"
    for i in range(0, len(hashes), 500):
        chunk = hashes[i:i + 500]
        marks = ",".join("?" * len(chunk))
        for r in con.execute(
                f"SELECT p.sha256, p.image_path, EXISTS (SELECT 1 FROM notes n"
                f" WHERE n.source_page = p.id AND n.vault != 'personal') AS w"
                f" FROM pages p WHERE p.sha256 IN ({marks})", chunk):
            if r["w"] or (assets.is_dir() and r["image_path"] and any(
                    assets.glob(f"*/{Path(r['image_path']).name}"))):
                out.add(r["sha256"])
    return out


# ---------------------------------------------------------------------------
# notebooks: every export of a notebook is a version of its thread

def _sidecar(folder: Path, n: int) -> dict | None:
    """`v<n>.pages.json`: the version's page hashes (`ingest._page_hash`, in
    page order) and the hashes of every export folded into it. Derived from
    `v<n>.pdf` and the raw exports, so it can be rebuilt; None when absent."""
    import json
    path = folder / PAGES_SIDECAR.format(n=n)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_sidecar(folder: Path, n: int, data: dict) -> None:
    import json
    _atomic(folder / PAGES_SIDECAR.format(n=n),
            (json.dumps(data, indent=1) + "\n").encode())


def _page_changes(pages: list[str], prev: list[str] | None
                  ) -> tuple[list[int], list[int]]:
    """(new, changed) page numbers, 1-based, of a version against the one
    before it. A page is unchanged when its hash is anywhere in the previous
    version (a page moved by an insertion is not new ink); otherwise it is
    new past the previous page count, changed within it. With no previous
    version every page is new."""
    prev = prev or []
    before = set(prev)
    new, changed = [], []
    for i, h in enumerate(pages, start=1):
        if h in before:
            continue
        (new if i > len(prev) else changed).append(i)
    return new, changed


def file_export(pdf: Path, *, name: str, page_hashes: list[str],
                arrived_on: str | None = None, con=None) -> Ref | None:
    """File one export of a notebook as the next version of
    `notebook-<slug>`, and return the version it is (or was folded into).

    An export is folded into the newest version, adding nothing, when its
    bytes are already a version or were folded before, or when its page
    hashes are the newest version's: a re-export that changed no page is
    the same notebook, whatever Amazon's footer and timestamps did to the
    bytes. Otherwise it becomes a version (`origin: export`, `sent_on` the
    day it arrived) with its page counts as scalars, and its page hashes go
    in the `v<n>.pages.json` sidecar beside it. Walled names return None.

    It reads the files only. It never touches `pages`, the dedup or the
    queue: the caller hands it the hashes it already computed."""
    if walled(name):
        return None
    tid = thread_id("notebook", name)
    folder = thread_dir("notebook", tid)
    sha = sha256_of(pdf)
    pages = [str(h) for h in page_hashes]
    fm = read_thread(folder)
    newest = None
    if fm is not None and fm["versions"]:
        for v in fm["versions"]:
            n = int(v["n"])
            side = _sidecar(folder, n) or {}
            if v.get("sha256") == sha or sha in (side.get("exports") or []):
                return Ref("notebook", tid, n, folder / f"v{n}.pdf")
        newest = max(int(v["n"]) for v in fm["versions"])
        side = _sidecar(folder, newest)
        if side is not None and side.get("pages") == pages:
            side["exports"] = [*(side.get("exports") or []), sha]
            _write_sidecar(folder, newest, side)
            return Ref("notebook", tid, newest, folder / f"v{newest}.pdf")
    prev = (_sidecar(folder, newest) or {}).get("pages") if newest else []
    new, changed = _page_changes(pages, prev) if prev is not None else (None, None)
    ref = add_version(pdf, kind="notebook", name=name, sent_on=arrived_on,
                      origin="export", dedupe=True, con=con,
                      page_count=len(pages),
                      new_count=None if new is None else len(new),
                      changed_count=None if changed is None else len(changed))
    if ref is not None and ref.version != newest:
        _write_sidecar(folder, ref.version, {"pages": pages, "exports": [sha]})
    return ref


def file_exports(con, exports) -> dict:
    """File many exports, oldest first by file mtime, so a notebook's
    versions number in the order its exports arrived. `exports` is
    [(pdf, notebook name, page hashes)]. Returns {exports, versions (added),
    folded, walled, failed, threads (ids that gained a version)}; one bad export never stops the rest."""
    rep = {"exports": 0, "versions": 0, "folded": 0, "walled": 0, "failed": 0,
           "threads": []}          # threads that gained a version
    keyed = []
    for pdf, name, hashes in exports:
        try:
            keyed.append((Path(pdf).stat().st_mtime, str(pdf), Path(pdf), name, hashes))
        except OSError:
            rep["failed"] += 1
    known: dict[Path, set[str]] = {}     # per thread: export hashes filed
    for mtime, _, pdf, name, hashes in sorted(keyed):
        rep["exports"] += 1
        if walled(name):
            rep["walled"] += 1
            continue
        try:
            folder = thread_dir("notebook", thread_id("notebook", name))
            if folder not in known:
                known[folder] = _export_shas(folder)
            sha = sha256_of(pdf)
            if sha in known[folder]:      # met on an earlier tick: one hash
                rep["folded"] += 1
                continue
            before = len((read_thread(folder) or {}).get("versions") or [])
            file_export(pdf, name=name, page_hashes=hashes, con=con,
                        arrived_on=dt.date.fromtimestamp(mtime).isoformat())
            after = len((read_thread(folder) or {}).get("versions") or [])
            known[folder].add(sha)
        except Exception:  # noqa: BLE001
            log.warning("library: could not file a notebook export",
                        exc_info=True)
            rep["failed"] += 1
            continue
        rep["versions" if after > before else "folded"] += 1
        if after > before and folder.name not in rep["threads"]:
            rep["threads"].append(folder.name)
    return rep


def _export_shas(folder: Path) -> set[str]:
    """Every export hash a notebook thread already accounts for: its
    versions' bytes and the exports folded into them."""
    fm = read_thread(folder)
    out: set[str] = set()
    for v in (fm or {}).get("versions") or []:
        out.add(str(v.get("sha256")))
        out.update(str(s) for s in (_sidecar(folder, int(v["n"])) or {})
                   .get("exports") or [])
    return out


def _unsettled(con, hashes: list[str]) -> bool:
    """True unless every page has been read or filed as blank: a page still
    queued, or one that failed, has not been through the wall yet."""
    want = list(dict.fromkeys(hashes))
    got: dict[str, str] = {}
    for i in range(0, len(want), 500):
        chunk = want[i:i + 500]
        got.update((r["sha256"], r["status"]) for r in con.execute(
            f"SELECT sha256, status FROM pages WHERE sha256 IN "
            f"({','.join('?' * len(chunk))})", chunk))
    return not want or any(got.get(h) not in ("processed", "skipped")
                           for h in want)


def _notebook_detail(folder: Path, versions: list[dict], con) -> None:
    """Add to each notebook version, in place, what its sidecar and the
    `pages` ledger know: `pages` (count), `new_pages` and `changed_pages`
    (page numbers against the version before), `notes` ({page number:
    [note ids]} for those pages, personal vault only) and `walled_pages`
    (a count). A walled page is never listed or linked, and a version that
    carries one has no `file`: its bytes hold the walled page.

    The wall fails closed. A version is served with its `file` only when
    every one of its pages has been read (or filed as blank) and none is
    walled: an export is filed the moment it is queued, before the vision
    pass has decided which vault its pages belong to, and a version without
    a sidecar cannot be checked at all. Such a version also gets none of
    the page keys (no sidecar) or keeps them (unread pages are simply not
    in `notes` yet)."""
    prev: list[str] | None = []        # [] before v1; None once unknown
    for v in versions:
        side = _sidecar(folder, v["n"])
        pages = [str(h) for h in side.get("pages") or []] if side else None
        if pages is None:
            v["file"] = None           # nothing to check the wall against
            prev = None
            continue
        if con is None or _unsettled(con, pages):
            v["file"] = None
        if prev is None:               # no version before to compare with
            prev = pages
            walled_set = walled_pages(con, pages)
            if walled_set:
                v["file"] = None
            continue
        new, changed = _page_changes(pages, prev)
        prev = pages
        walled_set = walled_pages(con, pages)
        bad = {i for i, h in enumerate(pages, start=1) if h in walled_set}
        new = [i for i in new if i not in bad]
        changed = [i for i in changed if i not in bad]
        notes: dict[int, list[str]] = {}
        want = {pages[i - 1]: i for i in (*new, *changed)}
        if con is not None and want:
            marks = ",".join("?" * len(want))
            for r in con.execute(
                    f"SELECT p.sha256, n.id FROM pages p JOIN notes n"
                    f" ON n.source_page = p.id WHERE n.vault = 'personal'"
                    f" AND p.sha256 IN ({marks}) ORDER BY n.id", list(want)):
                notes.setdefault(want[r["sha256"]], []).append(r["id"])
        v.update(pages=len(pages), new_pages=new, changed_pages=changed,
                 notes=dict(sorted(notes.items())), walled_pages=len(bad))
        if bad:
            v["file"] = None


# ---------------------------------------------------------------------------
# the ledger link: name → (thread, version), and back

_NAMES: tuple[tuple, dict[str, Ref]] | None = None


def _names() -> dict[str, Ref]:
    """Every version by its device name, from the files. A name sent more
    than once (an edition re-sent with --force) maps to its newest version.
    Built once and kept until a thread.md is added, removed or changed (the
    key is every file's mtime, size and inode, so it costs one stat each).
    The caller gets its own dict. It carries no wall: `resolve` and the read
    API apply that on every call."""
    global _NAMES
    files = _thread_files()
    sig = (str(root()), tuple((str(f), _stat_key(f)) for f in files))
    if _NAMES is not None and _NAMES[0] == sig:
        return dict(_NAMES[1])
    out: dict[str, Ref] = {}
    for path in files:
        fm = read_thread(path.parent)
        if fm is None:
            continue
        for v in fm["versions"]:
            n = int(v["n"])
            out[str(v.get("name"))] = Ref(str(fm["kind"]), str(fm["id"]), n,
                                          path.parent / f"v{n}.pdf")
    _NAMES = (sig, out)
    return dict(out)


def resolve(con, name: str, *, names: dict[str, Ref] | None = None
            ) -> Ref | None:
    """The version a returning document came from, by the name it came back
    under (a notebook name: Amazon's `  - Kindle (1)` suffix is stripped).
    Through the ledger first, then the files, then ignoring case — the
    device keeps the case a name was sent in, a hand-typed name may not.
    `ref.path` is the exact sent bytes. `names` is a `_names()` a caller
    resolving many names in one pass has already read."""
    from .ingest import _KINDLE_SUFFIX_RE
    stem = " ".join(_KINDLE_SUFFIX_RE.sub("", name).split())
    if walled(stem):
        return None
    row = con.execute("SELECT thread, version FROM delivered WHERE name=?",
                      (stem,)).fetchone() if con is not None else None
    if row is not None and row["thread"]:
        folder = find_thread(row["thread"])
        if folder is not None:
            n = int(row["version"])
            return Ref(folder.parent.name, row["thread"], n, folder / f"v{n}.pdf")
    names = _names() if names is None else names
    if stem in names:
        return names[stem]
    folded = {k.casefold(): v for k, v in names.items()}
    return folded.get(stem.casefold())


def sent_for(con, notebook: str, dirs) -> tuple[Path | None, Ref | None]:
    """The copy a returning document is compared with (D-09, D-11): the
    exact bytes of the version it resolves to, else today's folder search
    (`ink.sent_copy`) — the fallback for anything the library does not hold
    (a delivery not yet back-filled, a document another tool sent). Returns
    (path, ref); `ref` is None when nothing resolved. Never raises: a
    library that cannot be read must not change how ink is read."""
    from . import ink
    ref = None
    try:
        ref = resolve(con, notebook)
    except Exception:  # noqa: BLE001 — the folder search still answers
        log.warning("library: could not resolve a returning document; "
                    "using the folder search", exc_info=True)
    if ref is not None and ref.path.is_file():
        return ref.path, ref
    return ink.sent_copy(notebook, dirs), ref


def returned_shas() -> set[str]:
    """Every return already accounted for, kept or walled, by hash (a walled
    one by its `walled_seen` prefix): lets `ingest` pass over the exports it
    filed on an earlier tick without resolving them again."""
    out: set[str] = set()
    for _, fm in _all_threads():
        out.update(str(r.get("sha256")) for r in fm["returns"])
        out.update(str(s) for s in fm.get("walled_seen") or [])
    return out


def reindex(con) -> int:
    """Derive `delivered.thread`/`version` from the thread.md files, the
    way `ozu index` derives notes from the vault. Returns rows changed."""
    names = _names()
    changed = 0
    for r in con.execute("SELECT name, thread, version FROM delivered").fetchall():
        ref = names.get(r["name"])
        want = (ref.thread, ref.version) if ref else (None, None)
        if (r["thread"], r["version"]) != want:
            con.execute("UPDATE delivered SET thread=?, version=? WHERE name=?",
                        (*want, r["name"]))
            changed += 1
    con.commit()
    return changed


# ---------------------------------------------------------------------------
# status: the one place that decides what is finished with

def _tilde(path: Path) -> str:
    """A path as printed on paper: the user's home abbreviated to `~`."""
    home = Path.home()
    try:
        return "~/" + path.relative_to(home).as_posix()
    except ValueError:
        return str(path)


_REASON = {
    "mail": "an old {brand} Mail — everything on it is in the vault",
    "digest": "an old digest — the Markdown is in {digest_dir}",
    "result": "the Build is done — its report is in the Build note",
    "simulate": "a simulated proposal — nothing behind it",
}


def verdicts(con, today: dt.date) -> list[dict]:
    """Every delivered document, in delivery order, as {name, kind, status,
    reason, dead_on}: `reason` is None for a live one, and `status` is
    `live`, `superseded` (a newer version of the same thing reached the
    device) or `finished`. The rules are in the module docstring."""
    # rowid is delivery order: INSERT OR REPLACE gives a resent name a fresh
    # one, and two editions on one day (morning, evening) share `sent_on`
    rows = con.execute("SELECT rowid AS seq, * FROM delivered").fetchall()
    status = {r["id"]: r["status"] for r in
              con.execute("SELECT id, status FROM builds")}
    latest_rev: dict[str, int] = {}
    for r in rows:
        if r["kind"] == "build" and r["build_id"] and r["rev"]:
            latest_rev[r["build_id"]] = max(latest_rev.get(r["build_id"], 0),
                                            r["rev"])
    editions = sorted((r for r in rows if r["kind"] in EDITION_KINDS),
                      key=lambda r: r["seq"], reverse=True)
    newest = editions[0]["name"] if editions else None
    keep_research_after = (today - dt.timedelta(days=RESEARCH_KEEP_DAYS)).isoformat()

    out = []
    for r in rows:
        kind, reason, superseded = r["kind"], None, False
        if kind in EDITION_KINDS:
            if r["name"] != newest:
                reason, superseded = ("an earlier edition — its ink, if any, "
                                      "has been read"), True
        elif kind == "build":
            st = status.get(r["build_id"] or "")
            if st == "done":
                reason = "built — the result is in the edition that reported it"
            elif st == "dropped":
                reason = "dropped — nothing was executed"
            elif r["rev"] and r["rev"] < latest_rev.get(r["build_id"], 0):
                reason = f"superseded by r{latest_rev[r['build_id']]}"
                superseded = True
        elif kind == "research":
            if r["sent_on"] <= keep_research_after:
                reason = (f"a brief older than {RESEARCH_KEEP_DAYS} days — "
                          f"still in the vault and over MCP")
        else:
            reason = _REASON.get(kind, "no longer needed on the device").format(
                brand=brand(), digest_dir=_tilde(get_config().digest_dir))
        out.append({"name": r["name"], "kind": kind, "reason": reason,
                    "dead_on": r["dead_on"],
                    "status": "live" if reason is None else
                              "superseded" if superseded else "finished"})
    return out


def status(con, today: dt.date) -> dict[str, dict]:
    """`verdicts` keyed by the device name."""
    return {v["name"]: v for v in verdicts(con, today)}


def dead_documents(con, today: dt.date) -> list[dict]:
    """Every delivered document that is finished with, as {name, kind,
    reason, dead_on}, in delivery order — what the delete list prints."""
    return [{k: v[k] for k in ("name", "kind", "reason", "dead_on")}
            for v in verdicts(con, today) if v["reason"]]


def _apply(fm: dict, by_name: dict[str, dict]) -> bool:
    """Set each version's status from the verdicts, and the thread's from
    its newest version. A version the ledger does not know (a notebook
    export, or an older copy under a name re-sent since) is superseded
    unless it is the newest. Returns True when anything changed."""
    versions = fm["versions"]
    if not versions:
        return False
    last_of = {str(v.get("name")): int(v["n"]) for v in versions}
    newest = max(int(v["n"]) for v in versions)
    changed = False
    for v in versions:
        n, name = int(v["n"]), str(v.get("name"))
        if name in by_name and last_of[name] == n:
            st = by_name[name]["status"]
        else:
            st = "live" if n == newest else "superseded"
        if v.get("status") != st:
            v["status"], changed = st, True
    top = next(v for v in versions if int(v["n"]) == newest)["status"]
    if fm.get("status") != top:
        fm["status"], changed = top, True
    return changed


def refresh_status(con, today: dt.date) -> int:
    """Write the current verdicts into every thread.md whose status moved.
    The files carry a snapshot so they read on their own; `verdicts` stays
    the authority, and the read API re-applies it when given a db."""
    by_name = status(con, today)
    n = 0
    for folder, fm in _all_threads():
        if _apply(fm, by_name):
            _write_thread(folder, fm)
            n += 1
    return n


# ---------------------------------------------------------------------------
# reading: what the library page and the MCP tool use

def _visible(fm: dict, con) -> bool:
    names = [fm.get("title"), *(v.get("name") for v in fm["versions"])]
    if any(walled(n) for n in names if n):
        return False
    return not _source_walled(con, fm.get("source"))


def _view(folder: Path, fm: dict, by_name: dict, con=None) -> dict:
    _apply(fm, by_name)
    versions = []
    for v in fm["versions"]:
        n = int(v["n"])
        f = _inside(folder, f"v{n}.pdf")
        versions.append({**v, "n": n, "file": f.as_posix() if f else None})
    if fm.get("kind") == "notebook" and con is not None:
        _notebook_detail(folder, versions, con)
    returns = []
    for r in fm["returns"]:
        f = _inside(folder, r.get("file"))
        if f is None:
            log.warning("library: %s: a return names a file outside its "
                        "thread folder; ignored", folder.name)
            continue
        returns.append({**r, "file": f.as_posix()})
    return {"id": str(fm["id"]), "kind": str(fm["kind"]),
            "title": fm.get("title"), "source": fm.get("source"),
            "status": fm.get("status"), "created": fm.get("created"),
            "updated": fm.get("updated"), "versions": versions,
            "returns": returns,
            "walled_returns": int(fm.get("walled_returns") or 0)}


def _db(con):
    """The read API always consults the db: it is where the wall learns
    which notes are walled, and where statuses are decided."""
    if con is not None:
        return con
    from . import db
    return db.connect(get_config().db_path)


def list_threads(con=None, *, kind: str | None = None,
                 today: dt.date | None = None) -> list[dict]:
    """Every visible thread, newest first, without their versions' detail:
    {id, kind, title, status, updated, versions (count), returns (count),
    names (every device name, for a search), cover (the newest version's
    {file, sha256}: what the index draws)}. Nothing is read beyond the
    thread.md files and one `verdicts` pass.
    `kind` filters by library kind (`edition`, `build`, `notebook`…).
    Statuses are re-derived now (`verdicts`), not read from the snapshot."""
    con = _db(con)
    by_name = status(con, today or dt.date.today())
    out = []
    for folder, fm in _all_threads():
        if kind and fm.get("kind") != kind:
            continue
        if not _visible(fm, con):
            continue
        # a notebook's wall is per page, read from the db (`_notebook_detail`):
        # its newest version's file is None when it holds a walled page, and
        # the index must not draw a cover from it. Only notebooks pay for it.
        t = _view(folder, fm, by_name, con if fm.get("kind") == "notebook" else None)
        newest = max(t["versions"], key=lambda v: v["n"], default=None)
        out.append({k: t[k] for k in ("id", "kind", "title", "status",
                                      "updated")}
                   | {"versions": len(t["versions"]),
                      "returns": len(t["returns"]),
                      "names": [str(v["name"]) for v in t["versions"]
                                if v.get("name")],
                      "cover": ({"file": newest.get("file"),
                                 "sha256": newest.get("sha256")}
                                if newest else None)})
    out.sort(key=lambda t: (str(t["updated"] or ""), t["id"]), reverse=True)
    return out


def get_thread(thread: str, con=None, *,
               today: dt.date | None = None,
               by_name: dict | None = None) -> dict | None:
    """One visible thread in full: its versions (n, name, sent_on, sha256,
    status, origin, file …) oldest first, its returns (file, version,
    received_on, sha256, name) and the count of walled returns. A notebook
    version also carries `pages`, `new_pages`, `changed_pages`, `notes`
    and `walled_pages` (`_notebook_detail`). None for an unknown, malformed
    or walled id. `by_name` is a `status()` a caller reading many threads
    has already computed."""
    folder = find_thread(thread)
    fm = read_thread(folder) if folder else None
    if fm is None:
        return None
    con = _db(con)
    if not _visible(fm, con):
        return None
    if by_name is None:
        by_name = status(con, today or dt.date.today())
    return _view(folder, fm, by_name, con)


# ---------------------------------------------------------------------------
# back-fill: the documents sent before the library existed

MISSING_NO_FILE = "no PDF by that name in any source folder"
MISSING_WALLED = "walled: never filed"


def _locate(name: str, sources) -> Path | None:
    for d in sources:
        cand = Path(d) / f"{name}.pdf"
        if cand.is_file():
            return cand
    return None


def _file_rows(con, rows, *, dry_run: bool, filed: dict[str, Ref]) -> dict:
    """File each ledger row's PDF from the source folders, unless the
    library already has a version by that name."""
    sources = get_config().library_sources
    report = {"rows": 0, "resolved": 0, "already": 0, "missing": {}}
    for r in rows:
        report["rows"] += 1
        name = r["name"]
        if name in filed:
            report["already"] += 1
            continue
        if walled(name):
            report["missing"].setdefault(MISSING_WALLED, []).append(name)
            continue
        src = _locate(name, sources)
        if src is None:
            report["missing"].setdefault(MISSING_NO_FILE, []).append(name)
            continue
        report["resolved"] += 1
        if dry_run:
            continue
        ref = add_version(src, kind=r["kind"], name=name, sent_on=r["sent_on"],
                          build_id=r["build_id"], rev=r["rev"],
                          origin="backfill", con=con)
        if ref is not None:
            filed[name] = ref
    return report


def backfill(con, *, dry_run: bool = False) -> dict:
    """File every `delivered` row's PDF into the library, once. It copies —
    the source folders are never changed — and it is idempotent: a row whose
    name the library already holds is counted as `already`. Rows are taken
    in delivery order, so a thread's versions are numbered as they were
    sent. Returns {rows, resolved, already, missing: {reason: [names]}};
    `resolved` counts the rows filed by this run (or, dry, that would be)."""
    rows = con.execute("SELECT rowid AS seq, * FROM delivered ORDER BY seq").fetchall()
    report = _file_rows(con, rows, dry_run=dry_run, filed=dict(_names()))
    if not dry_run:
        reindex(con)
        refresh_status(con, dt.date.today())
    return report


def backfill_thread(con, thread: str, *, skip: str) -> int:
    """File the earlier deliveries of one thread before a new version is
    added to it, so a thread whose history predates the library still
    numbers its versions in delivery order. `skip` is the name being sent
    now: its old file may already be overwritten by the new one."""
    rows = [r for r in con.execute(
                "SELECT rowid AS seq, * FROM delivered WHERE thread IS NULL"
                " ORDER BY seq").fetchall()
            if r["name"] != skip
            and thread_id(r["kind"], r["name"], r["build_id"]) == thread]
    if not rows:
        return 0
    filed = dict(_names())
    report = _file_rows(con, rows, dry_run=False, filed=filed)
    for r in rows:
        if (ref := filed.get(r["name"])) is not None:
            con.execute("UPDATE delivered SET thread=?, version=? WHERE name=?",
                        (ref.thread, ref.version, r["name"]))
    con.commit()
    return report["resolved"]
