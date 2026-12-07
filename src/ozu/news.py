"""Tech, last 24h: a page of headlines in the Morning, chosen by rule.

The owner wanted a catch-up of the day in tech with the morning brief. The
choice made with them was headlines, not a summary: code fetches a short list
of feeds, keeps what was published in the last WINDOW_HOURS, and prints each
headline with its source. No model call, so it costs nothing, cannot invent
a story, and cannot be steered by the text it prints. A model-written digest
stays an option for the day the headlines prove too thin; it would read the
fetched text the way the Learn run does (articles.py, invariant 11a), never
fetch it itself.

The feeds are the owner's, in a file named by OZU_NEWS_FEEDS (opt-in, like
OZU_APEX_ROOTS), one per line:

    Group | Label | URL | take | match

`Group` is a heading on the page, in file order. `take` is how many items
that feed may print (default DEFAULT_TAKE). `match`, optional, is a regex
an item must match in its categories or its link, case-insensitive, for a
general feed that carries a section worth reading (`BUSINESS`, `/tech/`).
The URL `hn` is Hacker News through its Algolia API, ranked by points; every
other URL is RSS 2.0, RSS 1.0 (RDF) or Atom. `deploy/news-feeds.example` is
a starting list.

Rules the page keeps:

  - every fetch goes through `articles.fetch`, which refuses anything that is
    not a public http(s) address at every redirect hop: a feed URL is an
    instruction to this box, the same as a link sent to Learn;
  - XML is parsed with entity expansion and network access off;
  - a headline is plain text: tags and entities are folded, control
    characters dropped, a box glyph (`☐`, `[ ]`) removed, because a printed
    box is a checkbox to the annotation pass (invariant 5), and it is cut at
    TITLE_MAX on a word;
  - an undated item (some RDF feeds date nothing) counts as current, since a
    feed lists newest first and `take` keeps only its head;
  - the same story twice (same link, or same title) prints once, under the
    first group that had it;
  - a feed that fails is named on one faint line and the rest still print;
    if every feed fails, there is no section. The page never stops an
    edition, and never makes one on its own: headlines are not a reason to
    wake the device.

Nothing on the page is a `☐` and no gesture is defined on it. Ink written
there is read like ink anywhere else.

Every headline carries a number, and the list is saved once the edition has
reached the device (`save`, a JSON file per day under `<home>/news/`), so
the number on paper fetches the link from somewhere a link can be opened:
`ozu news 7` prints it, and any other channel can call `lookup`. The links
are not printed because a reader that cannot open a link gains nothing from
seeing one (measured on an e-ink device: a URI annotation in a sent PDF did
nothing when tapped), and a URL on paper is a line of noise per headline.
The numbers are plain text, never a box, so they mean nothing to the
annotation pass. OZU_NEWS_HINT replaces the faint line that says how to use
them, for an install that looks numbers up some other way.
"""
from __future__ import annotations

import datetime as dt
import email.utils
import html
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode, urlsplit

log = logging.getLogger("ozu.news")

WINDOW_HOURS = 24
DEFAULT_TAKE = 2
TITLE_MAX = 110
MAX_FEED_BYTES = 4 * 1024 * 1024
HN_MIN_POINTS = 20
WORKERS = 8

HN_API = "https://hn.algolia.com/api/v1/search"
ACCEPT_XML = ("application/rss+xml, application/atom+xml, application/rdf+xml, "
              "application/xml;q=0.9, text/xml;q=0.9, */*;q=0.5")

Fetch = Callable[[str, str], bytes]


@dataclass
class Feed:
    group: str
    label: str
    url: str
    take: int = DEFAULT_TAKE
    match: str = ""


# ------------------------------------------------------------------ the feed list

def load_feeds(path: Path) -> list[Feed]:
    """The feed file, one `Group | Label | URL | take | match` per line. A
    line that does not parse is skipped with a warning, never fatal: one typo
    must not cost the page."""
    feeds = []
    for n, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 3 or not all(parts[:3]):
            log.warning("news feeds line %d: want Group | Label | URL", n)
            continue
        group, label, url = parts[:3]
        take = DEFAULT_TAKE
        if len(parts) > 3 and parts[3]:
            try:
                take = max(0, int(parts[3]))
            except ValueError:
                log.warning("news feeds line %d: take %r is not a number", n, parts[3])
                continue
        match = "|".join(parts[4:])     # a regex may carry `|` itself
        if match:
            try:
                re.compile(match)
            except re.error:
                log.warning("news feeds line %d: match %r is not a regex", n, match)
                continue
        feeds.append(Feed(group, label, url, take, match))
    return feeds


# ------------------------------------------------------------------ text

_TAGS = re.compile(r"<[^>]*>")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f​-‏ -‮⁦-⁩]")
_BOXES = re.compile(r"[☐☑☒□■▢▣]|\[\s?[xX✓✔]?\s?\]")


