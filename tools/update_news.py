#!/usr/bin/env python3
"""Refresh Aura News headlines and keep English + Bengali versions in sync.

Run locally:
    python3 tools/update_news.py              # fetch new headlines + translate
    python3 tools/update_news.py --no-fetch   # only fill missing Bengali text
    python3 tools/update_news.py --dry-run    # show what would change

The script is called twice a day by .github/workflows/news.yml
(02:00 and 14:00 UTC = 08:00 and 20:00 Bangladesh time).

Data lives in news.json. The same list is injected into index.html between
the NEWS_DATA markers so the page works without an extra network request.
"""
import argparse
import html
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NEWS_FILE = ROOT / "news.json"
HTML_FILE = ROOT / "index.html"
CACHE_FILE = ROOT / "tools" / "translate_cache.json"

MARK_START = "/* NEWS_DATA_START */"
MARK_END = "/* NEWS_DATA_END */"
FIELDS = ("title", "title_bn", "region", "region_bn", "time",
          "summary", "summary_bn", "source", "url", "img")

DHAKA = timezone(timedelta(hours=6))
UA = {"User-Agent": "Mozilla/5.0 (compatible; AuraNewsBot/1.0; +https://auranewsdaily.github.io/)"}

MAX_ITEMS = 80        # keep the newest N items in total
MAX_NEW = 6           # per run (2 runs/day -> 12 fresh headlines a day)
MAX_TRANSLATE = 18    # translation requests per run (cache keeps this cheap)
MAX_AGE_HOURS = 30

