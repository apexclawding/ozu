"""The Morning's "Tech, last 24h" page (news.py): feeds parsed in all three
dialects, the 24-hour window, a headline made safe to print, one failing feed
never costing the page, and the page never making an edition on its own."""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_pipeline import env  # noqa: F401,E402 — shared fixture

NOW = dt.datetime(2026, 11, 30, 6, 0, tzinfo=dt.timezone.utc)

RSS2 = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>
<item><title>Fresh &amp; new: chips</title><link>https://a.example/1</link>
  <pubDate>Mon, 30 Nov 2026 04:00:00 +0000</pubDate><category>BUSINESS</category></item>
<item><title>Yesterday morning</title><link>https://a.example/2</link>
  <pubDate>Sun, 29 Nov 2026 07:00:00 +0000</pubDate><category>SPORTS</category></item>
<item><title>Two days old</title><link>https://a.example/3</link>
  <pubDate>Sat, 28 Nov 2026 05:00:00 +0000</pubDate><category>BUSINESS</category></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title type="html">&lt;i&gt;Kernel&lt;/i&gt; 7.0 ships</title>
  <link rel="alternate" href="https://b.example/k"/><updated>2026-11-30T02:00:00Z</updated></entry>
<entry><title>Old news</title><link href="https://b.example/o"/>
  <updated>2026-11-20T02:00:00Z</updated></entry>
</feed>"""

RDF = b"""<?xml version="1.0"?><rdf:RDF xmlns="http://purl.org/rss/1.0/"
 xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<channel rdf:about="https://c.example/"><title>c</title></channel>
<item rdf:about="https://c.example/business/robots"><title>Robot carts</title>
  <link>https://c.example/business/robots</link></item>
<item rdf:about="https://c.example/opinion/x"><title>An opinion</title>
  <link>https://c.example/opinion/x</link></item>
<item rdf:about="https://c.example/tech/chips"><title>Chip plant</title>
  <link>https://c.example/tech/chips</link></item>
