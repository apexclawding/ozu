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

Every headline carries a code (three characters, unique over the last
CODE_DAYS of lists, see "codes" below), and the list is saved once the
edition has reached the device (`save`, a JSON file per day under
`<home>/news/`), so the code on paper finds the story from somewhere a link
can be opened: `ozu news <code>` prints the story's opening sentences and
its link, and any other channel can call `lookup_codes` and `gist`. The
links are not printed because a reader that cannot open a link gains nothing
from seeing one (measured on an e-ink device: a URI annotation in a sent PDF
did nothing when tapped), and a URL on paper is a line of noise per
headline. An aggregator's item is saved with the story's own address, not
the aggregator's permalink (`AGGREGATORS`). The codes are plain text, never
a box, so they mean nothing to the annotation pass. OZU_NEWS_HINT replaces
the faint line that says how to use them, for an install that looks codes up
some other way. Lists saved before codes carry numbers; `lookup` still
answers those.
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


def clean(title: str, limit: int | None = TITLE_MAX) -> str:
    """A headline as it may be printed: plain, one line, no box, bounded.
    `limit=None` keeps it whole (the saved list keeps the full headline for
    the reply, which is not paper)."""
    t = html.unescape(_TAGS.sub("", html.unescape(title or "")))
    t = _BOXES.sub("", _CONTROL.sub("", t))
    t = re.sub(r"\s+", " ", t).strip()
    if limit and len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0].rstrip(",;:—–-") + " …"
    return t


def host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


# An aggregator's item links to its own permalink, which is not the story: a
# reply carrying `techmeme.com/261208/p1#a261208p1` sends the reader to a
# page of forty headlines. These feeds put the original article in the
# item's description, first among the links that leave the aggregator's own
# site, so the story's address is read from there. Only for these hosts: an
# ordinary blog's description links to its sources, and replacing its own
# link with the first of those would swap the post for something it cites.
AGGREGATORS = ("techmeme.com", "mediagazer.com", "memeorandum.com")
EXCERPT_MAX = 600
_HREF = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)


def _origin(link: str, desc: str) -> str:
    """The original article behind an aggregator item, or ""."""
    own = host(link)
    if not own or not any(own == a or own.endswith("." + a) for a in AGGREGATORS):
        return ""
    for href in _HREF.findall(desc or ""):
        href = html.unescape(href).strip()
        p = urlsplit(href)
        if (p.scheme in ("http", "https") and p.hostname
                and not host(href).endswith(own) and p.path.strip("/")):
            return href
    return ""