FEEDS = [
    ("BBC News", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    ("BBC News", "https://feeds.bbci.co.uk/news/business/rss.xml"),
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ("The Guardian", "https://www.theguardian.com/world/rss"),
    ("NPR", "https://feeds.npr.org/1004/rss.xml"),
    ("CNBC", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),
    # Bengali-language sources (content already in Bangla)
    ("Prothom Alo", "https://prod-qt-images.s3.amazonaws.com/production/prothomalo-bangla/feed.xml"),
    ("The Daily Star", "https://bangla.thedailystar.net/rss.xml"),
    ("bdnews24", "https://bdnews24.com/?widgetName=rssfeed&widgetId=1150&getXmlFeed=true"),
    ("BD24Live", "https://bd24live.com/feed"),
]

# sources that already publish in Bangla — no MyMemory translation needed
BANGA_SOURCES = {"Prothom Alo", "The Daily Star", "bdnews24", "BD24Live"}

# topic -> Unsplash photo already used on the site (kept so images never break)
IMAGES = {
    "middleeast": "https://images.unsplash.com/photo-1529107386315-e1a2ed48a620?w=900&h=506&fit=crop&auto=format&q=70",
    "europe": "https://images.unsplash.com/photo-1523995462485-3d171b5c8fa9?w=900&h=506&fit=crop&auto=format&q=70",
    "asia": "https://images.unsplash.com/photo-1569025690938-a00729c9e1f9?w=900&h=506&fit=crop&auto=format&q=70",
    "americas": "https://images.unsplash.com/photo-1489749798305-4fea3ae63d43?w=900&h=506&fit=crop&auto=format&q=70",
    "africa": "https://images.unsplash.com/photo-1572949645841-094f3a9c4c94?w=900&h=506&fit=crop&auto=format&q=70",
    "business": "https://images.unsplash.com/photo-1526304640581-d334cdbbf45e?w=900&h=506&fit=crop&auto=format&q=70",
    "tech": "https://images.unsplash.com/photo-1451187580459-43490279c0fa?w=900&h=506&fit=crop&auto=format&q=70",
    "health": "https://images.unsplash.com/photo-1495020689067-958852a7765e?w=900&h=506&fit=crop&auto=format&q=70",
    "world": "https://images.unsplash.com/photo-1521295121783-8a321d551ad2?w=900&h=506&fit=crop&auto=format&q=70",
}

REGION_BN = {
    "World": "বিশ্ব",
    "Middle East": "মধ্যপ্রাচ্য",
    "Europe": "ইউরোপ",
    "Asia-Pacific": "এশিয়া-প্যাসিফিক",
    "South Asia": "দক্ষিণ এশিয়া",
    "United States": "যুক্তরাষ্ট্র",
    "Americas": "আমেরিকা",
    "Africa": "আফ্রিকা",
    "Business / Tech": "ব্যবসা ও প্রযুক্তি",
    "Business / Energy": "ব্যবসা ও জ্বালানি",
    "Business / World": "ব্যবসা ও বিশ্ব",
    "Southeast Asia": "দক্ষিণ-পূর্ব এশিয়া",
    "United States / Europe": "যুক্তরাষ্ট্র ও ইউরোপ",
    "Business": "ব্যবসা",
    "Technology": "প্রযুক্তি",
    "Health": "স্বাস্থ্য",
    "United Nations": "জাতিসংঘ",
    "Global": "বৈশ্বিক",
    "Israel": "ইসরায়েল",
    "Gaza": "গাজা",
}

REGION_WORDS = [
    ("Middle East", ["iran", "iraq", "israel", "gaza", "lebanon", "syria", "saudi", "yemen",
                     "houthi", "qatar", "kuwait", "jordan", "netanyahu", "tehran", "gulf"]),
    ("Europe", ["ukraine", "russia", "putin", "germany", "german", "france", "french", "britain",
                "uk", "poland", "italy", "spain", "europe", "nato", "eu", "merz", "afd", "kyiv"]),
    ("South Asia", ["bangladesh", "dhaka", "india", "pakistan", "sri lanka", "nepal", "kabul",
                    "afghanistan", "kashmir", "dengue"]),
    ("Asia-Pacific", ["china", "chinese", "japan", "korea", "philippines", "indonesia", "malaysia",
                      "singapore", "thailand", "vietnam", "myanmar", "australia", "taiwan", "asia"]),
    ("United States", ["trump", "washington", "congress", "white house", "pentagon", "fed",
                       "u.s", "us", "american", "california", "new york"]),
    ("Africa", ["nigeria", "kenya", "sudan", "ethiopia", "somalia", "congo", "uganda", "ghana",
                "africa", "zimbabwe", "tanzania"]),
    ("Americas", ["mexico", "brazil", "argentina", "canada", "chile", "colombia", "venezuela", "peru"]),
]


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def clean(text):
    """Strip HTML tags/entities and collapse whitespace."""
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def norm_title(title):
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()[:70]


def region_for(title, summary, source):
    hay = (title + " " + summary).lower()
    if source == "CNBC":
        return "Business"
    for region, words in REGION_WORDS:
        for w in words:
            w = w.strip()
            if not w:
                continue
            if re.search(r"\b" + re.escape(w) + r"\b", hay):
                return region
    return "World"


def image_for(region, title):
    hay = title.lower()
    if any(w in hay for w in ("health", "disease", "virus", "flu", "dengue", "hospital", "who ")):
        return IMAGES["health"]
    if any(w in hay for w in ("tech", "ai ", "chip", "software", "app", "google", "microsoft", "spotify")):
        return IMAGES["tech"]
    if any(w in hay for w in ("market", "economy", "shares", "bank", "oil", "trade", "business",
                              "company", "profit", "jobs", "layoff")):
        return IMAGES["business"]
    if region == "Middle East":
        return IMAGES["middleeast"]
    if region == "Europe":
        return IMAGES["europe"]
    if region in ("Asia-Pacific", "South Asia"):
        return IMAGES["asia"]
    if region in ("United States", "Americas"):
        return IMAGES["americas"]
    if region == "Africa":
        return IMAGES["africa"]
    return IMAGES["world"]


def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def make_item(source, title, link, desc, when):
    if not title or not link.startswith("http"):
        return None
    if when and (datetime.now(timezone.utc) - when) > timedelta(hours=MAX_AGE_HOURS):
        return None

    region = region_for(title, desc, source)
    desc = re.sub(r"\s*(Read more|Continue reading)[^.]*\.?$", "", desc, flags=re.I)
    if len(desc) > 300:
        desc = desc[:297].rsplit(" ", 1)[0] + "…"

    local = (when or datetime.now(timezone.utc)).astimezone(DHAKA)
    return {
        "title": title,
        "title_bn": "",
        "region": region,
        "region_bn": REGION_BN.get(region, region),
        "time": f"{local.day} {local.strftime('%b')} {local.year}",
        "summary": desc or title,
        "summary_bn": "",
        "source": source,
        "url": link,
        "img": image_for(region, title),
        "_ts": when.timestamp() if when else time.time(),
    }


def parse_feed(source, url):
    items = []
    try:
        root = ET.fromstring(fetch(url))
    except Exception as exc:  # feed down / blocked / malformed
        print(f"  ! {source}: {exc}", file=sys.stderr)
        return items

    def accept(it):
        if it is not None:
            items.append(it)

    if "feed" in root.tag:  # Atom feed (e.g. Prothom Alo Bengali)
        def atom_child(node, name):
            for c in node:
                if c.tag.split("}")[-1] == name:
                    return c
            return None

        def atom_findtext(node, name):
            c = atom_child(node, name)
            return c.text if c is not None else None

        for node in root.iter():
            if node.tag.split("}")[-1] != "entry":
                continue
            title = clean(atom_findtext(node, "title"))
            link_el = atom_child(node, "link")
            link = (link_el.get("href") or "") if link_el is not None else ""
            desc = clean(atom_findtext(node, "summary") or atom_findtext(node, "description"))
            pub = atom_findtext(node, "published") or atom_findtext(node, "updated")
            try:
                when = datetime.fromisoformat(pub.replace("Z", "+00:00")) if pub else None
            except Exception:
                when = None
            accept(make_item(source, title, link, desc, when))
        return items

    for node in root.findall(".//item"):
        title = clean(node.findtext("title"))
        link = (node.findtext("link") or "").strip()
        desc = clean(node.findtext("description"))
        pub = node.findtext("pubDate")
        try:
            when = parsedate_to_datetime(pub) if pub else None
        except Exception:
            when = None
        if when and when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        accept(make_item(source, title, link, desc, when))
    return items


# --------------------------------------------------------------------------
# translation (MyMemory free API, cached on disk)
# --------------------------------------------------------------------------
def load_cache():
    if CACHE_FILE.exists():
        try:
            return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_cache(cache):
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=0), encoding="utf-8")