def clean(title: str) -> str:
    """A headline as it may be printed: plain, one line, no box, bounded."""
    t = html.unescape(_TAGS.sub("", html.unescape(title or "")))
    t = _BOXES.sub("", _CONTROL.sub("", t))
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > TITLE_MAX:
        t = t[:TITLE_MAX].rsplit(" ", 1)[0].rstrip(",;:—–-") + " …"
    return t


def host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


# ------------------------------------------------------------------ parsing

def _local(el) -> str:
    tag = el.tag
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _date(text: str | None) -> dt.datetime | None:
    if not text or not text.strip():
        return None
    text = text.strip()
    try:
        d = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        try:
            d = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def parse_feed(data: bytes) -> list[dict]:
    """Items of an RSS 2.0, RSS 1.0 or Atom document, in document order:
    {title, link, when, cats}. Namespaces are ignored on purpose: the same
    `item` lives in three of them across the feeds that exist."""
    from lxml import etree
    parser = etree.XMLParser(resolve_entities=False, no_network=True,
                             huge_tree=False, recover=True)
    root = etree.fromstring(data, parser)
    if root is None:
        return []
    out = []
    for el in root.iter():
        if _local(el) not in ("item", "entry"):
            continue
        title, link, when, cats = "", "", None, []
        for ch in el:
            name = _local(ch)
            if name == "title":
                title = "".join(ch.itertext())
            elif name == "link":
                href = ch.get("href")
                if href and ch.get("rel", "alternate") == "alternate" and not link:
                    link = href
                elif not href and (ch.text or "").strip():
                    link = ch.text.strip()
            elif name in ("pubDate", "published", "date", "updated", "issued"):
                when = when or _date(ch.text)
            elif name in ("category", "subject"):
                c = ch.get("term") or ch.text or ""
                if c.strip():
                    cats.append(c.strip())
        if not link and el.get("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about"):
            link = el.get("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about")
        title = clean(title)
        if title:
            out.append({"title": title, "link": link, "when": when, "cats": cats})
    return out


# ------------------------------------------------------------------ fetching

def _fetch(url: str, accept: str) -> bytes:
    from . import articles
    final, ctype, data, status = articles.fetch(url, accept=accept, cap=MAX_FEED_BYTES)
    if status >= 400:
        raise articles.Unreadable(f"{host(final)} answered {status}")
    return data