</rdf:RDF>"""

HN = json.dumps({"hits": [
    {"title": "Small one", "url": "https://d.example/s", "points": 40,
     "num_comments": 3, "objectID": "1"},
    {"title": "Big one", "url": "https://www.d.example/b", "points": 900,
     "num_comments": 400, "objectID": "2"},
    {"title": "Ask HN: anything?", "url": None, "points": 300,
     "num_comments": 250, "objectID": "3"},
]}).encode()


def _fetcher(pages: dict):
    seen = []

    def fetch(url, accept):
        seen.append(url)
        for key, body in pages.items():
            if url.startswith(key):
                if isinstance(body, Exception):
                    raise body
                return body
        raise AssertionError(f"unexpected fetch {url}")
    fetch.seen = seen
    return fetch


def test_three_dialects_parse_to_the_same_shape():
    from ozu.news import parse_feed
    rss = parse_feed(RSS2)
    assert rss[0]["title"] == "Fresh & new: chips"
    assert rss[0]["when"] == NOW - dt.timedelta(hours=2)
    assert rss[0]["cats"] == ["BUSINESS"]
    atom = parse_feed(ATOM)
    assert atom[0] == {"title": "Kernel 7.0 ships", "link": "https://b.example/k",
                       "when": NOW - dt.timedelta(hours=4), "cats": []}
    rdf = parse_feed(RDF)
    assert [i["title"] for i in rdf] == ["Robot carts", "An opinion", "Chip plant"]
    assert rdf[0]["when"] is None


def test_the_window_the_take_and_the_match():
    from ozu.news import Feed, gather
    feeds = [Feed("World", "Paper", "https://a.example/feed", 5, "BUSINESS"),
             Feed("World", "Blog", "https://b.example/feed", 5),
             Feed("Section", "Daily", "https://c.example/rss", 1, r"/(business|tech)/")]
    data = gather(feeds, now=NOW, fetch=_fetcher(
        {"https://a.": RSS2, "https://b.": ATOM, "https://c.": RDF}))
    world = [i["title"] for i in data["groups"]["World"]]
    # BUSINESS only, and inside 24h: the SPORTS item and the 2-day-old one are out
    assert world == ["Fresh & new: chips", "Kernel 7.0 ships"]
    assert data["groups"]["World"][0]["meta"] == "Paper · 2h ago"
    # undated items are current; take=1 keeps the head of the filtered feed
    assert [i["title"] for i in data["groups"]["Section"]] == ["Robot carts"]
    assert data["count"] == 3 and data["missing"] == []


def test_hacker_news_is_ranked_by_points_and_asks_for_the_last_day():
    from ozu.news import Feed, gather
    fetch = _fetcher({"https://hn.algolia.com/": HN})
    data = gather([Feed("Headlines", "Hacker News", "hn", 2)], now=NOW, fetch=fetch)
    items = data["groups"]["Headlines"]
    assert [i["title"] for i in items] == ["Big one", "Ask HN: anything?"]
    assert items[0]["meta"] == "Hacker News · 900 points · 400 comments · d.example"
    assert items[1]["link"] == "https://news.ycombinator.com/item?id=3"
    since = int((NOW - dt.timedelta(hours=24)).timestamp())
    assert f"created_at_i%3E{since}" in fetch.seen[0]


def test_a_headline_is_made_safe_to_print():
    from ozu.news import TITLE_MAX, clean
    # a printed box is a checkbox to the annotation pass (invariant 5)
    assert clean("☐ Buy the dip [ ] now [x] done") == "Buy the dip now done"
    assert clean("<b>Bold</b>‮ &amp;\x07 co") == "Bold & co"
    long = clean("word " * 60)
    assert len(long) <= TITLE_MAX + 2 and long.endswith(" …")


def test_entities_are_never_expanded():
    from ozu.news import parse_feed
    bomb = b"""<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "AAAAAAAAAA">
    <!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;"><!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">
    <!ENTITY x SYSTEM "file:///etc/passwd">]>
    <rss><channel><item><title>T &c; &x;</title><link>https://e.example/</link></item></channel></rss>"""
    items = parse_feed(bomb)
    assert len(items) <= 1
    assert all("AAAA" not in i["title"] and "root:" not in i["title"] for i in items)


def test_a_failing_feed_is_named_and_the_rest_still_print():
    from ozu.news import Feed, body, gather
    from ozu.articles import Unreadable
    feeds = [Feed("World", "Blog", "https://b.example/feed"),
             Feed("World", "Down", "https://z.example/feed")]
    data = gather(feeds, now=NOW, fetch=_fetcher(
        {"https://b.": ATOM, "https://z.": Unreadable("z.example answered 503")}))
    assert data["missing"] == ["Down"] and data["count"] == 1

    class Doc:
        def __init__(self):
            self.out = []

        def __getattr__(self, name):
            return lambda *a, **k: self.out.append((name, a))
    d = Doc()
    body(d, data)
    assert ("heading", ("World",)) in d.out
    assert ("para", ("Could not be fetched: Down",)) in d.out
    # every feed down: no page at all
    assert gather(feeds[1:], now=NOW, fetch=_fetcher(
        {"https://z.": Unreadable("down")})) is None


def test_the_same_story_prints_once():
    from ozu.news import Feed, gather
    dup = ATOM.replace(b"https://b.example/k", b"https://www.b.example/k/")
    feeds = [Feed("A", "One", "https://b.example/feed"),
             Feed("B", "Two", "https://x.example/feed")]
    data = gather(feeds, now=NOW, fetch=_fetcher(
        {"https://b.": ATOM, "https://x.": dup}))
    assert list(data["groups"]) == ["A"] and data["count"] == 1


