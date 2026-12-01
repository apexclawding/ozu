"""Replay every returning document through the ink checks, two ways.

    OZU_HOME=<scratch copy> OZU_SENT_DIRS=... \\
        PYTHONPATH=src python tools/replay_returns.py [--names]

Before the library, a returning branded document was compared with the file
of the same name in a sent folder (`ink.sent_copy`). Now it is compared
with the exact bytes of the library version its name resolves to
(`library.sent_for`, falling back to the folder search). That copy decides
which pages are read and which are skipped (D-09) and where the ticks are
(D-11), so the change must not move either. For every returning document in
raw/, this computes, with each copy:

  · the pages filed as carrying no ink (`ingest._clean_pages`), and
  · per page, the located ticks (`ink.locate`): marker, text, pixels,

and reports every document where the two differ. It reads the config from
the environment like the pipeline does, so point it at a SCRATCH COPY of a
data home (raw/, the db, the sent folders, the library after `ozu library
backfill`). It opens the db read-only and writes nothing anywhere.

A difference is expected only where the old path had no copy (or a copy
that was not the one sent) and the library has the exact one; each such
case is listed with what the two copies were. Exit status 1 when any
document's decision or ticks differ, 0 otherwise. Document names are printed
only with --names.
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ozu import ingest, ink, library  # noqa: E402
from ozu.config import get_config  # noqa: E402


def _sha(path: Path | None) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path else None


def _ticks(sent: Path | None, back: Path, pages: int):
    if sent is None:
        return None
    out = []
    for n in range(1, pages + 1):
        found = ink.locate(sent, back, n)
        out.append(None if found is None else
                   [(t.marker, t.text, t.pixels, t.ticked) for t in found])
    return out


def replay(names: bool = False) -> int:
    import fitz
    cfg = get_config()
    con = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    docs = pages = 0
    same_bytes = only_new = only_old = neither = other_bytes = 0
    via_library = 0
    differences = []
    for pdf in sorted(cfg.raw_dir.rglob("*.pdf")):
        notebook = ingest._notebook_name(pdf, cfg.raw_dir)
        if not notebook.lower().startswith(cfg.digest_prefixes):
            continue
        try:
            with fitz.open(pdf) as d:
                n_pages = d.page_count
        except Exception:  # noqa: BLE001 — ingest skips it too
            continue
        docs += 1
        pages += n_pages
        old = ink.sent_copy(notebook, cfg.sent_dirs)
        new, ref = library.sent_for(con, notebook, cfg.sent_dirs)
        via_library += bool(ref is not None and new == ref.path)
        so, sn = _sha(old), _sha(new)
        if so is None and sn is None:
            neither += 1
        elif so is None:
            only_new += 1
        elif sn is None:
            only_old += 1
        elif so == sn:
            same_bytes += 1
        else:
            other_bytes += 1
        clean_old = ingest._clean_pages(cfg, pdf, notebook, old)
        clean_new = ingest._clean_pages(cfg, pdf, notebook, new)
        ticks_old = _ticks(old, pdf, n_pages)
        ticks_new = _ticks(new, pdf, n_pages)
        if clean_old != clean_new or ticks_old != ticks_new:
            differences.append({
                "doc": notebook if names else f"#{docs}",
                "pages": n_pages,
                "old copy": "none" if old is None else
                            f"folder ({'same bytes' if so == sn else 'other bytes'})",
                "new copy": "none" if new is None else
                            (f"library {ref.thread} v{ref.version}" if ref and new == ref.path
                             else "folder"),
                "skipped old": sorted(clean_old), "skipped new": sorted(clean_new),
                "ticks differ on pages": [
                    i + 1 for i in range(n_pages)
                    if (ticks_old or [None] * n_pages)[i] != (ticks_new or [None] * n_pages)[i]],
            })
    print(f"returning documents: {docs}, pages: {pages}")
    print(f"new path: the library version for {via_library}, the folder "
          f"search (nothing resolved) for {docs - via_library}")
    print(f"sent copy: same bytes both ways {same_bytes}, different bytes "
          f"{other_bytes}, library only {only_new}, folder only {only_old}, "
          f"neither {neither}")
    print(f"documents whose decision or ticks differ: {len(differences)}")
    for d in differences:
        print("  " + "; ".join(f"{k}: {v}" for k, v in d.items()))
    return 1 if differences else 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--names", action="store_true",
                    help="print document names in the differences")
    sys.exit(replay(ap.parse_args().names))


if __name__ == "__main__":
    main()
