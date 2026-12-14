#!/usr/bin/env python3
"""Collect all news feeds listed in sources.json into data/feeds.json.

Runs on GitHub Actions every few minutes. Uses only the Python standard
library. For each source it tries the site's own RSS feed (or Google News
sitemap) first; if that fails or is empty, it falls back to a Google News
search limited to that site.

Tabs (categories) can have topics ("subs"). Each article gets a "tags" list:
from a topic feed (source "feeds"), from words in its link ("url"), and from
keywords in its title and summary ("kw", "re"). Untagged articles count as
the tab's "other" topic in the app.

A subject tab (e.g. weather) can have keywords ("kw") of its own; a source in it
marked "match" is a general feed, and only its articles that match are kept.
"""
import gzip
import html
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
MAX_PER_SOURCE = 40           # per feed: the source's main feed and each topic feed
TOPIC_MAX_AGE = 3 * 86400     # some topic feeds are rarely updated; skip their old articles
# When a source fails (e.g. Google News "429"), reuse its articles from the published
# feeds.json of the previous run, as long as they are not older than this.
PREVIOUS_URL = os.environ.get("FEEDS_PREVIOUS_URL", "https://mivzakonim.github.io/data/feeds.json")
PREVIOUS_MAX_AGE = 24 * 3600
DESC_LEN = 400
UA = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Mobile Safari/537.36 Mivzakonim/1.0"

MEDIA_NS = "{http://search.yahoo.com/mrss/}"
ATOM_NS = "{http://www.w3.org/2005/Atom}"
CONTENT_NS = "{http://purl.org/rss/1.0/modules/content/}"
SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
NEWS_NS = "{http://www.google.com/schemas/sitemap-news/0.9}"
IMAGE_NS = "{http://www.google.com/schemas/sitemap-image/1.1}"
KNOWN_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "dc": "http://purl.org/dc/elements/1.1/",
    "media": "http://search.yahoo.com/mrss/",
    "content": "http://purl.org/rss/1.0/modules/content/",
}


def google_news_url(site, lang):
    q = f"site:{site} when:1d"
    if lang == "en":
        params = {"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"}
    else:
        params = {"q": q, "hl": "iw", "gl": "IL", "ceid": "IL:he"}
    return "https://news.google.com/rss/search?" + urllib.parse.urlencode(params)


# Google News answers "429 Too Many Requests" when several searches arrive at once,
# so Google requests are sent one at a time with a short gap between them.
GOOGLE_GAP = 2.0
_google_lock = threading.Lock()
_google_last = 0.0


_downloads = {}
_downloads_lock = threading.Lock()


def download(url):
    """Download once per run; later calls for the same URL share the result."""
    with _downloads_lock:
        entry = _downloads.setdefault(url, {"lock": threading.Lock()})
    with entry["lock"]:
        if "data" not in entry:
            try:
                entry["data"] = _download(url)
            except Exception as e:  # noqa: BLE001
                entry["data"] = e
    if isinstance(entry["data"], Exception):
        raise entry["data"]
    return entry["data"]