def test_the_feed_file_skips_bad_lines(tmp_path):
    from ozu.news import load_feeds
    p = tmp_path / "feeds"
    p.write_text("# comment\n\nHeadlines | HN | hn | 4\n"
                 "World | NP | https://j.example/feed | 2 | BUSINESS\n"
                 "World | DL | https://n.example/rss | 2 | /(business|tech)/\n"
                 "broken line\nX | Y | https://y.example | many\n"
                 "X | Z | https://z.example | 1 | (unclosed\n"
                 "Dev | Blog | https://b.example/feed\n")
    feeds = load_feeds(p)
    assert [(f.label, f.take, f.match) for f in feeds] == [
        ("HN", 4, ""), ("NP", 2, "BUSINESS"), ("DL", 2, "/(business|tech)/"),
        ("Blog", 2, "")]


def test_the_morning_carries_the_page_and_the_page_never_makes_one(env, monkeypatch, tmp_path):
    from ozu import db, edition, news
    from ozu.config import get_config
    con = db.connect(get_config().db_path)
    edition.ensure_ledgers(con)
    page = {"groups": {"Headlines": [{"title": "Big one", "link": "https://d.example/b",
                                      "meta": "Hacker News · 900 points"}]},
            "missing": [], "count": 1, "since": NOW}
    monkeypatch.setattr(news, "gather", lambda *a, **k: page)
    # nothing else to say: headlines alone send nothing
    monkeypatch.setattr("ozu.brief.gather", lambda con, today: None)
    assert edition.gather(con, "morning", dt.date(2026, 11, 30)) is None

    brief = {"today": dt.date(2026, 11, 30), "due": [], "next": [], "longest": None,
             "more": 0, "oldest": None, "waiting": [], "lately": []}
    monkeypatch.setattr("ozu.brief.gather", lambda con, today: brief)
    data = edition.gather(con, "morning", dt.date(2026, 11, 30))
    assert data["news"] is page
    assert edition.gather(con, "evening", dt.date(2026, 11, 30)) is None

    # a broken news module is a missing page, never a missing edition
    def boom(*a, **k):
        raise RuntimeError("parser exploded")
    monkeypatch.setattr(news, "gather", boom)
    data = edition.gather(con, "morning", dt.date(2026, 11, 30))
    assert data is not None and data["news"] is None


def test_the_page_renders_with_its_section_and_cover_line(tmp_path, env):
    import fitz
    from ozu.digest_pdf import _cover_line, _edition_sections, build_edition_pdf
    data = {"kind": "morning", "date": "2026-11-30", "weekday": "Monday 30 November 2026",
            "stamp": "2026-11-30 07:00", "mail": None, "results": [], "learn": None,
            "digest": None, "wiki": None, "trouble": None, "brief": None,
            "news": {"groups": {"World": [{"title": "Robot carts", "link": "",
                                           "meta": "Daily"}]},
                     "missing": ["Down"], "count": 1, "since": NOW}}
    sections = _edition_sections(data)
    assert [s["title"] for s in sections] == ["Tech, last 24h"]
    assert "1 tech headline" in _cover_line(data, sections)
    out = build_edition_pdf(data, tmp_path / "m.pdf")
    text = "".join(p.get_text() for p in fitz.open(out))
    assert "Robot carts" in text and "Could not be fetched: Down" in text
    assert "☐" not in text.split("Tech, last 24h", 1)[1].split("Annotate", 1)[0]


# ------------------------------------------------------------------ numbers

def _page():
    from ozu.news import Feed, gather
    feeds = [Feed("World", "Paper", "https://a.example/feed", 5, "BUSINESS"),
             Feed("World", "Blog", "https://b.example/feed", 5),
             Feed("Section", "Daily", "https://c.example/rss", 2, r"/(business|tech)/")]
    return gather(feeds, now=NOW, fetch=_fetcher(
        {"https://a.": RSS2, "https://b.": ATOM, "https://c.": RDF}))