def _ago(when: dt.datetime | None, now: dt.datetime) -> str:
    if not when:
        return ""
    h = int((now - when).total_seconds() // 3600)
    return "just now" if h < 1 else f"{h}h ago"


def _hn(feed: Feed, now: dt.datetime, fetch: Fetch) -> list[dict]:
    import json
    since = int((now - dt.timedelta(hours=WINDOW_HOURS)).timestamp())
    q = urlencode({"tags": "story", "hitsPerPage": 100,
                   "numericFilters": f"created_at_i>{since},points>{HN_MIN_POINTS}"})
    hits = json.loads(fetch(f"{HN_API}?{q}", "application/json")).get("hits") or []
    hits.sort(key=lambda h: h.get("points") or 0, reverse=True)
    out = []
    for h in hits:
        title = clean(h.get("title") or "")
        if not title:
            continue
        discuss = f"https://news.ycombinator.com/item?id={h.get('objectID')}"
        link = h.get("url") or discuss
        meta = [feed.label, f"{h.get('points') or 0} points",
                f"{h.get('num_comments') or 0} comments", host(link)]
        out.append({"title": title, "link": link, "meta": " · ".join(meta)})
    return out


def _rss(feed: Feed, now: dt.datetime, fetch: Fetch) -> list[dict]:
    since = now - dt.timedelta(hours=WINDOW_HOURS)
    rx = re.compile(feed.match, re.I) if feed.match else None
    out = []
    for it in parse_feed(fetch(feed.url, ACCEPT_XML)):
        if it["when"] and not (since <= it["when"] <= now + dt.timedelta(hours=1)):
            continue
        if rx and not rx.search(" ".join(it["cats"]) + " " + it["link"]):
            continue
        meta = [feed.label, _ago(it["when"], now)]
        out.append({"title": it["title"], "link": it["link"],
                    "meta": " · ".join(m for m in meta if m), "when": it["when"]})
    # newest first where dated; undated items keep the feed's own order
    out.sort(key=lambda i: i["when"] or now, reverse=True)
    for i in out:
        i.pop("when")
    return out


def _one(feed: Feed, now: dt.datetime, fetch: Fetch) -> list[dict]:
    return (_hn if feed.url == "hn" else _rss)(feed, now, fetch)


def _key(title: str) -> str:
    return re.sub(r"\W+", "", title.lower())


def gather(feeds: list[Feed] | None = None, *, now: dt.datetime | None = None,
           fetch: Fetch | None = None) -> dict | None:
    """The page's rows, or None when nothing was fetched or no feed is set.
    Never raises on a feed: a failure is a name on the page."""
    if feeds is None:
        from .config import get_config
        path = get_config().news_feeds
        if not path:
            return None
        try:
            feeds = load_feeds(path)
        except OSError as e:
            log.warning("news feeds unreadable: %s", e)
            return None
    feeds = [f for f in feeds if f.take > 0]
    if not feeds:
        return None
    now = now or dt.datetime.now(dt.timezone.utc)
    fetch = fetch or _fetch

    def run(feed):
        try:
            return feed, _one(feed, now, fetch), None
        except Exception as e:  # noqa: BLE001 - one feed never costs the page
            log.warning("news feed %s failed: %s", feed.label, e)
            return feed, [], str(e) or type(e).__name__

    with ThreadPoolExecutor(min(WORKERS, len(feeds))) as ex:
        results = list(ex.map(run, feeds))

    groups: dict[str, list[dict]] = {}
    seen: set[str] = set()
    missing = []
    for feed, items, err in results:
        if err:
            missing.append(feed.label)
            continue
        kept = groups.setdefault(feed.group, [])
        n = 0
        for it in items:
            if n >= feed.take:
                break
            keys = {_key(it["title"])}
            if it["link"]:
                from .articles import canonical
                keys.add(canonical(it["link"]))
            if keys & seen:
                continue
            seen |= keys
            kept.append({**it, "source": feed.label})
            n += 1
    if len(missing) == len(feeds):
        return None
    groups = {g: items for g, items in groups.items() if items}
    # numbered in the order they print, so the number on paper is the key
    for n, it in enumerate((it for items in groups.values() for it in items), 1):
        it["n"] = n
    return {"groups": groups, "missing": missing,
            "count": sum(len(v) for v in groups.values()),
            "since": now - dt.timedelta(hours=WINDOW_HOURS)}


# ------------------------------------------------------------------ the page

TITLE = "Tech, last 24h"


HINT = "For a headline's link: ozu news <number>"


def hint() -> str:
    return os.environ.get("OZU_NEWS_HINT", "").strip() or HINT


def body(doc, data: dict) -> None:
    for group, items in data["groups"].items():
        doc.heading(group)
        for it in items:
            doc.note(f"{it['n']} · {it['title']}" if it.get("n") else it["title"])
            doc.para(it["meta"], cls="faint")
    if not data["groups"]:
        doc.zero("Nothing new in your feeds since yesterday morning.")
    elif any(it.get("n") and it.get("link") for items in data["groups"].values()
             for it in items):
        doc.para(hint(), cls="faint")
    if data["missing"]:
        doc.para("Could not be fetched: " + ", ".join(data["missing"]), cls="faint")


def line(data: dict) -> str:
    n = data["count"]
    return f"{n} tech headline{'' if n == 1 else 's'}" if n else ""


# ------------------------------------------------------------------ the saved list

def _dir() -> Path:
    from .config import get_config
    return get_config().home / "news"


def save(data: dict, day: dt.date, folder: Path | None = None) -> Path | None:
    """The numbered headlines of the edition that reached the device on
    `day`. Called only after delivery, so a number always names a line that
    is on paper; a re-sent edition replaces the day's list with the one it
    printed."""
    items = [{"n": it["n"], "title": it["title"], "link": it.get("link", ""),
              "source": it.get("source", "")}
             for group in data["groups"].values() for it in group if it.get("n")]
    if not items:
        return None
    folder = folder or _dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{day.isoformat()}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"day": day.isoformat(), "items": items},
                              ensure_ascii=False, indent=1))
    tmp.replace(path)
    return path


def load(day: dt.date | None = None, folder: Path | None = None) -> tuple[dt.date, list[dict]] | None:
    """The list printed on `day`, or with no day the newest one."""
    folder = folder or _dir()
    if day is not None:
        path = folder / f"{day.isoformat()}.json"
    else:
        days = sorted(p for p in folder.glob("????-??-??.json")) if folder.is_dir() else []
        path = days[-1] if days else None
    if path is None or not path.exists():
        return None
    try:
        saved = json.loads(path.read_text())
        return dt.date.fromisoformat(saved["day"]), list(saved["items"])
    except (ValueError, KeyError, TypeError) as e:
        log.warning("news list %s unreadable: %s", path, e)
        return None


def lookup(numbers: list[int], day: dt.date | None = None,
           folder: Path | None = None) -> tuple[dt.date | None, list[dict], list[int]]:
    """(the day looked in, the items found in the order asked, the numbers
    that name nothing). No saved list is a day of None and every number
    unknown, never an exception."""
    got = load(day, folder)
    if got is None:
        return None, [], list(numbers)
    when, items = got
    by_n = {it["n"]: it for it in items}
    return (when, [by_n[n] for n in numbers if n in by_n],
            [n for n in numbers if n not in by_n])
