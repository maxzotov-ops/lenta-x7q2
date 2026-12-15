#!/usr/bin/env python3
"""Збирає новини з RSS / HTML-сайтів / публічних Telegram-каналів в одну стрічку.

Запуск:  python fetch.py            (мережа)
         python fetch.py --offline tests/sample.xml   (перевірка на локальному файлі)
Результат: docs/items.json, docs/feed.xml, docs/index.html
"""
import sys, re, json, html, hashlib, time, datetime as dt
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import urljoin
from xml.sax.saxutils import escape

import yaml, requests, feedparser
from bs4 import BeautifulSoup

ROOT = Path(__file__).parent
DOCS = ROOT / "docs"
UA = "Mozilla/5.0 (compatible; VinFeed/1.0; +https://github.com)"
TIMEOUT = 25


# ---------- утиліти ----------
def clean(text: str) -> str:
    """HTML/ентіті -> простий текст."""
    if not text:
        return ""
    text = html.unescape(text)               # &laquo; -> «
    text = BeautifulSoup(text, "html.parser").get_text(" ")
    text = html.unescape(text).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def norm(s: str) -> str:
    """Нормалізація для пошуку: нижній регістр, латинська i -> українська і, апострофи геть."""
    s = s.lower().replace("i", "і").replace("ʼ", "'").replace("’", "'")
    return s


def kw_regex(keywords):
    return re.compile(r"\b(" + "|".join(re.escape(norm(k)) for k in keywords) + r")\w*", re.I)


def iso(t) -> str | None:
    if not t:
        return None
    return dt.datetime(*t[:6], tzinfo=dt.timezone.utc).isoformat()


def get(url):
    r = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT)
    r.raise_for_status()
    return r


def make_item(source, title, link, published, summary, fulltext=""):
    return {
        "id": hashlib.sha1(link.encode()).hexdigest()[:16],
        "source": source,
        "title": clean(title),
        "link": link,
        "published": published,           # ISO UTC або None
        "summary": clean(summary)[:500],
        "_full": clean(fulltext or summary)[:6000],   # лише для пошуку збігів, в items.json не зберігається
    }


# ---------- джерела ----------
def parse_rss_bytes(src, content: bytes):
    d = feedparser.parse(content)
    out = []
    for e in d.entries:
        link = e.get("link")
        if not link:
            continue
        full = e.get("yandex_full-text") or e.get("yandex_full_text") or ""
        if not full and e.get("content"):
            full = e["content"][0].get("value", "")
        out.append(make_item(
            src["name"], e.get("title", ""), link,
            iso(e.get("published_parsed") or e.get("updated_parsed")),
            e.get("summary", ""), full))
    return out


def fetch_rss(src):
    return parse_rss_bytes(src, get(src["url"]).content)


def fetch_html(src):
    r = get(src["url"])
    soup = BeautifulSoup(r.content, "html.parser")
    out = []
    for blk in soup.select(src["item"]):
        t = blk.select_one(src["title"])
        l = blk.select_one(src.get("link", src["title"]))
        if not t:
            continue
        a = l if (l is not None and l.name == "a") else (l.find("a") if l is not None else None)
        if a is None or not a.get("href"):
            continue
        published = None
        if src.get("date"):
            d = blk.select_one(src["date"])
            if d is not None:
                raw = d.get("datetime") or d.get_text(strip=True)
                try:
                    published = dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(dt.timezone.utc).isoformat()
                except ValueError:
                    published = None
        out.append(make_item(src["name"], t.get_text(" "), urljoin(src["url"], a["href"]),
                             published, blk.get_text(" ")))
    return out


def fetch_telegram(src):
    ch = src["channel"].lstrip("@")
    soup = BeautifulSoup(get(f"https://t.me/s/{ch}").content, "html.parser")
    out = []
    for msg in soup.select(".tgme_widget_message"):
        post = msg.get("data-post")
        body = msg.select_one(".tgme_widget_message_text")
        if not post or body is None:
            continue
        text = body.get_text(" ")
        t = msg.select_one("time[datetime]")
        published = None
        if t is not None:
            published = dt.datetime.fromisoformat(t["datetime"]).astimezone(dt.timezone.utc).isoformat()
        title = clean(text)
        short = title if len(title) <= 120 else title[:117].rsplit(" ", 1)[0] + "…"
        out.append(make_item(src["name"], short, f"https://t.me/{post}", published, text))
    return out