def translate(text, cache):
    text = text.strip()
    if not text:
        return ""
    key = text
    if key in cache:
        return cache[key]
    query = urllib.parse.urlencode({"q": text[:480], "langpair": "en|bn"})
    for attempt in range(2):
        try:
            req = urllib.request.Request(
                "https://api.mymemory.translated.net/get?" + query, headers=UA)
            with urllib.request.urlopen(req, timeout=25) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            out = (data.get("responseData") or {}).get("translatedText") or ""
            out = html.unescape(out).strip()
            if out and "MYMEMORY WARNING" not in out.upper() and out.lower() != text.lower():
                cache[key] = out
                return out
        except Exception as exc:
            print(f"  ! translate: {exc}", file=sys.stderr)
        time.sleep(1.2)
    return ""


# --------------------------------------------------------------------------
# storage / rendering
# --------------------------------------------------------------------------
def load_news():
    if NEWS_FILE.exists():
        return json.loads(NEWS_FILE.read_text(encoding="utf-8"))
    return []


def js_line(item):
    obj = {k: item.get(k, "") for k in FIELDS}
    return "  " + json.dumps(obj, ensure_ascii=False) + ","


def inject(items):
    if not HTML_FILE.exists():
        print("index.html not found", file=sys.stderr)
        return False
    page = HTML_FILE.read_text(encoding="utf-8")
    if MARK_START not in page or MARK_END not in page:
        print("NEWS_DATA markers missing in index.html", file=sys.stderr)
        return False
    head, rest = page.split(MARK_START, 1)
    _, tail = rest.split(MARK_END, 1)
    block = (MARK_START + "\nconst news = [\n"
             + "\n".join(js_line(it) for it in items) + "\n];\n" + MARK_END)
    page = head + block + tail

    today = datetime.now(DHAKA)
    page = re.sub(r'(<span id="updatedAt" data-iso=")[\d-]*(">)',
                  lambda m: m.group(1) + today.strftime("%Y-%m-%d") + m.group(2), page, count=1)
    HTML_FILE.write_text(page, encoding="utf-8")

    sitemap = ROOT / "sitemap.xml"
    if sitemap.exists():
        xml = sitemap.read_text(encoding="utf-8")
        xml = re.sub(r"<lastmod>[\d-]+</lastmod>",
                     "<lastmod>" + today.strftime("%Y-%m-%d") + "</lastmod>", xml, count=1)
        sitemap.write_text(xml, encoding="utf-8")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-fetch", action="store_true", help="skip feeds, only translate")
    ap.add_argument("--dry-run", action="store_true", help="do not write files")
    ap.add_argument("--max-new", type=int, default=MAX_NEW)
    ap.add_argument("--max-translate", type=int, default=MAX_TRANSLATE)
    args = ap.parse_args()

    items = load_news()
    known_urls = {it.get("url") for it in items}
    known_titles = {norm_title(it.get("title", "")) for it in items}
    print(f"existing: {len(items)} items")

    if not args.no_fetch:
        harvested = []
        for source, url in FEEDS:
            got = parse_feed(source, url)
            print(f"  {source}: {len(got)} usable")
            harvested.extend(got)

        harvested.sort(key=lambda x: x["_ts"], reverse=True)
        fresh = []
        for it in harvested:
            key = norm_title(it["title"])
            if it["url"] in known_urls or key in known_titles:
                continue
            known_urls.add(it["url"])
            known_titles.add(key)
            fresh.append(it)
            if len(fresh) >= args.max_new:
                break
        print(f"new headlines: {len(fresh)}")
        items = fresh + items

    # Bangladeshi (Bangla) sources come first, then by recency
    items.sort(key=lambda x: (0 if x.get("source") in BANGA_SOURCES else 1,
                               -x.get("_ts", 0)))
    items = items[:MAX_ITEMS]

    cache = load_cache()
    budget = args.max_translate
    for it in items:
        region = it.get("region", "")
        it["region_bn"] = REGION_BN.get(region, it.get("region_bn") or region)
    for it in items:
        if budget <= 0:
            break
        if not it.get("title_bn"):
            if it.get("source") in BANGA_SOURCES:
                it["title_bn"] = it.get("title", "")
            else:
                it["title_bn"] = translate(it.get("title", ""), cache)
                budget -= 1
            if budget <= 0:
                break
        if not it.get("summary_bn"):
            if it.get("source") in BANGA_SOURCES:
                it["summary_bn"] = it.get("summary", "")
            else:
                it["summary_bn"] = translate(it.get("summary", ""), cache)
                budget -= 1
            if budget <= 0:
                break

    translated = sum(1 for it in items if it.get("title_bn"))
    print(f"bengali titles: {translated}/{len(items)} · cache: {len(cache)}")

    for it in items:
        it.pop("_ts", None)

    if args.dry_run:
        print("dry run — nothing written")
        return

    NEWS_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    save_cache(cache)
    if inject(items):
        print("index.html updated")


if __name__ == "__main__":
    main()
