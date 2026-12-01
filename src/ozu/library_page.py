"""The library page: a static, offline site over the library (docs/library.md).

The device cannot show history, so this is where it is read. `build()` writes
a self-contained site (HTML and one CSS file, no script, nothing fetched from
elsewhere) from the library's read API and the db, read-only:

    <out>/index.html           threads by kind, newest first, a cover each
    <out>/sweep.html           finished documents probably still on the device
    <out>/style.css
    <out>/t/<thread>.html      versions, newest first; each returned copy
                               shown as the pages that carry fresh ink
    <out>/img/<key>.jpg        covers and ink overlays, named by content
    <out>/files/<thread>/...   the PDFs (hard-linked from the library when the
                               volumes allow, copied otherwise)
    <out>/.cache/*.json        what was already worked out, by content

Four rules the code is built around.

**No model call, and nothing that is not in a file or the db** (invariant 11b:
a page that makes no model call cannot be broken by an auth failure). The ink
overlay is `ink._fresh` on the returned page against the same page of the
sent version, the very function that decides which pages the reader reads, so
the page cannot disagree with the pipeline about what is fresh ink.

**The wall is the read API's, and then ours.** Only threads the read API
returns are written. Beyond that, a page whose notes sit in the walled vault
is dropped from every list, count and thumbnail without a word, and only
notes of the personal vault are ever named.

**What is not knowable is left out.** What a returned copy did is read from
exact links only: a page's content hash (`ingest._page_hash`, the ledger's
own) finds its `pages` row, its row finds the notes filed from it
(`notes.source_page`), their `actions` the actions. Nothing links a ✓ receipt
to the copy it was drawn on, so receipts are not shown. A Build thread shows
the Build's own row and its `build_events` lines.

**A rebuild with nothing new writes nothing.** Images and comparisons are
named and cached by the sha of the bytes they come from; every output file is
compared with what is on disk and replaced only when it differs, and
the pages carry no build date. `refresh()` is the same build limited to some
threads: the hook a send or a return calls.

Paths: every file name here is a validated thread id, a version number or a
fixed pattern; every piece of text from a document is escaped.
"""
from __future__ import annotations

import datetime as dt
import html
import fcntl
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import fitz  # PyMuPDF
import numpy as np

from . import ink, library
from .config import get_config

log = logging.getLogger("ozu.library_page")

# Bump to make every cached image and comparison be made again.
SCHEME = "1"

COVER_W = 168            # px: page 1 of a version, for the index and the rows
OVERLAY_W = 330          # px: a page with ink, for a returned copy
HIGHLIGHT = (214, 66, 28)   # the ink, over a faded page
FADE = 0.22              # how much of the page's own print survives
GROW = 2                 # px at 110 DPI the ink is thickened by, to survive shrinking

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.pdf$")

# Threads with history first; the editions, one per morning and evening and
# most with a single version, come last and are folded (`EDITIONS_FULL`).
KIND_ORDER = [("build", "Builds"), ("notebook", "Notebooks"),
              ("research", "Research")]
EDITION = "edition"
EDITIONS_FULL = 14       # the newest editions listed in full; older ones by month
LOCK_NAME = ".build.lock"
BUILD_WAIT = 300.0       # s a manual `build` waits for another build to finish
OTHER = "Other"


@dataclass
class Report:
    written: list[str] = field(default_factory=list)
    unchanged: int = 0
    removed: list[str] = field(default_factory=list)
    images_made: int = 0
    threads: int = 0

    def line(self) -> str:
        return (f"{self.threads} thread(s): {len(self.written)} file(s) written, "
                f"{self.unchanged} unchanged, {len(self.removed)} removed, "
                f"{self.images_made} image(s) made")


# ---------------------------------------------------------------------------
# writing, quietly

class _Site:
    """The output folder. Every write goes through here so that "nothing
    changed" is a property of one function: bytes equal to what is on disk
    are not written, and every path that is produced is remembered, so a full
    build can remove what it did not produce."""

    def __init__(self, root: Path, report: Report):
        self.root, self.rep = root, report
        self.keep: set[str] = set()

    def path(self, rel: str) -> Path:
        p = (self.root / rel).resolve()
        if self.root.resolve() not in p.parents:
            raise ValueError(f"outside the site: {rel!r}")
        return p

    def put(self, rel: str, data: bytes) -> None:
        self.keep.add(rel)
        p = self.path(rel)
        if p.is_file() and p.read_bytes() == data:
            self.rep.unchanged += 1
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, p)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        self.rep.written.append(rel)

    def has(self, rel: str) -> bool:
        self.keep.add(rel)
        return self.path(rel).is_file()

    def link(self, rel: str, src: Path) -> bool:
        """A PDF of the library, by hard link where the volume allows and by
        copy where not. PDFs are immutable, so a file of the same size is the
        same file."""
        self.keep.add(rel)
        dest = self.path(rel)
        try:
            if dest.is_file():
                if os.path.samefile(dest, src) or dest.stat().st_size == src.stat().st_size:
                    self.rep.unchanged += 1
                    return True
            dest.parent.mkdir(parents=True, exist_ok=True)
            # a name of its own: two builds linking one file must not share it
            tmp = dest.with_name(f".tmp-{uuid.uuid4().hex}-{dest.name}")
            try:
                try:
                    os.link(src, tmp)
                except OSError:
                    shutil.copyfile(src, tmp)
                os.replace(tmp, dest)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        except OSError:
            log.warning("library page: cannot publish %s", src.name, exc_info=True)
            return False
        self.rep.written.append(rel)
        return True

    def prune(self, managed: tuple[str, ...]) -> None:
        for top in managed:
            base = self.root / top
            if not base.is_dir():
                continue
            for p in sorted(base.rglob("*"), reverse=True):
                rel = p.relative_to(self.root).as_posix()
                if p.is_file() and rel not in self.keep:
                    p.unlink()
                    self.rep.removed.append(rel)
                elif p.is_dir() and not any(p.iterdir()):
                    p.rmdir()