FETCHERS = {"rss": fetch_rss, "html": fetch_html, "telegram": fetch_telegram}


# ---------- збірка ----------
def main():
    cfg = yaml.safe_load((ROOT / "config.yml").read_text(encoding="utf-8"))
    now = dt.datetime.now(dt.timezone.utc)
    rx = kw_regex(cfg["keywords"])

    # старі дані
    store_path = DOCS / "items.json"
    old = {}
    if store_path.exists():
        for it in json.loads(store_path.read_text(encoding="utf-8")).get("items", []):
            old[it["id"]] = it

    fresh, status = [], []
    offline = sys.argv[sys.argv.index("--offline") + 1] if "--offline" in sys.argv else None
    for src in cfg["sources"]:
        try:
            if offline:
                items = parse_rss_bytes(src, Path(offline).read_bytes())
            else:
                items = FETCHERS[src["type"]](src)
            status.append({"source": src["name"], "ok": True, "count": len(items)})
            fresh += items
        except Exception as ex:  # одне джерело не валить решту
            print(f"[!] {src['name']}: {ex}", file=sys.stderr)
            status.append({"source": src["name"], "ok": False, "error": str(ex)[:200]})

    for it in fresh:
        full = it.pop("_full")
        found = sorted({m.group(0) for m in rx.finditer(norm(it["title"] + " " + it["summary"] + " " + full))})
        it["mentions"] = found
        it["in_title"] = bool(rx.search(norm(it["title"])))
        prev = old.get(it["id"])
        it["first_seen"] = prev["first_seen"] if prev else now.isoformat()
        if not it["published"]:
            it["published"] = it["first_seen"]
        old[it["id"]] = it

    items = list(old.values())
    if cfg.get("max_age_days"):
        cutoff = (now - dt.timedelta(days=cfg["max_age_days"])).isoformat()
        items = [i for i in items if i["published"] >= cutoff]
    items.sort(key=lambda i: i["published"], reverse=True)
    items = items[: cfg.get("max_items", 1500)]

    # у JSON не пишемо updated, якщо нічого не змінилось — щоб не множити коміти
    prev_items = json.loads(store_path.read_text(encoding="utf-8")).get("items") if store_path.exists() else None
    data = {"keywords": cfg["keywords"], "status": status, "items": items}
    if prev_items == items and store_path.exists():
        data["updated"] = json.loads(store_path.read_text(encoding="utf-8")).get("updated")
    else:
        data["updated"] = now.isoformat()

    DOCS.mkdir(exist_ok=True)
    store_path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    write_feed(items, data["updated"])
    write_page(data)
    print(f"items: {len(items)}, with mentions: {sum(1 for i in items if i['mentions'])}")
    for s in status:
        print(" ", s)


def write_feed(items, updated):
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<rss version="2.0"><channel><title>VinFeed</title><link>.</link>'
             '<description>Зведена стрічка новин</description>']
    for i in items[:200]:
        pub = format_datetime(dt.datetime.fromisoformat(i["published"]))
        cat = "".join(f"<category>{escape(m)}</category>" for m in i["mentions"])
        parts.append(
            f"<item><title>{escape(i['title'])}</title><link>{escape(i['link'])}</link>"
            f"<guid isPermaLink='false'>{i['id']}</guid><pubDate>{pub}</pubDate>"
            f"<source url='{escape(i['link'])}'>{escape(i['source'])}</source>"
            f"<description>{escape(i['summary'])}</description>{cat}</item>")
    parts.append("</channel></rss>")
    (DOCS / "feed.xml").write_text("\n".join(parts), encoding="utf-8")


def write_page(data):
    tpl = (ROOT / "template.html").read_text(encoding="utf-8")
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    (DOCS / "index.html").write_text(tpl.replace("__DATA__", blob), encoding="utf-8")


if __name__ == "__main__":
    main()
