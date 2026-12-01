# The library: every version sent, every copy returned

The reading device cannot replace or delete a document it was sent, and its
export folder is a one-way copy. So the history of what Ozu sent cannot live
on the device. It lives on the box instead, in the **library**: every PDF a
transport accepted, byte for byte, and every annotated copy that came back,
each filed under the *thread* it is a version of.

Code: `src/ozu/library.py` (the store, statuses and the read API) and
`src/ozu/delivery.py` (the one door documents leave and arrive through).
Tests: `tests/test_library.py`, `tests/test_delivery.py`,
`tests/test_delete_list.py`.

## Threads

A thread is one document over time. Every send is a new version of a thread,
and the thread id is derived by one function, `library.thread_id(kind, name,
build_id)`, from facts the `delivered` ledger already holds. A fresh send,
the back-fill and a returning name all go through it, so they cannot
disagree.

| ledger kind | library kind (folder) | thread id |
|---|---|---|
| `morning`, `evening` | `edition` | `edition-<date>-<kind>` |
| `extra` | `edition` | `edition-<date>-extra-<HHMM>` |
| `build` | `build` | the Build id, `B-yymmdd-xxxx`; each revision is a version |
| `simulate` | `simulate` | the simulated Build id |
| `result` (retired kind) | `result` | `<Build id>-result` |
| `research` | `research` | `research-<note id>` |
| `notebook` | `notebook` | `notebook-<slug of the notebook name>` |
| anything else | the kind itself | `<kind>-<slug of the name>` |

The brand and any prefix in `OZU_DIGEST_PREFIXES` are stripped before the
slug is made, so a document sent under an older prefix stays in the same
thread. Ids are unique across kinds by construction and are safe folder
names. Version numbers (`v1`, `v2`, …) count deliveries in order. They are
not Build revisions: a Build's revision is kept as the version's `rev`.

## Files

```
<OZU_LIBRARY_DIR>/                      default <OZU_HOME>/library
  <kind>/<thread>/
    thread.md                           the record
    v1.pdf, v2.pdf, …                   exactly the bytes that were sent
    returns/<date>-<sha8>.pdf           annotated copies that came back
```

The files are the source of truth. PDFs are immutable and are never put in
git or in the vault. The vault never links to library paths. The
`delivered` table's `thread` and `version` columns are derived from the
`thread.md` files: `ozu library reindex` rebuilds them from the files alone.
The `delivered` rows themselves are a ledger, migrated in place and never
dropped.

### `thread.md`

The frontmatter is strict YAML, always written by `okf.dump_frontmatter`.
Keys this module does not know are kept when it rewrites the file, so later
code can add fields.

```yaml
---
schema: 1
id: B-260901-aaaa
kind: build                      # library kind (the folder)
title: Ozu Build r2 - Idea (B-260901-aaaa)   # newest version's device name
source: B-260901-aaaa            # vault note it came from, when known
status: live                     # newest version's status (a snapshot)
created: 2026-09-01
updated: 2026-09-02
versions:
  - n: 1
    name: Ozu Build r1 - Idea (B-260901-aaaa)   # what the device library shows
    sent_on: 2026-09-01          # for a notebook: the day the export arrived
    sha256: 3f…
    status: superseded           # live | superseded | finished
    origin: sent                 # sent | backfill
    rev: 1                       # extra scalar fields, as given
  - n: 2
    …
returns:
  - file: returns/2026-09-03-0a1b2c3d.pdf
    version: 1                   # the version it was annotated on, if known
    received_on: 2026-09-03
    sha256: 0a1b…
    name: Ozu Build r1 - Idea (B-260901-aaaa)   # the name it came back under
walled_returns: 1                # present only when non-zero
---
```

A version is one flat YAML item, so its fields must be scalars:
`add_version` refuses a list. Keep lists (for example a notebook's page
hashes) in the db, or in a sidecar file beside the version.

## Status: decided in one place

`library.verdicts(con, today)` is the only code that decides whether a
delivered document is `live`, `superseded` (a newer version of the same
thing reached the device) or `finished`. The delete list (`ozu edition
delete-list`, `library.dead_documents`) and the thread statuses are both
read from it. The rules:

- A Build revision is dead once a later revision exists, or once the Build
  is done or dropped. An `error` Build is kept, because its page re-arms it.