# ---------------------------------------------------------------------------
# images

def _jpeg(rgb: np.ndarray) -> bytes:
    h, w, _ = rgb.shape
    pix = fitz.Pixmap(fitz.csRGB, w, h, np.ascontiguousarray(rgb).tobytes(), False)
    return pix.tobytes("jpeg", jpg_quality=82)


def _cover_bytes(pdf: Path) -> tuple[bytes, int, int] | None:
    """Page 1 of a PDF at COVER_W wide, or None when it will not open."""
    try:
        with fitz.open(pdf) as doc:
            page = doc[0]
            s = COVER_W / page.rect.width
            pix = page.get_pixmap(matrix=fitz.Matrix(s, s), colorspace=fitz.csRGB)
            return pix.tobytes("jpeg", jpg_quality=82), pix.width, pix.height
    except Exception:
        log.info("library page: no cover for %s", pdf.name)
        return None


def _shrink(a: np.ndarray, f: int) -> np.ndarray:
    h, w = a.shape[:2]
    a = a[:h - h % f, :w - w % f]
    return a.reshape(a.shape[0] // f, f, a.shape[1] // f, f).mean(axis=(1, 3))


def _overlay(base: np.ndarray, fresh: np.ndarray) -> np.ndarray:
    """The returned page, faded, with the fresh ink in the highlight colour.
    `fresh` is the mask `ink._fresh` found, thickened so that a pen stroke is
    still a stroke after the page is shrunk to thumbnail size."""
    f = max(1, int(round(base.shape[1] / OVERLAY_W)))
    mask = np.zeros(base.shape, bool)
    mask[:fresh.shape[0], :fresh.shape[1]] = ink._dilate(fresh, GROW)
    gray = 255.0 - (255.0 - base.astype(np.float32)) * FADE
    g, m = _shrink(gray, f), np.clip(_shrink(mask.astype(np.float32), f) * 1.6, 0, 1)
    out = np.empty(g.shape + (3,), np.float32)
    for c in range(3):
        out[..., c] = g * (1 - m) + HIGHLIGHT[c] * m
    return out.astype(np.uint8)


# ---------------------------------------------------------------------------
# what is worked out from the PDFs, cached by their content

class _Cache:
    def __init__(self, site: _Site):
        self.site = site

    def get(self, name: str) -> dict | None:
        rel = f".cache/{name}.json"
        self.site.keep.add(rel)
        p = self.site.path(rel)
        try:
            return json.loads(p.read_text()) if p.is_file() else None
        except (OSError, ValueError):
            return None

    def put(self, name: str, data: dict) -> None:
        self.site.put(f".cache/{name}.json",
                      json.dumps(data, sort_keys=True).encode())


def _return_ink(site: _Site, cache: _Cache, ledger: "_Ledger", ret_pdf: Path,
                ret_sha: str, sent_pdf: Path, sent_sha: str) -> dict | None:
    """Which pages of a returned copy carry fresh ink, against the same pages
    of the version it was annotated on, with an overlay image of each.
    {sent_pages, ret_pages, inked: [{n, px, img, w, h, hash}], other: [n]}
    where `other` are pages that could not be compared (no counterpart, or
    the two do not line up: that is a document re-typeset, not handwriting).
    None when the two cannot be compared at all. A page the wall owns is
    left out entirely: no image, no entry, no count."""
    key = f"ink-{ret_sha[:16]}-{sent_sha[:16]}-{SCHEME}"
    got = cache.get(key)
    if got is not None:
        owned = ledger.about([p["hash"] for p in got.get("inked", [])])["walled"]
        if all(site.has(p["img"]) for p in got.get("inked", [])
               if p["hash"] not in owned):
            return got
    out: dict | None = None
    try:
        with fitz.open(sent_pdf) as a, fitz.open(ret_pdf) as b:
            out = {"sent_pages": a.page_count, "ret_pages": b.page_count,
                   "inked": [], "other": []}
            from .ingest import DPI as HASH_DPI, _page_hash
            for n in range(b.page_count):
                if n >= a.page_count:
                    out["other"].append(n + 1)
                    continue
                A, B = ink._gray(a[n]), ink._gray(b[n])
                h = min(A.shape[0], B.shape[0]) * int(ink.KEEP * 100) // 100
                w = min(A.shape[1], B.shape[1])
                if h < 200 or w < 200:
                    return None
                fresh = ink._fresh(A[:h, :w], B[:h, :w])
                px = int(fresh.sum())
                if px > ink.MAX_FRACTION * h * w:
                    out["other"].append(n + 1)
                    continue
                if px <= ink.LARGEST_ARTEFACT:
                    continue
                img = _overlay(B, fresh)
                name = f"img/ov-{ret_sha[:16]}-{sent_sha[:12]}-p{n + 1}-{SCHEME}.jpg"
                h_ = _page_hash(b[n].get_pixmap(dpi=HASH_DPI))
                if h_ in ledger.about([h_])["walled"]:
                    continue    # not shown, not counted, not cached
                site.put(name, _jpeg(img))
                site.rep.images_made += 1
                out["inked"].append({
                    "n": n + 1, "px": px, "img": name,
                    "w": img.shape[1], "h": img.shape[0], "hash": h_})
    except Exception:
        log.warning("library page: could not compare %s with %s",
                    ret_pdf.name, sent_pdf.name, exc_info=True)
        return None
    cache.put(key, out)
    return out


# ---------------------------------------------------------------------------
# what the db knows about a page, exactly

class _Ledger:
    """Read-only lookups by page hash. A page is *walled* when any note filed
    from it is not in the personal vault, or its image was kept in the walled
    vault (`library.walled_pages`); such a page is not shown, counted or
    named, and a page that cannot be looked up is treated as walled. Only
    personal notes are ever returned."""

    def __init__(self, con):
        self.con = con

    def about(self, hashes: list[str]) -> dict:
        """{walled: set(hash), notes: {hash: [(id, title)]},
        actions: {note id: (open, done)}} for the given page hashes."""
        out = {"walled": set(), "notes": {}, "actions": {}}
        if self.con is None or not hashes:
            return out
        try:
            rows = []
            for i in range(0, len(hashes), 400):
                part = hashes[i:i + 400]
                rows += self.con.execute(
                    "SELECT p.sha256 AS h, n.id AS id, n.title AS title,"
                    " n.vault AS vault FROM pages p JOIN notes n"
                    " ON n.source_page=p.id WHERE p.sha256 IN (%s) ORDER BY n.id"
                    % ",".join("?" * len(part)), part).fetchall()
            for r in rows:
                if r["vault"] != "personal":
                    out["walled"].add(r["h"])
            # the library's own test as well: a walled page that left only
            # its image behind (no note row) is walled here too
            out["walled"] |= library.walled_pages(self.con, hashes)
            for r in rows:
                if r["h"] not in out["walled"]:
                    out["notes"].setdefault(r["h"], []).append((r["id"], r["title"]))
            ids = sorted({i for v in out["notes"].values() for i, _ in v})
            for i in range(0, len(ids), 400):
                part = ids[i:i + 400]
                for r in self.con.execute(
                        "SELECT note_id, SUM(done=0) AS o, SUM(done=1) AS d"
                        " FROM actions WHERE note_id IN (%s) GROUP BY note_id"
                        % ",".join("?" * len(part)), part):
                    out["actions"][r["note_id"]] = (int(r["o"] or 0), int(r["d"] or 0))
        except Exception:
            # the wall fails closed: a page we cannot look up is not shown
            log.warning("library page: ledger lookup failed", exc_info=True)
            return {"walled": set(hashes), "notes": {}, "actions": {}}
        return out

    def titled(self, ids: list[str]) -> tuple[list[tuple], dict]:
        """([(id, title)], {id: (open, done)}) for personal-vault note ids."""
        if self.con is None or not ids:
            return [], {}
        notes, actions = [], {}
        try:
            for i in range(0, len(ids), 400):
                part = ids[i:i + 400]
                marks = ",".join("?" * len(part))
                notes += [(r["id"], r["title"]) for r in self.con.execute(
                    f"SELECT id, title FROM notes WHERE vault='personal'"
                    f" AND id IN ({marks}) ORDER BY id", part)]
            got = [n for n, _ in notes]
            for i in range(0, len(got), 400):
                part = got[i:i + 400]
                for r in self.con.execute(
                        "SELECT note_id, SUM(done=0) AS o, SUM(done=1) AS d"
                        " FROM actions WHERE note_id IN (%s) GROUP BY note_id"
                        % ",".join("?" * len(part)), part):
                    actions[r["note_id"]] = (int(r["o"] or 0), int(r["d"] or 0))
        except Exception:
            log.warning("library page: ledger lookup failed", exc_info=True)
        return notes, actions

    def build(self, build_id: str) -> tuple[dict | None, list[dict]]:
        try:
            row = self.con.execute(
                "SELECT status, rev, pr, updated FROM builds WHERE id=?",
                (build_id,)).fetchone()
            ev = self.con.execute(
                "SELECT line, created FROM build_events WHERE build_id=?"
                " AND kind='mail' ORDER BY created, id", (build_id,)).fetchall()
        except Exception:
            return None, []
        return (dict(row) if row else None), [dict(e) for e in ev]


# ---------------------------------------------------------------------------
# html

def esc(x) -> str:
    return html.escape("" if x is None else str(x), quote=True)


def _day(s) -> str:
    return esc(s) if s else "date unknown"


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _ranges(nums: list[int]) -> str:
    nums, out, i = sorted(nums), [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(f"p{nums[i]}" if i == j else f"p{nums[i]}–{nums[j]}")
        i = j + 1
    return ", ".join(out)


def _ts(t) -> str:
    try:
        return dt.datetime.fromtimestamp(float(t)).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return ""


def _page(title: str, body: str, *, root: str, nav: str = "") -> bytes:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="robots" content="noindex">
<title>{esc(title)}</title>
<link rel="stylesheet" href="{root}style.css">
</head>
<body>
<header class="top">
<a class="mark" href="{root}index.html">Library</a>
<nav aria-label="Library">
<a href="{root}index.html">Threads</a>
<a href="{root}sweep.html">Sweep</a>
</nav>
</header>
<main>
{body}
</main>
</body>
</html>
""".encode()


def _tag(status) -> str:
    s = status if status in library.STATUSES else "other"
    return f'<span class="tag {s}">{esc(status or "unknown")}</span>'


def _thumb(src: str | None, alt: str, w: int, h: int, cls: str = "cover") -> str:
    if not src:
        return f'<span class="{cls} blank" aria-hidden="true"></span>'
    return (f'<img class="{cls}" src="{esc(src)}" width="{w}" height="{h}" '
            f'alt="{esc(alt)}" loading="lazy">')


def _section_of(kind: str) -> str:
    return kind if kind == EDITION or kind in dict(KIND_ORDER) else OTHER


_MONTHS = ["January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"]


def _month(updated) -> tuple[str, str]:
    """(sort key, label) of the month a thread was last active in."""
    m = re.match(r"^(\d{4})-(\d{2})", str(updated or ""))
    if not m or not 1 <= int(m.group(2)) <= 12:
        return "0000-00", "Undated"
    return f"{m.group(1)}-{m.group(2)}", f"{_MONTHS[int(m.group(2)) - 1]} {m.group(1)}"


def _row(t: dict, covers: dict[str, tuple], *, returned: bool = False) -> str:
    c = covers.get(t["id"])
    img = _thumb(c[0], f"First page of the newest version of {t['title']}",
                 c[1], c[2], "cover sm") if c else _thumb(None, "", 0, 0, "cover sm")
    bits = [_plural(t["versions"], "version")]
    if t["returns"]:
        bits.append(f'{t["returns"]} returned')
    return (f'<li class="row {esc(t["status"])}{" back" if returned else ""}">{img}'
            f'<div class="grow">'
            f'<a class="name" href="t/{esc(t["id"])}.html">{esc(t["title"] or t["id"])}</a>'
            f'<p class="meta">{" · ".join(bits)} · last activity '
            f'<time>{_day(t["updated"])}</time></p></div>{_tag(t["status"])}</li>')


def _editions(rows: list[dict], covers: dict[str, tuple]) -> str:
    """The newest few in full; the rest by month, each month one closed
    <details>. An edition with a returned copy is still a row of its own in
    its month: it is the one worth opening. No script."""
    rows = sorted(rows, key=lambda t: (str(t["updated"] or ""), t["id"]), reverse=True)
    recent, older = rows[:EDITIONS_FULL], rows[EDITIONS_FULL:]
    out = [f'<section><h2>Editions <span class="count">{len(rows)}</span></h2>'
           f'<ol class="threads">' + "".join(_row(t, covers, returned=bool(t["returns"])) for t in recent)
           + "</ol>"]
    months: dict[str, tuple[str, list[dict]]] = {}
    for t in older:
        key, label = _month(t["updated"])
        months.setdefault(key, (label, []))[1].append(t)
    for key in sorted(months, reverse=True):
        label, ts = months[key]
        back = [t for t in ts if t["returns"]]
        rest = [t for t in ts if not t["returns"]]
        summary = (f'{esc(label)} <span class="count">{_plural(len(ts), "edition")}'
                   + (f', {len(back)} returned' if back else "") + "</span>")
        inner = ""
        if back:
            inner += ('<ol class="threads">'
                      + "".join(_row(t, covers, returned=True) for t in back) + "</ol>")
        if rest:
            inner += ('<p class="compact">' + " · ".join(
                f'<a href="t/{esc(t["id"])}.html">{esc(t["title"] or t["id"])}</a>'
                for t in rest) + "</p>")
        out.append(f'<details class="month"><summary>{summary}</summary>{inner}</details>')
    out.append("</section>")
    return "".join(out)


def _index(threads: list[dict], covers: dict[str, tuple], today: dt.date) -> bytes:
    groups: dict[str, list[dict]] = {}
    for t in threads:
        groups.setdefault(_section_of(t["kind"]), []).append(t)
    live = sum(1 for t in threads if t["status"] == "live")
    parts = ['<h1>Everything sent, everything returned</h1>',
             f'<p class="lede">{_plural(len(threads), "thread")}, {live} live. '
             f'Each thread is one document over time; open it to see every '
             f'version and the ink that came back on it. '
             f'<a href="sweep.html">Sweep</a> lists what can come off the device.</p>']
    order = [(k, label) for k, label in KIND_ORDER] + [(OTHER, OTHER)]
    for key, label in order:
        rows = groups.get(key, [])
        if not rows:
            continue
        parts.append(f'<section><h2>{esc(label)} <span class="count">{len(rows)}</span></h2>'
                     f'<ol class="threads">'
                     + "".join(_row(t, covers) for t in rows) + "</ol></section>")
    if groups.get(EDITION):
        parts.append(_editions(groups[EDITION], covers))
    if not threads:
        parts.append('<p class="empty">Nothing is filed yet. Documents appear here '
                     'once they have been sent.</p>')
    return _page("Library", "\n".join(parts), root="")


def _notes_html(notes, actions) -> str:
    items = []
    for nid, title in notes:
        o, d = actions.get(nid, (0, 0))
        extra = []
        if o:
            extra.append(f"{o} open")
        if d:
            extra.append(f"{d} done")
        items.append(f'<li><code>{esc(nid)}</code> {esc(title)}'
                     + (f' <span class="dim">({", ".join(extra)} action'
                        f'{"" if o + d == 1 else "s"})</span>' if extra else "")
                     + "</li>")
    return f'<ul class="notes">{"".join(items)}</ul>' if items else ""


def _thread_page(t: dict, ctx: dict) -> bytes:
    versions = sorted(t["versions"], key=lambda v: v["n"], reverse=True)
    by_version: dict[int | None, list[dict]] = {}
    known = {v["n"] for v in versions}
    for r in t["returns"]:
        try:
            n = int(r.get("version")) if r.get("version") is not None else None
        except (TypeError, ValueError):
            n = None
        by_version.setdefault(n if n in known else None, []).append(r)
    head = ['<p class="crumb"><a href="../index.html">Library</a></p>',
            f'<h1>{esc(t["title"] or t["id"])}</h1>',
            f'<p class="meta">{_tag(t["status"])} <code>{esc(t["id"])}</code> · '
            f'{esc(t["kind"])} · {_plural(len(versions), "version")}'
            + (f' · {_plural(len(t["returns"]), "returned copy", "returned copies")}'
               if t["returns"] else "")
            + (f' · first filed <time>{_day(t["created"])}</time>' if t.get("created") else "")
            + "</p>"]
    if t.get("source"):
        head.append(f'<p class="meta">From vault note <code>{esc(t["source"])}</code></p>')
    b = ctx.get("build")
    if b:
        bits = [f'Build status {esc(b["status"])}', f'revision {esc(b["rev"])}']
        if b.get("pr"):
            bits.append(f'pull request {esc(b["pr"])}')
        head.append(f'<p class="meta">{" · ".join(bits)}</p>')
    body = list(head)
    if t["returns"]:
        body.append('<p class="legend"><span class="swatch"></span> Fresh ink, '
                    'shown over a faded copy of the page it was drawn on. '
                    'Pages without ink are not shown.</p>')
    for v in versions:
        n = v["n"]
        cov = ctx["covers"].get(n)
        pdf = ctx["pdfs"].get(n)
        title_bits = [f'v{n}']
        if v.get("rev") not in (None, ""):
            title_bits.append(f'revision {esc(v["rev"])}')
        meta = [f'sent <time>{_day(v.get("sent_on"))}</time>', _tag(v.get("status"))]
        if v.get("origin") == "backfill":
            meta.append('<span class="dim">filed later from an older folder</span>')
        det = ctx["notebook"].get(n)
        section = [f'<article class="version" id="v{n}">',
                   f'<div class="vhead">{_thumb("../" + cov[0], f"First page of version {n}", cov[1], cov[2]) if cov else _thumb(None, "", 0, 0)}',
                   f'<div class="grow"><h2>{" · ".join(title_bits)}</h2>',
                   f'<p class="devname">{esc(v.get("name"))}</p>',
                   f'<p class="meta">{" ".join(meta)}</p>']
        if pdf:
            section.append(f'<p><a class="pdf" href="{esc(pdf)}">Open PDF</a></p>')
        section.append("</div></div>")
        if det:
            section.append(det)
        for r in by_version.get(n, []):
            section.append(ctx["return_html"](r, n))
        section.append("</article>")
        body.append("\n".join(section))
    loose = by_version.get(None, [])
    if loose:
        body.append('<article class="version"><h2>Returned copies, version not known</h2>'
                    + "\n".join(ctx["return_html"](r, None) for r in loose) + "</article>")
    if ctx.get("events"):
        li = "".join(f'<li><time>{_day(_ts(e["created"]))}</time> {esc(e["line"])}</li>'
                     for e in ctx["events"])
        body.append(f'<section class="ledger"><h2>What the paper did to this Build</h2>'
                    f'<ul>{li}</ul></section>')
    return _page(str(t["title"] or t["id"]), "\n".join(body), root="../")


def _sweep(groups: dict[str, list[dict]], linked: set[str], total: int) -> bytes:
    parts = ["<h1>Sweep</h1>",
             f'<p class="lede">{_plural(total, "document")} that can come off the '
             f'device, if they are still on it. Open Amazon’s Manage Your '
             f'Content and Devices, find each name, delete it there. Nothing '
             f'here deletes anything, and the library keeps every copy. A '
             f'document already deleted is listed too: the box cannot see the '
             f'device.</p>']
    if not total:
        parts.append('<p class="empty">Nothing to sweep.</p>')
    for kind, rows in groups.items():
        parts.append(f'<section><h2>{esc(kind)} <span class="count">{len(rows)}</span></h2><ul class="sweep">')
        for r in rows:
            name = esc(r["name"])
            link = (f' <a class="in" href="t/{esc(r["thread"])}.html">history</a>'
                    if r.get("thread") in linked else "")
            parts.append(
                f'<li><label><input type="checkbox"> <span class="docname">{name}</span>'
                f'</label><p class="meta">{esc(r["reason"])}'
                + (f' · named on <time>{esc(r["dead_on"])}</time>' if r.get("dead_on") else "")
                + f'{link}</p></li>')
        parts.append("</ul></section>")
    return _page("Sweep", "\n".join(parts), root="")


CSS = """\
:root {
  --paper: #f7f3ea; --raised: #fffdf8; --ink: #211d17; --muted: #675f52;
  --rule: #ddd4c4; --accent: #b3380f; --live: #2f5d3a; --old: #6d6557;
  --done: #7a4a1b; --sel: #f1d9a6;
  --serif: "Iowan Old Style", "Palatino Linotype", Palatino, Charter, "Book Antiqua", Georgia, serif;
  --sans: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  color-scheme: light dark;
}
@media (prefers-color-scheme: dark) {
  :root { --paper: #17140f; --raised: #1f1b14; --ink: #ece5d6; --muted: #aaa08d;
    --rule: #3a3428; --accent: #f08a5d; --live: #8fc79a; --old: #a69d8a;
    --done: #e0b27a; --sel: #5a4721; }
  .cover, .pages img { filter: brightness(.9); }
}
* { box-sizing: border-box; }
html { background: var(--paper); }
body { margin: 0; color: var(--ink); background: var(--paper);
  font: 1.0625rem/1.55 var(--serif); font-variant-numeric: lining-nums; }
::selection { background: var(--sel); color: var(--ink); }
a { color: inherit; text-decoration-color: var(--rule); text-underline-offset: .2em; text-decoration-thickness: 1px; }
a:hover { text-decoration-color: currentColor; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 3px; border-radius: 2px; }
code { font: .85em/1 ui-monospace, "SF Mono", Menlo, Consolas, monospace; color: var(--muted); overflow-wrap: anywhere; }
time { font-variant-numeric: tabular-nums; white-space: nowrap; }
.top { display: flex; justify-content: space-between; align-items: baseline; gap: 1rem;
  max-width: 62rem; margin: 0 auto; padding: 1.25rem 1rem .75rem; border-bottom: 1px solid var(--rule); }
.mark { font: 600 .8rem/1 var(--sans); letter-spacing: .14em; text-transform: uppercase; text-decoration: none; }
.top nav { display: flex; gap: 1.25rem; font: .9rem/1 var(--sans); }
.top nav a { color: var(--muted); text-decoration: none; padding: .5rem 0; }
.top nav a:hover { color: var(--ink); }
main { max-width: 62rem; margin: 0 auto; padding: 2.5rem 1rem 6rem; }
h1 { font: 500 clamp(1.7rem, 4.5vw, 2.5rem)/1.15 var(--serif); letter-spacing: -.01em; margin: 0 0 .6rem; text-wrap: balance; }
h2 { font: 600 1.1rem/1.3 var(--serif); margin: 0 0 .5rem; }
section { margin-top: 3.25rem; }
section > h2 { font: 600 .8rem/1 var(--sans); letter-spacing: .12em; text-transform: uppercase;
  color: var(--muted); padding-bottom: .75rem; border-bottom: 1px solid var(--rule); margin-bottom: 0; }
.count { font-weight: 400; margin-left: .4rem; }
.lede { max-width: 38rem; color: var(--muted); margin: 0; }
.empty { color: var(--muted); margin-top: 3rem; }
.crumb { font: .85rem/1 var(--sans); margin: 0 0 1.5rem; }
.crumb a { color: var(--muted); }
.meta { font: .85rem/1.5 var(--sans); color: var(--muted); margin: .2rem 0; }
.dim { color: var(--muted); }
.threads, .sweep, .ledger ul, .notes { list-style: none; margin: 0; padding: 0; }
.row { display: flex; gap: 1rem; align-items: center; padding: .9rem 0; border-bottom: 1px solid var(--rule); }
.row.superseded, .row.finished { color: var(--muted); }
.grow { flex: 1; min-width: 0; }
.name { font-size: 1.1rem; text-decoration: none; overflow-wrap: anywhere; }
.name:hover { text-decoration: underline; }
.cover { display: block; flex: none; border: 1px solid var(--rule); background: #fff; }
.cover.sm { width: 3.25rem; height: auto; }
.cover.blank { width: 3.25rem; aspect-ratio: 1 / 1.414; background: var(--raised); }
.vhead .cover { width: 5.5rem; height: auto; }
.vhead .cover.blank { width: 5.5rem; }
.tag { font: 600 .68rem/1 var(--sans); letter-spacing: .08em; text-transform: uppercase;
  padding: .3rem .5rem; border: 1px solid currentColor; border-radius: 2px; white-space: nowrap; }
.tag.live { color: var(--live); } .tag.superseded { color: var(--old); } .tag.finished { color: var(--done); }
.tag.other { color: var(--muted); }
.version { margin-top: 2.5rem; padding-top: 1.5rem; border-top: 1px solid var(--rule); }
.vhead { display: flex; gap: 1.25rem; align-items: flex-start; }
.devname { margin: 0; overflow-wrap: anywhere; }
.pdf { font: .9rem/1 var(--sans); }
.legend { font: .85rem/1.4 var(--sans); color: var(--muted); margin: 1.5rem 0 0; display: flex; gap: .6rem; align-items: center; }
.swatch { flex: none; width: 1.4rem; height: .5rem; background: var(--accent); border-radius: 1px; }
.return { margin: 1.5rem 0 0 0; padding: 1rem 0 0 0; border-top: 1px dotted var(--rule); }
.return h3 { font: 600 .95rem/1.3 var(--serif); margin: 0 0 .3rem; }
.pages { display: flex; flex-wrap: wrap; gap: 1rem; margin: 1rem 0; padding: 0; list-style: none; }
.pages figure { margin: 0; width: 12.5rem; }
.pages img { display: block; width: 100%; height: auto; border: 1px solid var(--rule); background: #fff; }
.pages figcaption { font: .8rem/1.4 var(--sans); color: var(--muted); margin-top: .35rem; }
.notes { font-size: .95rem; margin: .5rem 0; }
.notes li { padding: .15rem 0; }
.ledger li { padding: .35rem 0; border-bottom: 1px solid var(--rule); font-size: .95rem; }
.ledger time { font: .8rem/1 var(--sans); color: var(--muted); margin-right: .6rem; }
.month { border-top: 1px solid var(--rule); padding: .6rem 0; }
.month summary { cursor: pointer; font: 600 .95rem/1.4 var(--sans); }
.compact { font: .88rem/1.7 var(--sans); color: var(--muted); margin: .5rem 0 0; }
.row.back .name::after { content: " (returned)"; color: var(--accent); font-weight: 400; }
.sweep li { padding: .8rem 0; border-bottom: 1px solid var(--rule); }
.sweep label { display: flex; gap: .75rem; align-items: baseline; cursor: pointer; }
.sweep input { flex: none; width: 1.1rem; height: 1.1rem; accent-color: var(--accent); transform: translateY(.2rem); }
.sweep input:checked + .docname { color: var(--muted); text-decoration: line-through; }
.sweep .meta { margin-left: 1.85rem; }
@media (max-width: 34rem) {
  main { padding-top: 1.75rem; }
  .row { align-items: flex-start; flex-wrap: wrap; }
  .row .grow { flex: 1 1 calc(100% - 5rem); }
  .row .tag { order: 3; margin-left: 4.25rem; }
  .vhead .cover, .vhead .cover.blank { width: 4rem; }
  .pages figure { width: calc(50% - .5rem); }
}
"""


# ---------------------------------------------------------------------------
# the build

def _safe(thread_id) -> bool:
    return bool(thread_id) and bool(_ID.match(str(thread_id)))


def _return_name(r: dict) -> str | None:
    base = Path(str(r.get("file") or "")).name
    return base if _FILE.match(base) else None


def _version_sent(t: dict, r: dict) -> dict | None:
    """The version a return was annotated on: the one it names, else the
    newest of that device name, else unknown."""
    want = r.get("version")
    try:
        if want is not None:
            return next((v for v in t["versions"] if v["n"] == int(want)), None)
    except (TypeError, ValueError):
        pass
    same = [v for v in t["versions"]
            if str(v.get("name") or "").casefold() == str(r.get("name") or "-").casefold()]
    return max(same, key=lambda v: v["n"]) if same else None


def _thread_ctx(site: _Site, cache: _Cache, ledger: _Ledger, t: dict) -> dict:
    tid = t["id"]
    pdfs: dict[int, str] = {}
    covers: dict[int, tuple] = {}
    shas: dict[int, str] = {}
    for v in t["versions"]:
        if not v.get("file"):          # a version holding a walled page: no link, no image
            continue
        src = Path(v["file"])
        if not src.is_file():
            continue
        sha = str(v.get("sha256") or library.sha256_of(src))
        shas[v["n"]] = sha
        rel = f"files/{tid}/v{v['n']}.pdf"
        if site.link(rel, src):
            pdfs[v["n"]] = f"../{rel}"
        covers[v["n"]] = _cover_for(site, src, sha)
    ctx: dict = {"pdfs": pdfs, "covers": {n: c for n, c in covers.items() if c},
                 "notebook": {}, "events": []}
    if t["kind"] in ("build", "simulate") or re.match(r"^B-\d{6}-[0-9a-f]{4}$", tid):
        row, ev = ledger.build(tid)
        ctx["build"], ctx["events"] = row, ev

    if t["kind"] == "notebook":
        ctx["notebook"] = _notebook_detail(ledger, t)

    ret_html = {}
    for r in t["returns"]:
        name = _return_name(r)
        src = Path(r["file"])
        ret_html[r["file"]] = None
        link = None
        if name and src.is_file():
            rel = f"files/{tid}/returns/{name}"
            if site.link(rel, src):
                link = f"../{rel}"
        sent = _version_sent(t, r)
        comp = None
        if sent and src.is_file() and sent.get("file") and sent["n"] in shas:
            comp = _return_ink(site, cache, ledger, src, str(r.get("sha256") or library.sha256_of(src)),
                               Path(sent["file"]), shas[sent["n"]])
        ret_html[r["file"]] = (r, link, comp)

    def return_html(r: dict, n: int | None) -> str:
        r, link, comp = ret_html[r["file"]]
        out = [f'<div class="return"><h3>Returned <time>{_day(r.get("received_on"))}</time>'
               + (f' on v{n}' if n else "") + "</h3>"]
        if link:
            out.append(f'<p><a class="pdf" href="{esc(link)}">Open the returned copy</a></p>')
        if comp is None:
            out.append('<p class="meta">No comparison with the sent copy is possible '
                       'for this return.</p>')
            return "".join(out) + "</div>"
        about = ledger.about([p["hash"] for p in comp["inked"]])
        pages = [p for p in comp["inked"] if p["hash"] not in about["walled"]]
        total = comp["ret_pages"]
        if pages:
            out.append(f'<p class="meta">{_plural(len(pages), "page")} of {total} '
                       f'{"carries" if len(pages) == 1 else "carry"} fresh ink.</p><ul class="pages">')
            for p in pages:
                out.append(
                    f'<li><figure><a href="../{esc(p["img"])}">'
                    f'{_thumb("../" + p["img"], "Page %d of the returned copy with fresh ink highlighted" % p["n"], p["w"], p["h"], "ov")}</a>'
                    f'<figcaption>p{p["n"]}</figcaption></figure></li>')
            out.append("</ul>")
            seen, notes = set(), []
            for p in pages:
                for nid, title in about["notes"].get(p["hash"], []):
                    if nid not in seen:
                        seen.add(nid)
                        notes.append((nid, title))
            if notes:
                out.append('<p class="meta">Notes filed from these pages:</p>'
                           + _notes_html(notes, about["actions"]))
        else:
            out.append(f'<p class="meta">None of the {_plural(total, "page")} carries '
                       f'fresh ink.</p>')
        if comp["other"] and not about["walled"]:
            out.append(f'<p class="meta dim">{_ranges(comp["other"])} could not be '
                       f'compared with the sent copy.</p>')
        return "".join(out) + "</div>"

    ctx["return_html"] = return_html
    return ctx


def _cover_for(site: _Site, pdf: Path, sha: str) -> tuple | None:
    """(path relative to the site root, w, h) of a version's first page, made
    once per content."""
    rel = f"img/c-{sha[:16]}-{SCHEME}.jpg"
    meta = f".cache/c-{sha[:16]}-{SCHEME}.json"
    if site.has(rel) and site.has(meta):
        try:
            d = json.loads(site.path(meta).read_text())
            return rel, d["w"], d["h"]
        except (OSError, ValueError, KeyError):
            pass
    got = _cover_bytes(pdf)
    if got is None:
        site.keep.discard(rel)
        site.keep.discard(meta)
        return None
    data, w, h = got
    site.put(rel, data)
    site.put(meta, json.dumps({"w": w, "h": h}).encode())
    site.rep.images_made += 1
    return rel, w, h


def _notebook_detail(ledger: _Ledger, t: dict) -> dict:
    """Per export: which pages are new or changed against the export before
    it, and the notes filed from them. Read from the library's read API
    (`pages`, `new_pages`, `changed_pages`, `notes`, `walled_pages`), which is
    the one place that is computed. A version without a sidecar has none of
    those keys and says nothing. The API never lists a walled page."""
    out: dict[int, str] = {}
    for v in sorted(t["versions"], key=lambda v: v["n"]):
        if "new_pages" not in v:
            continue
        new, changed = list(v["new_pages"]), list(v["changed_pages"])
        shown = int(v.get("pages") or 0) - int(v.get("walled_pages") or 0)
        bits = [f"{_plural(shown, 'page')}"]
        if new:
            bits.append(f'{len(new)} new ({_ranges(new)})')
        if changed:
            bits.append(f'{len(changed)} changed ({_ranges(changed)})')
        if not new and not changed:
            bits.append("nothing new")
        html_ = f'<p class="meta">{" · ".join(bits)}</p>'
        ids = sorted({i for ns in (v.get("notes") or {}).values() for i in ns})
        notes, actions = ledger.titled(ids)
        if notes:
            html_ += '<p class="meta">Notes filed from them:</p>' + _notes_html(notes, actions)
        out[v["n"]] = html_
    return out


class BuildBusy(RuntimeError):
    """Another build holds the site's lock."""


@contextmanager
def _locked(root: Path, wait: float | None):
    """An advisory `flock` on `<site>/.build.lock`, held for one build. The
    kernel drops it with the process, so a killed build never strands it.
    `wait` None: take it now or raise `BuildBusy`; a number: retry that many
    seconds first. Two builds writing one site is what the lock prevents; the
    unique temp names in `_Site` mean a link that did race fails safe."""
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        deadline = time.monotonic() + (wait or 0)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise BuildBusy(f"another library build holds {root / LOCK_NAME}")
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


def build(out: Path | None = None, con=None, *, today: dt.date | None = None,
          only: set[str] | None = None, wait: float | None = BUILD_WAIT) -> Report:
    """Write the site. `only` limits the work to those threads plus the index
    and the sweep page (the incremental hook, `refresh`); without it, every
    thread is written and whatever the site holds that this build did not
    produce is removed, so a thread that has since become walled disappears.
    Returns what was written. One build at a time per site: this waits up to
    `wait` seconds for the lock and raises `BuildBusy` after; `wait=None`
    does not wait."""
    root = Path(out) if out else get_config().library_dir / "site"
    with _locked(root, wait):
        return _build(root, con, today=today, only=only)


def _build(root: Path, con, *, today, only) -> Report:
    rep = Report()
    site = _Site(root, rep)
    root.mkdir(parents=True, exist_ok=True)
    today = today or dt.date.today()
    con = library._db(con)
    cache, ledger = _Cache(site), _Ledger(con)

    listed = [t for t in library.list_threads(con, today=today) if _safe(t["id"])]
    ids = {t["id"] for t in listed}
    full: dict[str, dict] = {}
    covers: dict[str, tuple] = {}

    by_name = library.status(con, today)       # once, not once per thread
    todo = ids if only is None else (ids & set(only))
    for tid in sorted(todo):
        t = library.get_thread(tid, con, today=today, by_name=by_name)
        if t is None:
            continue
        full[tid] = t
    # the index shows every thread's cover; threads not rebuilt now still
    # have theirs from before, and are made only if missing
    # (from the listing, which already carries the newest version's file and
    # hash: no thread is opened for its cover)
    for t in listed:
        newest = t.get("cover")
        src = Path(newest["file"]) if newest and newest.get("file") else None
        if src is not None and src.is_file():
            sha = str(newest.get("sha256") or library.sha256_of(src))
            c = _cover_for(site, src, sha)
            if c:
                covers[t["id"]] = c

    for tid in sorted(full):
        t = full[tid]
        if not t["versions"]:
            continue
        ctx = _thread_ctx(site, cache, ledger, t)
        site.put(f"t/{tid}.html", _thread_page(t, ctx))
    rep.threads = len(full)

    site.put("index.html", _index(listed, covers, today))
    groups: dict[str, list[dict]] = {}
    rows = {r["name"]: r for r in con.execute(
        "SELECT name, thread, build_id FROM delivered")}
    n_dead = 0
    for d in library.dead_documents(con, today):
        if library.walled(d["name"]):
            continue
        r = rows.get(d["name"])
        tid = (r["thread"] if r else None) or library.thread_id(
            d["kind"], d["name"], r["build_id"] if r else None)
        # a thread the library holds but the read API hides is walled: its
        # document is not named here either
        if tid not in ids and library.find_thread(tid) is not None:
            continue
        groups.setdefault(str(d["kind"]).capitalize(), []).append(
            {**d, "thread": tid if tid in ids else None})
        n_dead += 1
    site.put("sweep.html", _sweep(groups, ids, n_dead))
    site.put("style.css", CSS.encode())

    if only is None:
        # everything a thread owns that was not produced now is stale
        site.prune(("t", "img", "files", ".cache"))
    else:
        for tid in set(only) - ids:
            if _safe(tid):
                _drop_thread(site, tid)
        # keep what the other threads own: an incremental build removes only
        # what it names
    return rep


def _drop_thread(site: _Site, tid: str) -> None:
    """A thread asked for that is no longer visible (walled since, or gone):
    its page and its PDFs go. Its images are named by content and are swept
    by the next full build."""
    page = site.path(f"t/{tid}.html")
    if page.is_file():
        page.unlink()
        site.rep.removed.append(f"t/{tid}.html")
    folder = site.path(f"files/{tid}")
    if folder.is_dir():
        shutil.rmtree(folder)
        site.rep.removed.append(f"files/{tid}/")


def refresh(thread_ids, con=None, out: Path | None = None) -> Report:
    """The incremental hook: rebuild these threads, the index and the sweep.
    Call it after a send or a return; it never raises, because a failed
    page must not fail a delivery (it is logged and the next full build
    repairs it)."""
    try:
        return build(out, con, only={str(i) for i in thread_ids if _safe(i)},
                     wait=None)
    except BuildBusy:
        log.info("library page: a build is running; this refresh is skipped "
                 "(the next full build repairs it)")
        return Report()
    except Exception:
        log.warning("library page: refresh failed", exc_info=True)
        return Report()