def _excerpt(desc: str, title: str) -> str:
    """The feed's own text for an item, as plain words, the headline left
    out. Never printed — it is the reply's fallback when the article itself
    cannot be read."""
    t = clean(desc, limit=None)
    head = clean(title, limit=None)
    if head and head in t:
        t = t[t.index(head) + len(head):]
    t = t.strip(" -—–:·|")
    if len(t) > EXCERPT_MAX:
        t = t[:EXCERPT_MAX].rsplit(" ", 1)[0] + " …"
    return t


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
        title, link, when, cats, desc = "", "", None, [], ""
        for ch in el:
            name = _local(ch)
            if name == "title":
                title = "".join(ch.itertext())
            elif name in ("description", "summary", "content", "encoded") and not desc:
                desc = "".join(ch.itertext())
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
        full = clean(title, limit=None)
        if full:
            out.append({"title": clean(title), "full": full, "link": link,
                        "origin": _origin(link, desc), "excerpt": _excerpt(desc, title),
                        "when": when, "cats": cats})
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
        out.append({"title": title, "full": clean(h.get("title") or "", limit=None),
                    "link": link, "excerpt": "", "meta": " · ".join(meta)})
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
        # the story's own address where an aggregator names it; the
        # aggregator's permalink stays as `via`
        link = it["origin"] or it["link"]
        meta = [feed.label, host(link) if it["origin"] else "", _ago(it["when"], now)]
        out.append({"title": it["title"], "full": it["full"], "link": link,
                    "via": it["link"] if it["origin"] else "", "excerpt": it["excerpt"],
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
           fetch: Fetch | None = None, history: Path | None = None) -> dict | None:
    """The page's rows, or None when nothing was fetched or no feed is set.
    Never raises on a feed: a failure is a name on the page. `history` is
    the folder of saved lists whose codes a new code must not repeat; with
    the configured feeds it is the configured folder."""
    if feeds is None:
        from .config import get_config
        path = get_config().news_feeds
        if not path:
            return None
        history = history or _dir()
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
    assign_codes([it for items in groups.values() for it in items],
                 taken(history, now.date()) if history else {})
    return {"groups": groups, "missing": missing,
            "count": sum(len(v) for v in groups.values()),
            "since": now - dt.timedelta(hours=WINDOW_HOURS)}


# ------------------------------------------------------------------ the page

TITLE = "Tech, last 24h"


HINT = "For a headline's story and link: ozu news <code>"


def hint() -> str:
    return os.environ.get("OZU_NEWS_HINT", "").strip() or HINT


def body(doc, data: dict) -> None:
    for group, items in data["groups"].items():
        doc.heading(group)
        for it in items:
            doc.note(f"{it['code']} · {it['title']}" if it.get("code") else it["title"])
            doc.para(it["meta"], cls="faint")
    if not data["groups"]:
        doc.zero("Nothing new in your feeds since yesterday morning.")
    elif any(it.get("code") and it.get("link") for items in data["groups"].values()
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
    """The coded headlines of the edition that reached the device on `day`.
    Called only after delivery, so a code always names a line that is on
    paper; a re-sent edition replaces the day's list with the one it
    printed. The full headline and the feed's excerpt ride along for the
    reply, which is not paper."""
    items = [{"code": it["code"], "title": it["title"],
              "full": it.get("full") or it["title"], "link": it.get("link", ""),
              "via": it.get("via", ""), "source": it.get("source", ""),
              "excerpt": it.get("excerpt", "")}
             for group in data["groups"].values() for it in group if it.get("code")]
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
    by_n = {it["n"]: it for it in items if "n" in it}
    return (when, [by_n[n] for n in numbers if n in by_n],
            [n for n in numbers if n not in by_n])


# ------------------------------------------------------------------ codes
#
# A number names a line only inside one list, and the owner reads more than
# one list a day — so "7" asked on WhatsApp cannot say which. Every headline
# carries a code instead, three characters unique over CODE_DAYS of saved
# lists, so a code needs no date and no edition beside it. It is derived
# from the story (its canonical link, else its headline), so the same story
# printed again keeps its code; a clash with a different story in the window
# moves to the next free code. The alphabet leaves out what reads or types
# as something else from paper (I/1, O/0, S/5, Z/2, B/8, L), and a code
# always starts with a letter so it never reads as a number. Lists saved
# before codes carry numbers, and `lookup` still answers those.

CODE_FIRST = "ACDEFGHJKMNPQRTUVWXY"
CODE_REST = CODE_FIRST + "34679"
CODE_SPACE = len(CODE_FIRST) * len(CODE_REST) ** 2
CODE_DAYS = 60
CODE_RE = re.compile(rf"^[{CODE_FIRST}][{CODE_REST}]{{2}}$")


def _story(it: dict) -> str:
    if it.get("link"):
        from .articles import canonical
        return canonical(it["link"])
    return "title:" + _key(it.get("full") or it.get("title") or "")


def _code_at(i: int) -> str:
    i %= CODE_SPACE
    r = len(CODE_REST)
    return CODE_FIRST[i // (r * r)] + CODE_REST[(i // r) % r] + CODE_REST[i % r]


def assign_codes(items: list[dict], taken: dict[str, str]) -> None:
    """Give each item a code no other story holds in `taken` (code → story),
    and record it there."""
    import hashlib
    for it in items:
        story = _story(it)
        start = int(hashlib.sha1(story.encode()).hexdigest(), 16)
        for probe in range(CODE_SPACE):
            code = _code_at(start + probe)
            if taken.get(code, story) == story:
                break
        it["code"] = code
        taken[code] = story


def _saved(folder: Path, today: dt.date | None, days: int = CODE_DAYS):
    """(day, items) of every saved list in the window, newest first."""
    if not folder or not folder.is_dir():
        return
    for path in sorted(folder.glob("????-??-??.json"), reverse=True):
        try:
            day = dt.date.fromisoformat(path.stem)
        except ValueError:
            continue
        if today and not (dt.timedelta(0) <= today - day < dt.timedelta(days=days)):
            continue
        try:
            yield day, list(json.loads(path.read_text())["items"])
        except (ValueError, KeyError, TypeError, OSError) as e:
            log.warning("news list %s unreadable: %s", path, e)


def taken(folder: Path | None, today: dt.date) -> dict[str, str]:
    """Code → story for every code printed in the window."""
    out: dict[str, str] = {}
    for _day, items in _saved(folder or _dir(), today):
        for it in items:
            if it.get("code"):
                out.setdefault(it["code"], _story(it))
    return out


def normalise_code(token: str) -> str | None:
    t = token.strip().upper()
    return t if CODE_RE.match(t) else None


def lookup_codes(codes: list[str], today: dt.date | None = None,
                 folder: Path | None = None) -> tuple[list[dict], list[str]]:
    """(the items found, each with the `day` it was printed, in the order
    asked; the codes that name nothing in the window). The newest printing
    of a story wins."""
    today = today or dt.date.today()
    want = list(dict.fromkeys(c.upper() for c in codes))
    found: dict[str, dict] = {}
    for day, items in _saved(folder or _dir(), today):
        for it in items:
            c = it.get("code")
            if c in want and c not in found:
                found[c] = {**it, "day": day}
        if len(found) == len(want):
            break
    return [found[c] for c in want if c in found], [c for c in want if c not in found]


# ------------------------------------------------------------------ the gist
#
# What a code answers with: the story's opening sentences, so the reply is
# worth reading before the link is opened. Read by code, not a model — no
# cost, nothing invented, and nothing in the page can steer anything: the
# text goes to the owner and nowhere else. The fetch is `articles.fetch`,
# whose checks refuse any address that is not public at every hop (the
# link came out of a feed, which is someone else's text). A page that will
# not give its text — a paywall, a bot wall — falls back to its own summary
# line, then to the feed's excerpt; nothing at all is an empty gist, never
# an error.

GIST_SENTENCES = 3
GIST_MAX = 500
GIST_PARA_MIN = 12          # words: shorter paragraphs are bylines and captions
_SENTENCE = re.compile(r"(?<=[.!?…])[\"”’)]?\s+(?=[\"“‘(A-Z0-9])")
_MD = re.compile(r"^\s*(#+|[-*>]|\d+\.)\s+|[*_`]+|!?\[([^\]]*)\]\([^)]*\)")


def sentences(text: str, n: int = GIST_SENTENCES, limit: int = GIST_MAX,
              min_words: int = GIST_PARA_MIN) -> str:
    """The first `n` sentences of the first real paragraphs of `text`. A
    paragraph under `min_words` is skipped as a byline or a caption — on a
    page; the feed's excerpt is a single short line by design and passes 1."""
    paras = []
    for raw in re.split(r"\n\s*\n|\n", text or ""):
        p = clean(_MD.sub(lambda m: m.group(2) or "", raw), limit=None)
        if len(p.split()) >= min_words:
            paras.append(p)
        if sum(len(_SENTENCE.split(x)) for x in paras) >= n:
            break
    out = " ".join(" ".join(paras).split())
    if not out:
        return ""
    parts = _SENTENCE.split(out)
    out = " ".join(parts[:n])
    if len(out) > limit:
        out = out[:limit].rsplit(" ", 1)[0].rstrip(",;:—–-") + " …"
    return out


def _read_story(url: str) -> str:
    from . import articles
    final, ctype, data, status = articles.fetch(
        url, accept="text/html,application/xhtml+xml;q=0.9,*/*;q=0.5")
    if status >= 400 or ("html" not in ctype and "xml" not in ctype and ctype):
        return ""
    page = data.decode("utf-8", "replace")
    import trafilatura
    text = trafilatura.extract(page, url=final, include_images=False, include_links=False,
                               include_tables=False, favor_precision=True) or ""
    walled = any(rx.search(page[:20000]) for _why, rx in articles.BLOCKED)
    if len(text.split()) >= articles.MIN_WORDS and not (walled and len(text.split()) < 150):
        return text
    if walled:
        return ""
    return articles._meta(page, "og:description") or articles._meta(page, "description")


def gist(item: dict, read: Callable[[str], str] | None = None) -> str:
    """A few sentences of the story behind a saved item, or ""."""
    text = ""
    if item.get("link"):
        try:
            text = sentences((read or _read_story)(item["link"]))
        except Exception as e:  # noqa: BLE001 - a gist is a courtesy, never a failure
            log.info("news gist: %s unreadable: %s", host(item["link"]), e)
    # the excerpt is one line, often under GIST_PARA_MIN words (Techmeme's
    # run 8-15): held to the page's byline filter it vanished, and a
    # paywalled story came back with no gist at all
    return text or sentences(item.get("excerpt") or "", min_words=1)