def test_headlines_are_numbered_in_the_order_they_print(monkeypatch):
    """A device that cannot open a link (a URI annotation in a sent PDF did
    nothing when tapped) still carries a number, and the number is the key
    to the link."""
    from ozu.news import body
    data = _page()
    rows = [(it["n"], it["title"], it["source"]) for g in data["groups"].values() for it in g]
    assert rows == [(1, "Fresh & new: chips", "Paper"), (2, "Kernel 7.0 ships", "Blog"),
                    (3, "Robot carts", "Daily"), (4, "Chip plant", "Daily")]

    class Doc:
        def __init__(self):
            self.out = []

        def __getattr__(self, name):
            return lambda *a, **k: self.out.append((name, a))
    monkeypatch.delenv("OZU_NEWS_HINT", raising=False)
    d = Doc()
    body(d, data)
    assert ("note", ("1 · Fresh & new: chips",)) in d.out
    assert ("note", ("4 · Chip plant",)) in d.out
    assert ("para", ("For a headline's link: ozu news <number>",)) in d.out
    # an install that looks numbers up elsewhere says so instead
    monkeypatch.setenv("OZU_NEWS_HINT", "Ask the bot for a number")
    d = Doc()
    body(d, data)
    assert ("para", ("Ask the bot for a number",)) in d.out


def test_the_list_is_saved_and_looked_up_by_number(tmp_path):
    from ozu import news
    data = _page()
    path = news.save(data, dt.date(2026, 11, 30), tmp_path)
    assert path.name == "2026-11-30.json"
    when, found, unknown = news.lookup([3, 1, 9], folder=tmp_path)
    assert when == dt.date(2026, 11, 30)
    assert [(i["n"], i["link"]) for i in found] == [
        (3, "https://c.example/business/robots"), (1, "https://a.example/1")]
    assert unknown == [9]
    # the newest day wins unless a day is named
    later = {"groups": {"X": [{"n": 1, "title": "Later", "link": "https://l.example/",
                               "meta": "L", "source": "L"}]}}
    news.save(later, dt.date(2026, 12, 1), tmp_path)
    assert news.lookup([1], folder=tmp_path)[1][0]["title"] == "Later"
    assert news.lookup([1], dt.date(2026, 11, 30), tmp_path)[1][0]["title"] == "Fresh & new: chips"
    # nothing saved: an answer, not an exception
    assert news.lookup([1], folder=tmp_path / "none") == (None, [], [1])
    assert news.lookup([1], dt.date(2026, 1, 1), tmp_path) == (None, [], [1])


def test_the_list_is_saved_only_once_the_edition_reached_the_device(env, monkeypatch):
    from ozu import delivery, digest_pdf, edition, news
    from ozu.config import get_config
    data = _page()
    brief = {"today": dt.date(2026, 11, 30), "due": [], "next": [], "longest": None,
             "more": 0, "oldest": None, "waiting": [], "lately": []}
    monkeypatch.setattr("ozu.brief.gather", lambda con, today: brief)
    monkeypatch.setattr(news, "gather", lambda *a, **k: data)
    monkeypatch.setattr(digest_pdf, "build_edition_pdf", lambda d, out: out)
    saved = get_config().home / "news" / "2026-11-30.json"

    monkeypatch.setattr(delivery, "send", lambda *a, **k: False)
    assert edition.send("morning", dt.date(2026, 11, 30)) is False
    assert not saved.exists()                    # not on paper, so no numbers

    monkeypatch.setattr(delivery, "send", lambda *a, **k: True)
    assert edition.send("morning", dt.date(2026, 11, 30)) is True
    assert json.loads(saved.read_text())["items"][0]["link"] == "https://a.example/1"


def test_the_cli_prints_the_link_behind_a_number(env, monkeypatch, capsys):
    from ozu import news, pipeline
    from ozu.config import get_config
    news.save(_page(), dt.date(2026, 11, 30), get_config().home / "news")
    monkeypatch.setattr(sys, "argv", ["ozu", "news", "3", "12"])
    pipeline.main()
    out = capsys.readouterr().out
    assert "3 · Robot carts (Daily)\n  https://c.example/business/robots" in out
    assert "not on the list of 2026-11-30: 12" in out
    monkeypatch.setattr(sys, "argv", ["ozu", "news"])
    pipeline.main()
    assert "  4 Chip plant  (Daily)" in capsys.readouterr().out
