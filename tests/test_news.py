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
    assert atom[0] == {"title": "Kernel 7.0 ships", "full": "Kernel 7.0 ships",
                       "link": "https://b.example/k", "origin": "", "excerpt": "",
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


def test_every_headline_prints_a_code_and_the_code_is_the_key(monkeypatch):
    """A device that cannot open a link (a URI annotation in a sent PDF did
    nothing when tapped) still carries a code, and the code is the key to
    the story. Not a number: a number only names a line inside one list,
    and more than one list is read in a day."""
    from ozu import news
    data = _page()
    items = [it for g in data["groups"].values() for it in g]
    assert [it["title"] for it in items] == [
        "Fresh & new: chips", "Kernel 7.0 ships", "Robot carts", "Chip plant"]
    codes = [it["code"] for it in items]
    assert len(set(codes)) == 4 and all(news.CODE_RE.match(c) for c in codes)
    assert "n" not in items[0]

    class Doc:
        def __init__(self):
            self.out = []

        def __getattr__(self, name):
            return lambda *a, **k: self.out.append((name, a))
    monkeypatch.delenv("OZU_NEWS_HINT", raising=False)
    d = Doc()
    news.body(d, data)
    assert ("note", (f"{codes[0]} · Fresh & new: chips",)) in d.out
    assert ("para", ("For a headline's story and link: ozu news <code>",)) in d.out
    # an install that looks codes up elsewhere says so instead
    monkeypatch.setenv("OZU_NEWS_HINT", "Ask the bot for a code")
    d = Doc()
    news.body(d, data)
    assert ("para", ("Ask the bot for a code",)) in d.out


def test_a_code_reads_from_paper_and_never_as_a_number():
    from ozu import news
    for bad in "IL1O0S5Z2B8":
        assert bad not in news.CODE_REST
    assert not any(c.isdigit() for c in news.CODE_FIRST)
    assert news.normalise_code(" k7m ") == "K7M"
    assert news.normalise_code("7KM") is None and news.normalise_code("KO7") is None


def test_the_same_story_keeps_its_code_and_a_clash_moves_on(tmp_path):
    from ozu import news
    a = {"title": "A", "link": "https://x.example/a?utm_source=feed"}
    b = {"title": "B", "link": "https://x.example/b"}
    news.assign_codes([a], {})
    again = {"title": "A, retitled", "link": "https://x.example/a"}
    news.assign_codes([again], {a["code"]: news._story(a)})
    assert again["code"] == a["code"], "the same story, printed again"
    # b hashed onto a's code would move to the next free one
    taken = {}
    news.assign_codes([a], taken)
    clash = {"title": "C", "link": "https://x.example/c"}
    import hashlib
    start = int(hashlib.sha1(news._story(clash).encode()).hexdigest(), 16)
    taken[news._code_at(start)] = "someone else"
    news.assign_codes([clash, b], taken)
    assert clash["code"] == news._code_at(start + 1)
    assert len({a["code"], b["code"], clash["code"]}) == 3


def test_codes_are_unique_across_the_saved_window(tmp_path):
    """gather reads the codes already printed: a new story never takes a code
    a different story holds inside CODE_DAYS."""
    from ozu import news
    day1 = _page()
    news.save(day1, NOW.date() - dt.timedelta(days=1), tmp_path)
    held = news.taken(tmp_path, NOW.date())
    assert set(held) == {it["code"] for g in day1["groups"].values() for it in g}
    other = {"title": "Other", "link": "https://o.example/1"}
    import hashlib
    start = int(hashlib.sha1(news._story(other).encode()).hexdigest(), 16)
    # force the clash: pretend the new story hashes onto a held code
    code = next(iter(held))
    held_story = held[code]
    news.assign_codes([other], {code: held_story} | {news._code_at(start): held_story})
    assert other["code"] != news._code_at(start)
    # out of the window, a code is free again
    assert news.taken(tmp_path, NOW.date() + dt.timedelta(days=news.CODE_DAYS)) == {}


def test_the_list_is_saved_and_looked_up_by_code(tmp_path):
    from ozu import news
    data = _page()
    path = news.save(data, dt.date(2026, 11, 30), tmp_path)
    assert path.name == "2026-11-30.json"
    first = data["groups"]["World"][0]
    saved = json.loads(path.read_text())["items"][0]
    assert saved["code"] == first["code"] and saved["full"] == "Fresh & new: chips"
    later = {"groups": {"X": [{"code": first["code"], "title": "Same story, later",
                               "link": first["link"], "meta": "L", "source": "L"}]}}
    news.save(later, dt.date(2026, 12, 1), tmp_path)
    found, unknown = news.lookup_codes([first["code"].lower(), "XXX"],
                                       dt.date(2026, 12, 2), tmp_path)
    assert [(i["title"], i["day"]) for i in found] == [("Same story, later", dt.date(2026, 12, 1))]
    assert unknown == ["XXX"]
    # outside the window it names nothing
    assert news.lookup_codes([first["code"]], dt.date(2027, 6, 1), tmp_path)[1] == [first["code"]]
    assert news.lookup_codes(["K7M"], folder=tmp_path / "none") == ([], ["K7M"])


def test_a_list_printed_before_codes_is_still_looked_up_by_number(tmp_path):
    """Mornings with numbers are on the device and stay there for months."""
    from ozu import news
    (tmp_path / "2026-12-07.json").write_text(json.dumps({"day": "2026-12-07", "items": [
        {"n": 1, "title": "One", "link": "https://o.example/1", "source": "S"},
        {"n": 7, "title": "Seven", "link": "https://o.example/7", "source": "S"}]}))
    when, found, unknown = news.lookup([7, 9], dt.date(2026, 12, 7), tmp_path)
    assert (when, [i["title"] for i in found], unknown) == (dt.date(2026, 12, 7), ["Seven"], [9])
    assert news.lookup([1], folder=tmp_path / "none") == (None, [], [1])
    # a list with codes answers no number, without an error
    news.save(_page(), dt.date(2026, 12, 8), tmp_path)
    assert news.lookup([1], dt.date(2026, 12, 8), tmp_path)[2] == [1]


TECHMEME = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Techmeme</title>
<item><title>A look at a studio that raised $60M for AI films (Variety)</title>
<link>https://www.techmeme.com/261208/p10#a261208p10</link>
<description>&lt;A HREF="https://variety.com/2026/biz/news/studio-1236963668/"&gt;&lt;IMG
 SRC="http://www.techmeme.com/261208/i10.jpg"&gt;&lt;/A&gt;
&lt;P&gt;&lt;A HREF="https://www.techmeme.com/261208/p10#a261208p10" TITLE="Techmeme permalink"&gt;&lt;/A&gt;
&lt;A HREF="http://www.variety.com/"&gt;Variety&lt;/A&gt;:&lt;BR&gt;
&lt;B&gt;A look at a studio that raised $60M for AI films (Variety)&lt;/B&gt;
 &amp;nbsp; &amp;mdash;&amp;nbsp; The studio pairs its video model with human crews.</description>
<pubDate>Mon, 30 Nov 2026 04:40:01 +0000</pubDate></item>
</channel></rss>"""

BLOG = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>b</title>
<item><title>My take on the studio</title><link>https://blog.example/take</link>
<description>&lt;a href="https://variety.com/2026/biz/news/studio-1236963668/"&gt;Variety&lt;/a&gt; says...</description>
<pubDate>Mon, 30 Nov 2026 04:00:00 +0000</pubDate></item></channel></rss>"""


def test_an_aggregator_item_is_saved_with_the_story_and_not_the_permalink():
    """`Ozu news 7` once answered with a Techmeme permalink: a page of forty
    headlines, not the story. The story's address is in the item's own
    description, first among the links that leave the aggregator."""
    from ozu.news import Feed, gather
    data = gather([Feed("H", "Techmeme", "https://www.techmeme.com/feed.xml", 2),
                   Feed("H", "Blog", "https://blog.example/feed", 2)],
                  now=NOW, fetch=_fetcher({"https://www.techmeme.": TECHMEME,
                                           "https://blog.": BLOG}))
    tm, blog = data["groups"]["H"]
    assert tm["link"] == "https://variety.com/2026/biz/news/studio-1236963668/"
    assert tm["via"] == "https://www.techmeme.com/261208/p10#a261208p10"
    assert tm["meta"].startswith("Techmeme · variety.com · ")
    assert tm["excerpt"] == "The studio pairs its video model with human crews."
    # an ordinary feed keeps its own link, whatever its description cites
    assert blog["link"] == "https://blog.example/take" and blog["via"] == ""


def test_the_gist_is_the_story_s_opening_sentences_or_the_feed_s_excerpt():
    from ozu import news
    story = ("By A. Writer\n\n"
             "The studio raised $60M in October at a $1B valuation. It pairs its "
             "video model with human crews on every film. Critics are unsure. "
             "A fourth sentence that should not appear in the gist at all.\n\n"
             "Later paragraph.")
    item = {"link": "https://variety.com/x", "excerpt": "The feed's own words, long enough to count as a paragraph here."}
    g = news.gist(item, read=lambda url: story)
    assert g.startswith("The studio raised $60M") and "Critics are unsure." in g
    assert "fourth" not in g and "By A. Writer" not in g
    # an unreadable page falls back to the feed's excerpt, never an error
    def boom(url):
        raise RuntimeError("403")
    assert news.gist(item, read=boom) == item["excerpt"]
    assert news.gist(item, read=lambda url: "") == item["excerpt"]
    assert news.gist({"link": "", "excerpt": ""}) == ""
    # a feed's excerpt is often one short line, and still the fallback
    short = {"link": "https://wall.example/x",
             "excerpt": "The studio pairs its video model with human crews."}
    assert news.gist(short, read=boom) == short["excerpt"]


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


def test_the_cli_prints_the_story_behind_a_code(env, monkeypatch, capsys):
    from ozu import news, pipeline
    from ozu.config import get_config
    data = _page()
    news.save(data, dt.date.today(), get_config().home / "news")
    code = data["groups"]["Section"][0]["code"]
    monkeypatch.setattr(news, "_read_story",
                        lambda url: "Robots now pull carts in three warehouses near the port. "
                                    "Each one carries four hundred kilos a trip.")
    monkeypatch.setattr(sys, "argv", ["ozu", "news", code.lower(), "XXX"])
    pipeline.main()
    out = capsys.readouterr().out
    assert f"{code} · Robot carts (Daily, {dt.date.today()})" in out
    assert "  Robots now pull carts" in out
    assert "  https://c.example/business/robots" in out
    assert "with code XXX" in out
    monkeypatch.setattr(sys, "argv", ["ozu", "news"])
    pipeline.main()
    assert f"{code} Robot carts  (Daily)" in capsys.readouterr().out


def test_the_cli_still_reads_an_old_numbered_list(env, monkeypatch, capsys):
    from ozu import pipeline
    from ozu.config import get_config
    folder = get_config().home / "news"
    folder.mkdir(parents=True)
    (folder / "2026-12-07.json").write_text(json.dumps({"day": "2026-12-07", "items": [
        {"n": 3, "title": "Robot carts", "link": "https://c.example/business/robots",
         "source": "Daily"}]}))
    monkeypatch.setattr(sys, "argv", ["ozu", "news", "3", "12", "--date", "2026-12-07"])
    pipeline.main()
    out = capsys.readouterr().out
    assert "3 · Robot carts (Daily)\n  https://c.example/business/robots" in out
    assert "not on the list of 2026-12-07: 12" in out