def _download(url):
    global _google_last
    if url.startswith("https://news.google.com/"):
        with _google_lock:
            wait = _google_last + GOOGLE_GAP - time.time()
            if wait > 0:
                time.sleep(wait)
            _google_last = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/xml, text/xml, */*"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = r.read()
    # some servers (walla) send gzip even though we don't ask for it
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def clean_text(s):
    if not s:
        return ""
    s = html.unescape(s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def first_img(raw_html):
    if not raw_html:
        return ""
    m = re.search(r'<img[^>]+src=["\']([^"\']+)', html.unescape(raw_html), re.I)
    return m.group(1) if m else ""


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))  # sitemaps: 2026-11-16T22:19:39+02:00
        except ValueError:
            d = None
        for fmt in [] if d else ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%d/%m/%Y %H:%M:%S"):
            try:
                d = datetime.strptime(s.replace("Z", "+0000") if fmt.endswith("%z") else s, fmt)
                break
            except Exception:
                continue
    if d is None:
        return None
    if d.tzinfo is None:
        # Israeli sites often omit the time zone; assume Israel time
        d = d.replace(tzinfo=ZoneInfo("Asia/Jerusalem"))
    return int(d.timestamp())


def text_of(el, *names):
    for n in names:
        x = el.find(n)
        if x is not None and (x.text or "").strip():
            return x.text.strip()
    return ""


def slug_title(link):
    """A stand-in title from the link's last part, e.g. ".../weihnachtsapero/" -> "Weihnachtsapero"."""
    slug = urllib.parse.unquote(link.rstrip("/").rsplit("/", 1)[-1])
    return slug.replace("-", " ").strip().capitalize()


def pick_media(it):
    """The item's media:content picture; of several sizes (the Guardian sends 140, 460 and 700 px),
    the smallest at least 300 px wide, which is sharp enough for the thumbnail and still light."""
    sized = []
    for m in it.findall(MEDIA_NS + "content"):
        if m.get("url") and "image" in (m.get("type") or m.get("medium") or "image"):
            try:
                w = int(m.get("width") or 0)
            except ValueError:
                w = 0
            sized.append((w, m.get("url")))
    if not sized:
        return ""
    big = sorted(s for s in sized if s[0] >= 300)
    return big[0][1] if big else max(sized)[1]


def parse_feed(data, plain=False):
    """Return list of dicts: title, link, date, desc, img.

    plain: also read a plain sitemap (no Google News entries), for a site with no feed at all
    (Betty Bossi). Its entries have only a link, a change date and a picture; the title is
    taken from the link here and from the article page later (see add_page_titles).
    """
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        # some feeds have stray characters; try a lenient cleanup
        txt = data.decode("utf-8", "replace")
        txt = re.sub(r"&(?!(amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", txt)
        txt = re.sub(r"<\?xml[^>]*\?>", "", txt, count=1)
        # some feeds (e.g. ice) use atom:/dc:/media: tags without declaring them
        missing = [p for p in KNOWN_NS if f"<{p}:" in txt and f"xmlns:{p}=" not in txt]
        if missing:
            decl = "".join(f' xmlns:{p}="{KNOWN_NS[p]}"' for p in missing)
            txt = re.sub(r"<(rss|feed|rdf:RDF)\b", lambda m: m.group(0) + decl, txt, count=1)
        root = ET.fromstring(txt.encode("utf-8"))

    items = []
    rss_items = root.findall(".//item")
    if root.tag == SITEMAP_NS + "urlset":
        # a Google News sitemap: sites without RSS often still publish one for Google
        for it in root.findall(SITEMAP_NS + "url"):
            news = it.find(NEWS_NS + "news")
            img = it.find(f"{IMAGE_NS}image/{IMAGE_NS}loc")
            if news is None:
                if plain:
                    link = html.unescape(text_of(it, SITEMAP_NS + "loc"))
                    items.append({
                        "title": slug_title(link),
                        "link": link,
                        "date": parse_date(text_of(it, SITEMAP_NS + "lastmod")),
                        "desc": "",
                        "img": (img.text or "").strip() if img is not None else "",
                    })
                continue
            items.append({
                "title": clean_text(text_of(news, NEWS_NS + "title")).replace('\\"', '"'),
                "link": html.unescape(text_of(it, SITEMAP_NS + "loc")),
                "date": parse_date(text_of(news, NEWS_NS + "publication_date")),
                "desc": "",
                "img": (img.text or "").strip() if img is not None else "",
                # names like "דני אלבס": used for topic matching only, not shown
                "_kw": clean_text(text_of(news, NEWS_NS + "keywords")),
            })
    elif rss_items:
        for it in rss_items:
            raw_desc = text_of(it, "description", CONTENT_NS + "encoded")
            img = ""
            enc = it.find("enclosure")
            if enc is not None and "image" in (enc.get("type") or "image"):
                img = enc.get("url") or ""
            if not img:
                img = pick_media(it)
            if not img:
                m = it.find(MEDIA_NS + "thumbnail")
                if m is not None and m.get("url"):
                    img = m.get("url")
            if not img:
                img = text_of(it, "image")
            if not img:
                img = first_img(raw_desc)
            items.append({
                "title": clean_text(text_of(it, "title")),
                "link": text_of(it, "link", "guid"),
                "date": parse_date(text_of(it, "pubDate", "{http://purl.org/dc/elements/1.1/}date", "pubdate")),
                "desc": clean_text(raw_desc)[:DESC_LEN],
                "img": img,
            })
    else:
        for it in root.findall(ATOM_NS + "entry"):
            link_el = it.find(ATOM_NS + "link")
            raw_desc = text_of(it, ATOM_NS + "summary", ATOM_NS + "content")
            items.append({
                "title": clean_text(text_of(it, ATOM_NS + "title")),
                "link": link_el.get("href") if link_el is not None else "",
                "date": parse_date(text_of(it, ATOM_NS + "updated", ATOM_NS + "published")),
                "desc": clean_text(raw_desc)[:DESC_LEN],
                "img": first_img(raw_desc),
            })
    return [i for i in items if i["title"] and i["link"]]


def fetch_feed(attempts, only=None, limit=MAX_PER_SOURCE, fresh_hours=None, skipped=None, plain=False):
    """Try each (via, url) in turn; return (via, items) or raise the last error.

    only: for a site-wide feed, keep just links containing one of these, e.g. ".../news/".
    fresh_hours: a feed whose newest article is older than this counts as stale, and the next
    attempt is tried (e.g. ynetnews' own feed, with pictures, sometimes stops updating for days).
    skipped: a list that gets "via: reason" for each attempt that failed before the one used.
    """
    err = "empty"
    for n, (via, url) in enumerate(attempts):
        try:
            items = parse_feed(download(url), plain)
            if only:
                items = [i for i in items if any(o in i["link"] for o in only)]
            if not items:
                err = "empty"
                if skipped is not None:
                    skipped.append(f"{via}: {err}")
                continue
            if via == "google":
                for i in items:
                    # Google News titles end with " - Site name"; its descriptions repeat the title
                    i["title"] = re.sub(r"\s+[-–]\s+[^-–]{1,40}$", "", i["title"])
                    i["desc"] = ""
                items = [i for i in items if i["title"] and not i["title"].startswith(("-", "–"))]
            items.sort(key=lambda i: i["date"] or 0, reverse=True)
            last = n == len(attempts) - 1
            if fresh_hours and not last and items[0]["date"] and time.time() - items[0]["date"] > fresh_hours * 3600:
                err = "stale"
                if skipped is not None:
                    skipped.append(f"{via}: {err}")
                continue
            return via, items[:limit]
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"[:200]
            if skipped is not None:
                skipped.append(f"{via}: {err}")
    raise RuntimeError(err)


def thumb(img):
    """Ask for a small picture where the image server can resize it.

    The app shows a ~92x70 thumbnail; Jerusalem Post feeds link to originals of up to
    7000px (over 1 MB each), which load slowly or not at all on a phone.
    """
    if "images.jpost.com/" in img:
        return re.sub(r"h_\d+,w_\d+", "h_140,w_184", img)
    if "cdn.i24news.tv/" in img and "?" not in img:
        return img + "?width=240"   # i24NEWS sends 2000px originals (~140 KB); this is ~6 KB
    return img


def collect(src):
    attempts = []
    if src.get("url"):
        attempts.append(("rss", src["url"]))
    if src.get("fallback"):
        attempts.append(("google", google_news_url(src["fallback"], src.get("lang", "he"))))
    by_link, via, err, skipped = {}, "", "", []
    # "img_sub": [regex, replacement] asks the site's image server for a smaller or larger copy,
    # e.g. mako's "_a.jpg" (about 3 KB, too blurry for food pictures) -> "_c.jpg"
    img_sub = src.get("img_sub")
    skip = src.get("skip", [])   # links to leave out, e.g. a site's newsletter sign-up page

    def add(items, tags):
        for i in items:
            if any(s in i["link"] for s in skip):
                continue
            i["src"] = src["id"]
            i["img"] = thumb(i["img"])
            if img_sub and i["img"]:
                i["img"] = re.sub(img_sub[0], img_sub[1], i["img"])
            kept = by_link.setdefault(i["link"], i)
            kept.setdefault("tags", set()).update(tags)

    try:
        via, items = fetch_feed(attempts, src.get("only"), src.get("max", MAX_PER_SOURCE), src.get("fresh_hours"), skipped,
                                src.get("sitemap", False))
        add(items, src.get("tags", []) if via == "rss" else [])
    except Exception as e:  # noqa: BLE001
        err = str(e)
    topics_ok = 0
    now = time.time()
    for feed in src.get("feeds", []):
        try:
            _, items = fetch_feed([("rss", feed["url"])])
        except Exception:  # noqa: BLE001
            continue  # a dead topic feed shouldn't take the whole source down
        items = [i for i in items if not i["date"] or now - i["date"] < TOPIC_MAX_AGE]
        topics_ok += 1
        add(items, feed["tags"])
    items = list(by_link.values())
    if not items:
        return src["id"], {"ok": False, "error": err or "empty"}, []
    st = {"ok": True, "via": via or "topics", "count": len(items)}
    if via and skipped:
        st["skipped"] = "; ".join(skipped)   # why the source's own feed wasn't used, e.g. "rss: HTTPError 403"
    if src.get("feeds"):
        st["topics"] = f"{topics_ok}/{len(src['feeds'])}"
    return src["id"], st, items


HEB = "\u05d0-\u05ea"
PREFIX = "[והבלמשכ]"


def keyword_pattern(kw):
    """Regex for one keyword.

    Hebrew words may take up to two prefix letters (ו ה ב ל מ ש כ), so "כדורסל"
    also matches "בכדורסל". A trailing * allows any ending (a stem); otherwise the
    word must end there, so "גול" doesn't match "גולן". A leading = means no prefixes.
    """
    exact = kw.startswith("=")
    stem = kw.endswith("*")
    word = kw.strip("=*")
    body = re.escape(word)
    if re.match(f"[{HEB}]", word):
        pre = "" if exact else f"{PREFIX}{{0,2}}"
    else:
        # Latin terms: case-insensitive whole words, optionally after a Hebrew prefix like "ב-"
        pre = "" if exact else f"(?:{PREFIX}{{1,2}}-?)?"
        body = f"(?i:{body})"
    left = f"(?<![{HEB}A-Za-z0-9]){pre}"
    right = "" if stem else f"(?![{HEB}A-Za-z0-9])"
    return left + body + right


def build_topics(categories):
    """cat id -> list of (sub id, link substrings, compiled text regex or None)."""
    topics = {}
    for cat in categories:
        rules = []
        for sub in cat.get("subs", []):
            if sub["id"] == "other":
                continue
            parts = [keyword_pattern(k) for k in sub.get("kw", [])] + sub.get("re", [])
            rx = re.compile("|".join(parts)) if parts else None
            rules.append((sub["id"], [u.lower() for u in sub.get("url", [])], rx))
        if rules:
            topics[cat["id"]] = rules
    return topics


def tag_item(item, rules):
    tags = item.pop("tags", set())
    tags &= {sid for sid, _, _ in rules}  # a feed tag only counts if the tab has that topic
    link = item["link"].lower()
    # the headline and the start of the summary; deeper in the summary there are too many side mentions
    text = item["title"] + " " + item["desc"][:160] + " " + item.pop("_kw", "")
    for sid, urls, rx in rules:
        if any(u in link for u in urls) or (rx and rx.search(text)):
            tags.add(sid)
    if tags:
        item["tags"] = sorted(tags)


PAGE_IMG_MAX = 20   # article pages read per run for each "page_img" source; the rest wait for the next run
OG_IMAGE = re.compile(r"""<meta[^>]+(?:property=["']og:image["'][^>]+content=["']([^"']+)|content=["']([^"']+)["'][^>]+property=["']og:image["'])""", re.I)


def page_image(url):
    """The article's preview picture (og:image), or "" if it has none or can't be read."""
    try:
        m = OG_IMAGE.search(download(url)[:400_000].decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return ""
    return small_wp_image(html.unescape(m.group(1) or m.group(2))) if m else ""


WP_IMAGE = re.compile(r"^(https?://[^?#]+/wp-content/uploads/[^?#]+?)(?:-\d+x\d+)?(\.(?:jpe?g|png|webp))$", re.I)


def small_wp_image(img):
    """A WordPress site's small copy of a picture, if it has one (e.g. Israel Hayom).

    Preview pictures are often the full-size upload (100-300 KB). WordPress keeps small copies
    named like "-300x200.jpg"; their size depends on the picture's shape, so check that one exists.
    """
    m = WP_IMAGE.match(img or "")
    if not m:
        return img
    for size in ("-300x200", "-150x150"):
        small = m.group(1) + size + m.group(2)
        try:
            download(small)
            return small
        except Exception:  # noqa: BLE001
            continue
    return img


def add_page_images(items, prev_items):
    """Fill in pictures from the article pages, for sources whose feed has none (e.g. JNS).

    A picture found in an earlier run is reused from the published feeds.json, so each
    run reads only the pages of new articles.
    """
    known = {i["link"]: i["img"] for i in prev_items if i.get("img")}
    todo, per_src = [], {}
    for i in items:
        if not i["img"]:
            i["img"] = known.get(i["link"], "")
            # a Google News link is a redirect, not the article page: nothing to read there
            if not i["img"] and "news.google.com/" not in i["link"]:
                per_src[i["src"]] = per_src.get(i["src"], 0) + 1
                if per_src[i["src"]] <= PAGE_IMG_MAX:
                    todo.append(i)
    with ThreadPoolExecutor(max_workers=4) as ex:
        for i, img in zip(todo, ex.map(lambda i: page_image(i["link"]), todo)):
            i["img"] = img


PAGE_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
META_DESC = re.compile(r"""<meta[^>]+name=["']description["'][^>]+content=["']([^"']*)""", re.I)


def page_title(url):
    """(title, summary) of an article page; the site name after " | " is dropped."""
    try:
        page = download(url)[:400_000].decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return "", ""
    m, d = PAGE_TITLE.search(page), META_DESC.search(page)
    title = clean_text(m.group(1)).split(" | ")[0].strip() if m else ""
    return title, (clean_text(d.group(1))[:DESC_LEN] if d else "")


def add_page_titles(items, prev_items):
    """Real titles for a plain-sitemap source (Betty Bossi), read from the article pages.

    A title found in an earlier run is reused from the published feeds.json, so each run
    reads only the pages of new or newly changed articles.
    """
    known = {i["link"]: (i["title"], i.get("desc", "")) for i in prev_items if i["title"] != slug_title(i["link"])}
    todo = []
    for i in items:
        if i["link"] in known:
            i["title"], i["desc"] = known[i["link"]]
        elif len(todo) < PAGE_IMG_MAX:
            todo.append(i)
    with ThreadPoolExecutor(max_workers=4) as ex:
        for i, (title, desc) in zip(todo, ex.map(lambda i: page_title(i["link"]), todo)):
            if title:
                i["title"], i["desc"] = title, desc


def load_previous():
    """Articles of the previous published run."""
    try:
        return json.loads(download(PREVIOUS_URL)).get("items", [])
    except Exception as e:  # noqa: BLE001
        print("no previous feeds.json:", e)
        return []


def recent_by_source(prev_items):
    """The previous run's articles that are recent enough to reuse, grouped by source id."""
    by_src, now = {}, time.time()
    for i in prev_items:
        if i.get("date") and now - i["date"] > PREVIOUS_MAX_AGE:
            continue
        i["tags"] = set(i.get("tags", []))
        by_src.setdefault(i["src"], []).append(i)
    return by_src


def main():
    cfg = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(collect, cfg["sources"]))
    undated = [i for _, _, its in results for i in its if not i["date"]]
    page_img = {s["id"] for s in cfg["sources"] if s.get("page_img")}
    sitemap = {s["id"] for s in cfg["sources"] if s.get("sitemap")}
    need_prev = undated or page_img or sitemap or any(not st["ok"] for _, st, _ in results)
    prev_items = load_previous() if need_prev else []
    previous = recent_by_source(prev_items)
    # Some feeds (e.g. formula1.com) give no dates: use the time an article was first seen,
    # kept from run to run through the published feeds.json.
    first_seen = {i["link"]: i["date"] for i in prev_items if i.get("date")}
    now = int(time.time())
    for i in undated:
        i["date"] = first_seen.get(i["link"], now)
    cat_of = {s["id"]: s["cat"] for s in cfg["sources"]}
    match_of = {s["id"] for s in cfg["sources"] if s.get("match")}
    tab_rx = {c["id"]: re.compile("|".join(keyword_pattern(k) for k in c["kw"])) for c in cfg["categories"] if c.get("kw")}
    add_page_images([i for sid, _, its in results if sid in page_img for i in its], prev_items)
    # a picture read from the article page gets the source's "img_sub" too (e.g. LECKER's 1600px og:image)
    img_sub = {s["id"]: s["img_sub"] for s in cfg["sources"] if s.get("page_img") and s.get("img_sub")}
    for sid, _, its in results:
        for i in its if sid in img_sub else []:
            if i["img"]:
                i["img"] = re.sub(img_sub[sid][0], img_sub[sid][1], i["img"])
    add_page_titles([i for sid, _, its in results if sid in sitemap for i in its], prev_items)
    status, items, seen = {}, [], {}
    for sid, st, its in results:
        if sid in match_of and st["ok"]:
            # a general feed shown in a subject tab (e.g. weather): keep only the articles on that subject
            rx = tab_rx[cat_of[sid]]
            its = [i for i in its if rx.search(i["title"] + " " + i["desc"][:160])]
            st = st | {"count": len(its)}
        if not st["ok"] and previous.get(sid):
            its = previous[sid]
            st = {"ok": True, "via": "previous", "count": len(its), "error": st["error"]}
        status[sid] = st
        for i in its:
            # the same article may appear in several tabs, but only once per tab
            key = (cat_of[sid], i["link"])
            if key in seen:
                seen[key]["tags"] |= i["tags"]
                continue
            seen[key] = i
            items.append(i)
    topics = build_topics(cfg["categories"])
    for i in items:
        rules = topics.get(cat_of[i["src"]])
        if rules:
            tag_item(i, rules)
        else:
            i.pop("tags", None)
            i.pop("_kw", None)
    # the app only needs each tab's and topic's id and names (Hebrew, English), not the matching rules
    names = ("id", "name", "name_en")
    categories = []
    for c in cfg["categories"]:
        out_c = {k: c[k] for k in names if k in c}
        if c.get("subs"):
            out_c["subs"] = [{k: x[k] for k in names if k in x} for x in c["subs"]]
        categories.append(out_c)
    out = {
        "updated": int(time.time()),
        "categories": categories,
        # ui "en": a source shown only when the app is in English
        "sources": [{k: s[k] for k in ("id", "name", "name_en", "cat", "lang", "ui") if s.get(k)} | status[s["id"]] for s in cfg["sources"]],
        "items": items,
    }
    (ROOT / "data").mkdir(exist_ok=True)
    (ROOT / "data" / "feeds.json").write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    for s in out["sources"]:
        print(("OK  " if s["ok"] else "FAIL"), s["id"], s.get("via", ""), s.get("count", s.get("error", "")), s.get("topics", ""),
              ("(" + s["error"] + ")") if s["ok"] and s.get("error") else "",
              ("[skipped " + s["skipped"] + "]") if s.get("skipped") else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