- An edition is dead once a newer edition has been delivered.
- A research brief is dead after thirty days.
- Kinds that no longer exist as documents of their own are dead on sight.

The `status` written into `thread.md` is a snapshot, refreshed after every
send (`refresh_status`). The read API always re-derives status from the db.

## The door: `delivery.py`

```python
delivery.send(pdf, kind, *, build_id=None, rev=None, source=None,
              sent_on=None, con=None) -> Receipt
delivery.collect() -> list[Path]          # exports that arrived or changed
delivery.retire(thread) -> bool           # False: the device cannot
delivery.transport() / delivery.use(t)    # the current transport; swap it
```

`Receipt(accepted, name, transport, thread, version, stored)` is truthy
exactly when the transport accepted the file. `send` keeps today's ordering:

1. The transport sends. If it refuses, nothing at all is written.
2. The library files the copy as the next version of its thread. Before
   that, any earlier deliveries of the same thread that are not yet in the
   library are filed from the source folders, so versions stay in delivery
   order.
3. The `delivered` row is written, pointing at the version. If step 2
   failed, the row is still written with no thread, and `ozu library
   backfill` files the copy later.
4. Thread statuses are refreshed.

A `Transport` has `name`, `send(pdf) -> bool`, `collect() -> [Path]` and
`retire(thread) -> bool`. The only implementation is `Kindle`:
Send-to-Kindle email out (`send_kindle.send_pdf`), the export folder in
(`ingest.pull`), and `retire` always returns False. No transport may claim
to have deleted something it did not. Finished threads go on the delete
list instead.

`tests/test_delivery.py` fails if any module other than `delivery.py`
calls, imports or holds `send_kindle.send_pdf`. A fork that still has a
direct caller while it reroutes it lists that module's file name in
`tests/send_pdf_callers.txt`, one per line. The file does not exist
upstream.

## Back-fill

```
ozu library backfill --dry-run     # what it would file, and what is missing
ozu library backfill               # once; running it again changes nothing
```

For every `delivered` row, in delivery order, the back-fill looks for
`<name>.pdf` in `config.library_sources` and copies it in as a version with
`origin: backfill`. The source folders are the folders the pipeline writes
sent PDFs to, plus any listed in `OZU_LIBRARY_SOURCES`, which is how a
deployment adds legacy folders without changing code. It only copies:
sources are never moved or deleted. A row whose name the library already
holds is counted as `already`. It reports `rows`, `resolved`, `already` and
`missing` by reason (`no PDF by that name in any source folder`, `walled`).
The bytes are whatever is in the folder now. A document re-rendered after it
was sent is filed as re-rendered; nothing can recover the original.

## The wall

A name with a work-notebook prefix (`OZU_WORK_PREFIXES`), or a thread whose
`source` note is in the walled vault, never becomes a thread:
`add_version` returns None and writes nothing. The read API hides any thread
that fails either check, including one whose note moved behind the wall
after it was filed, or a `thread.md` written by hand. A walled return
(`file_return(..., is_walled=True)`, or a walled name) only increments
`walled_returns`. It is never named and never kept.

## Contract for the next pieces

### (a) Returns: from a returning name to the exact sent bytes

```python
ref = library.resolve(con, notebook_name)   # Ref(kind, thread, version, path) | None
ref.path                                    # v<n>.pdf: the bytes that were sent
library.file_return(ref.thread, ref.version, returned_pdf,
                    received_on=None, name=notebook_name,
                    is_walled=False) -> Path | None
```

`resolve` accepts the name as `ingest` sees it. Amazon's `  - Kindle (1)`
suffix is stripped. It looks in the ledger first (`delivered.thread` and
`version`), then in the files, then ignores case. Legacy-prefix names
resolve because the ledger keeps the real names. A name sent more than once
(an edition re-sent with `--force`) resolves to its newest version. If that
is not the copy that came back, compare against the thread's other versions
of the same name (`get_thread(...)["versions"]`). Nothing resolved: keep
today's fallback, `ink.sent_copy`'s folder search. `file_return` is
idempotent on the bytes. Pass `is_walled=True` once the page is known to be
walled. Filing a return must not change what ink is read.

### (b) Notebook threads

Each export of a notebook becomes a version of `notebook-<slug>`:

```python
library.add_version(export_pdf, kind="notebook", name=notebook,
                    sent_on=<day it arrived>, dedupe=True, con=con,
                    pages_changed=3)          # scalar extras only
```

`dedupe=True` returns the newest version instead of adding one when the
bytes are identical. Whether a re-export changed anything is better judged
by the page hashes `ingest` computes, and the caller decides that before
calling. Notebooks have no `delivered` rows. Their versions are `live`
(newest) or `superseded`. A walled notebook name returns None. The page-hash
dedup and the vision queue are unchanged by any of this.

### (c) The read API (the library page, an MCP tool)

```python
library.list_threads(con=None, *, kind=None, today=None) -> list[dict]
    # newest first: {id, kind, title, status, updated, versions, returns}
    #   (versions and returns are counts)
library.get_thread(thread, con=None, *, today=None) -> dict | None
    # {id, kind, title, source, status, created, updated,
    #  versions: [{n, name, sent_on, sha256, status, origin, file, …}],
    #  returns: [{file, version, received_on, sha256, name}],
    #  walled_returns}
```

Both read only `thread.md` files and the db (opened from the config when
`con` is None). Both enforce the wall and re-derive statuses. A malformed or
unknown id returns None, and ids are validated before any path is built.
`file` values are absolute paths on the box. An MCP tool should return text
and page references, never PDF bytes, and must be registered as a read
tool. `ozu library list [kind]` and `ozu library show <thread>` print the
same data.

## The site: `ozu library build`

```
ozu library build [--out DIR]      default <OZU_LIBRARY_DIR>/site
PYTHONPATH=src python tools/render_library_sample.py [dir]   # a made-up library, built and ready to open
```

`src/ozu/library_page.py` writes a static site from the read API and the db,
read-only: HTML and one stylesheet, no script, nothing fetched from outside,
light and dark by `prefers-color-scheme`. It works from a file manager or any
static file server. It is private: it holds the PDFs, handwriting included,
so serve it on a closed network only.

```
index.html            threads by kind (editions, Builds, research, notebooks,
                      other), newest first: cover, status, versions, last activity
t/<thread>.html       versions newest first (date, device name, status, PDF,
                      a Build's revision); under each version, every copy that
                      came back on it, as only the pages that carry fresh ink
sweep.html            the delete list as a checklist; deletes nothing
img/  files/  .cache/ covers and overlays, the PDFs, what was already worked out
```

- **The ink.** A returned page is compared with the same page of the version
  it was annotated on by `ink._fresh`, the function that decides which pages
  the reader reads; the ink is drawn in one highlight colour over a faded copy
  of the page. A page counts when it has more than `ink.LARGEST_ARTEFACT` fresh
  pixels. Pages that do not line up with the sent copy are named as "could not
  be compared", not drawn. No model is called.
- **What the ink did** uses exact links only: the page's content hash
  (`ingest._page_hash`) finds its `pages` row, which finds the notes filed
  from it (`notes.source_page`) and their `actions`. Only personal-vault notes
  are named. A Build thread also lists its `build_events` lines. A ✓ receipt
  has no link to the copy it was drawn on, so receipts are not shown.
- **Notebooks.** Each export lists its new and changed pages against the export
  before it, by the same page hashes. This is computed from the PDFs; when the
  read API grows per-version page detail, `_notebook_detail` is the one place
  to read it instead. A page owned by the wall is left out of every list.
- **The wall.** Only threads `get_thread` returns are written. A page whose
  note is not in the personal vault has no overlay, no entry and no cache line.
  A thread that is no longer visible loses its page and PDFs at the next build.
- **Cheap.** Images and comparisons are named by the sha of their bytes and
  built once; every file is compared with what is on disk and written only if it
  differs, and no page carries a build date, so a build with nothing new writes
  nothing. A full build also removes files it did not produce.
- **The incremental hook.** `library_page.refresh(thread_ids)` rebuilds those
  threads, the index and the sweep, and never raises. It belongs wherever a
  thread changes: in `delivery.send` after step 4 (`refresh_status`) with
  `receipt.thread`, and in `ingest` right after `file_return(...)` with the
  thread. A nightly `ozu library build` is the sweeper that keeps it honest.
  The tick does not call it yet.
