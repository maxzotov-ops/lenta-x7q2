#!/usr/bin/env python3
"""Збирає новини з RSS / HTML-сайтів / публічних Telegram-каналів в одну стрічку.

Запуск:  python fetch.py            (мережа)
         python fetch.py --offline tests/sample.xml   (перевірка на локальному файлі)
Результат: docs/items.json, docs/feed.xml, docs/index.html
"""
import os, random, sys, re, json, html, hashlib, time, datetime as dt
from concurrent.futures import ThreadPoolExecutor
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


def get(url, timeout=TIMEOUT, verify=True):
    # при 429 (ліміт частоти на спільних хостингах) чекаємо й повторюємо
    for attempt, pause in enumerate((6, 15, None)):
        r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout, verify=verify)
        if r.status_code != 429 or pause is None:
            break
        try:
            pause = min(int(r.headers.get("Retry-After", pause)), 30)
        except ValueError:
            pass
        time.sleep(pause + random.random() * 3)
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


def fetch_trends(src):
    """Google Trends «Trending now» RSS (geo=UA-05 — Вінницька область). Заголовок = пошуковий запит."""
    from urllib.parse import quote
    d = feedparser.parse(get(src["url"]).content)
    out = []
    for e in d.entries:
        q = (e.get("title") or "").strip()
        if not q:
            continue
        traffic = e.get("ht_approx_traffic", "")
        news = e.get("ht_news_item_title", "")
        summary = (f"Пошуків: {traffic}. " if traffic else "") + (f"Пишуть: {news}" if news else "")
        out.append(make_item(src["name"], q, "https://www.google.com/search?hl=uk&q=" + quote(q),
                             iso(e.get("published_parsed")), summary))
    return out


def _uk(v):
    return (v or {}).get("uk_UA", "") if isinstance(v, dict) else (v or "")


def fetch_prozorro(src):
    """Закупівлі Prozorro для регіону. Читаємо стрічку змін від нових до старих аж до «курсора» —
    моменту останнього ПОВНОГО проходу, тому пропуски запусків (GitHub-розклад нерегулярний) наздоганяються."""
    base = "https://public-api.prozorro.gov.ua/api/2.5/tenders"
    region = src.get("region", "Вінниц")
    t_start = time.time()
    now = dt.datetime.now(dt.timezone.utc)
    cur = src.get("_cursor_old")
    since = dt.datetime.fromtimestamp(cur - 600, dt.timezone.utc) if cur else now - dt.timedelta(minutes=src.get("lookback_minutes", 180))
    since = max(since, now - dt.timedelta(hours=src.get("max_catchup_hours", 48)))
    url = base + "?descending=1&limit=1000&opt_fields=procuringEntity,tenderID,status,procurementMethodType"
    found, pages, complete = {}, 0, True
    while url:
        if pages >= src.get("max_pages", 150) or time.time() - t_start > src.get("feed_budget_sec", 240):
            complete = False
            break
        j = get(url, timeout=40).json()
        pages += 1
        rows = j.get("data", [])
        for r in rows:
            addr = (r.get("procuringEntity") or {}).get("address") or {}
            if region in (addr.get("region") or "") and r.get("status") not in ("cancelled", "unsuccessful"):
                found.setdefault(r["id"], r)
        if not rows or dt.datetime.fromisoformat(rows[-1]["dateModified"]) < since:
            break
        url = (j.get("next_page") or {}).get("uri")

    def detail(tid):
        try:
            return get(f"{base}/{tid}", timeout=30).json()["data"]
        except Exception:
            return None
    ids = list(found)
    details, t1 = [], time.time()
    with ThreadPoolExecutor(max_workers=5) as pool:
        for k in range(0, len(ids), 10):          # порціями, з бюджетом часу
            if time.time() - t1 > src.get("detail_budget_sec", 240):
                complete = False
                break
            details.extend(pool.map(detail, ids[k:k + 10]))
    skipped = len(ids) - len(details)
    failed = sum(1 for d in details if not d)
    if failed:
        complete = False
    out = []
    for tid, d in zip(ids, details):
        if not d or not d.get("tenderID"):
            continue
        v = d.get("value") or {}
        buyer = (d.get("procuringEntity") or {}).get("name", "")
        end = ((d.get("tenderPeriod") or {}).get("endDate") or "")[:16].replace("T", " ")
        pub = d.get("datePublished") or (d.get("tenderPeriod") or {}).get("startDate") or d.get("date")
        try:
            pub = dt.datetime.fromisoformat(pub).astimezone(dt.timezone.utc).isoformat()
        except Exception:
            pub = None
        if pub and dt.datetime.fromisoformat(pub) < now - dt.timedelta(days=src.get("max_age_days", 3)):
            continue
        summ = f"{buyer}. " + (f"Очікувана вартість: {v.get('amount'):,.0f} {v.get('currency', '')}. " if v.get("amount") else "") + \
               (f"Подача пропозицій до {end}. " if end else "") + f"Статус: {d.get('status', '')}."
        out.append(make_item(src["name"], d.get("title", d["tenderID"]), "https://prozorro.gov.ua/tender/" + d["tenderID"], pub, summ))
    if complete:
        src["_cursor_new"] = int(t_start)
    src["_via"] = (f"prozorro: стрічка {pages} стор., від {since:%d.%m %H:%M}Z, у регіоні {len(found)}, "
                   f"без деталей {skipped + failed}, {'повний прохід' if complete else 'НЕПОВНИЙ (наздоженемо наступним запуском)'}")
    return out


def fetch_prozorro_sale(src):
    """Аукціони Prozorro.Sale з регіону. Список змін від дати (10 на сторінку, за зростанням часу).
    Читаємо від дати курсора до кінця; якщо не вклалися в бюджет — курсор не зсуваємо."""
    from zoneinfo import ZoneInfo
    region = src.get("region", "Вінниц")
    t_start = time.time()
    now = dt.datetime.now(dt.timezone.utc)
    cur = src.get("_cursor_old")
    since = dt.datetime.fromtimestamp(cur, dt.timezone.utc) - dt.timedelta(hours=3) if cur else now - dt.timedelta(days=src.get("lookback_days", 1))
    since = max(since, now - dt.timedelta(days=src.get("max_catchup_days", 5)))
    base = f"https://procedure.prozorro.sale/api/search/byDateModified/{since:%Y-%m-%d}"

    def page(n):
        for _ in range(2):
            try:
                return get(f"{base}?page={n}", timeout=40).json()
            except Exception:
                time.sleep(2)
        return None   # None = помилка; [] = кінець
    rows, pages, complete, n = [], 0, True, 1
    with ThreadPoolExecutor(max_workers=6) as pool:
        done = False
        while not done:
            if n > src.get("max_pages", 500) or time.time() - t_start > src.get("budget_sec", 280):
                complete = False
                break
            batch = list(range(n, n + 6))
            res = list(pool.map(page, batch))
            n += 6
            last_data = max([i for i, r in enumerate(res) if r], default=-1)
            for i, r in enumerate(res):
                if r:
                    rows.extend(r)
                    pages += 1
                elif r is None and i < last_data:
                    for _ in range(2):                  # помилка посеред даних — повторюємо
                        time.sleep(3)
                        r = page(batch[i])
                        if r is not None:
                            break
                    if r:
                        rows.extend(r)
                        pages += 1
                    elif r is None:
                        complete = False
            if last_data < len(res) - 1:                # після останньої сторінки з даними — кінець (API на «зайві» сторінки може віддавати помилку)
                done = True
    kyiv = ZoneInfo("Europe/Kyiv")

    def loc(d):
        return dt.datetime.fromisoformat(d.replace("Z", "+00:00")).astimezone(kyiv).strftime("%d.%m.%Y %H:%M")
    seen, out = set(), []
    for a in rows:
        aid = a.get("auctionId")
        if not aid or aid in seen:
            continue
        se = a.get("sellingEntity") or {}
        addrs = [se.get("address") or {}] + [i.get("address") or {} for i in a.get("items", [])] + \
                [(t.get("address") or {}) for t in a.get("currentTenants", [])]
        ok = any(region in _uk(x.get("region")) or region in _uk(x.get("locality")) for x in addrs)
        if not ok and not any(_uk(x.get("region")) for x in addrs):       # регіону немає зовсім → шукаємо слово в тексті
            ok = region in (_uk(a.get("title")) + " " + _uk(a.get("description")) + " " + _uk(se.get("name")))
        if not ok:
            continue
        seen.add(aid)
        pub = (a.get("tenderPeriod") or {}).get("startDate")
        pub = dt.datetime.fromisoformat(pub.replace("Z", "+00:00")).isoformat() if pub else None
        if pub and dt.datetime.fromisoformat(pub) < now - dt.timedelta(days=src.get("max_age_days", 3)):
            continue
        sid = (se.get("identifier") or {}).get("id", "")
        v = a.get("value") or {}
        tag = "Митний аукціон. " if sid == "43997544" else ""
        ap = (a.get("auctionPeriod") or {}).get("startDate")
        summ = tag + f"{_uk(se.get('name'))}. " + (f"Стартова ціна: {v['amount']:,.0f} {v.get('currency', '')}. " if v.get("amount") else "") + \
               (f"Аукціон: {loc(ap)}. " if ap else "") + _uk(a.get("description"))
        out.append(make_item(src["name"], _uk(a.get("title")) or aid, "https://prozorro.sale/auction/" + aid, pub, summ))
    if complete:
        src["_cursor_new"] = int(t_start)
    src["_via"] = (f"sale: від {since:%d.%m}, сторінок {pages}, записів {len(rows)}, у регіоні {len(out)}, "
                   f"{'повний прохід' if complete else 'НЕПОВНИЙ (наздоженемо наступним запуском)'}")
    return out


def fetch_setam(src):
    """СЕТАМ (setam.net.ua): список лотів із фільтром регіону. Беремо картки з посиланнями /auction/<id>, ідемо за пагінацією."""
    from urllib.parse import urljoin
    url, seen, out, pages, followed = src["url"], set(), [], 0, {src["url"]}
    queue, per_page, skipped = [src["url"]], [], 0
    while queue and pages < src.get("max_pages", 40):
        u = queue.pop(0)
        r = get(u, timeout=40)
        pages += 1
        before = len(out)
        soup = BeautifulSoup(r.content, "html.parser")
        for a in soup.find_all("a", href=True):
            h = urljoin(u, a["href"])
            if re.search(r"/auctions/page/\d+/|/auctions/.*/page/\d+$|[?&]page=\d+", h) and h not in followed and "/sort/" not in h and "/date/" not in h:
                if re.search(r"region(%3D|=)2", h):      # лише сторінки з нашим фільтром регіону
                    followed.add(h)
                    queue.append(h)
                else:
                    skipped += 1
            m = re.search(r"/auction/(\d+)", h)
            if not m or m.group(1) in seen:
                continue
            node = a
            for _ in range(8):                      # піднімаємося до «картки» з осмисленим текстом
                node = node.parent
                if node is None or node.name in ("body", "html"):
                    break
                if 60 <= len(node.get_text(" ", strip=True)) <= 900:
                    break
            if node is None:
                continue
            txt = re.sub(r"\s+", " ", node.get_text(" ", strip=True))
            if len(txt) < 20:
                continue
            seen.add(m.group(1))
            out.append(make_item(src["name"], txt[:140], "https://setam.net.ua/auction/" + m.group(1), None, txt))
        per_page.append(len(out) - before)
    src["_via"] = f"setam: сторінок {pages}, лотів {len(out)}, по сторінках {per_page}, у черзі {len(queue)}, відкинуто чужих посилань {skipped}"
    return out


HIST_MONTHS = {"СІЧЕНЬ": 1, "ЛЮТИЙ": 2, "БЕРЕЗЕНЬ": 3, "КВІТЕНЬ": 4, "ТРАВЕНЬ": 5, "ЧЕРВЕНЬ": 6, "ЛИПЕНЬ": 7,
               "СЕРПЕНЬ": 8, "ВЕРЕСЕНЬ": 9, "ЖОВТЕНЬ": 10, "ЛИСТОПАД": 11, "ГРУДЕНЬ": 12}


def fetch_history(src):
    """«Історія»: пам'ятні дати на рік (статичні сторінки). Дата події = published; у вкладці показуємо за днем і місяцем."""
    import calendar
    year = src.get("year", 2027)
    if src.get("file"):                                # статичний перелік у репозиторії (zakon.rada.gov.ua роботам закритий)
        out = []
        for line in (ROOT / src["file"]).read_text(encoding="utf-8").splitlines():
            p = line.split("|")
            if len(p) != 4 or not p[0].strip().isdigit():
                continue
            m, d = int(p[0]), int(p[1])
            pub = dt.datetime(year, m, min(d, calendar.monthrange(year, m)[1]), 12, tzinfo=dt.timezone.utc).isoformat()
            out.append(make_item(src["name"], p[2].strip(), "https://zakon.rada.gov.ua/laws/main/day" + p[3].strip(), pub, ""))
        src["_via"] = f"history/file: подій {len(out)}"
        if not out:
            raise RuntimeError("порожній файл")
        return out
    r = get(src["url"], timeout=60)
    soup = BeautifulSoup(r.content, "html.parser")
    out, per_month, bad, nonmono, undated, skipped = [], {}, 0, 0, 0, 0

    def add(m, d, text, idx):
        d = max(1, min(d, calendar.monthrange(year, m)[1]))
        pub = dt.datetime(year, m, d, 12, tzinfo=dt.timezone.utc).isoformat()
        out.append(make_item(src["name"], text[:160], f"{src['url']}#h{m:02d}{d:02d}-{idx}", pub, ""))
        per_month[m] = per_month.get(m, 0) + 1

    if src.get("parser") == "nrada":
        for tr in soup.find_all("tr"):
            for td in tr.find_all("td"):
                t = re.sub(r"\s+", " ", td.get_text(" ", strip=True))
                mm = re.match(r"^(\d{1,2})\s+(" + "|".join(UK_MONTHS) + r")\b", t, re.I)
                if mm:
                    add(UK_MONTHS[mm.group(2).lower()], int(mm.group(1)), t, len(out))
                    break
        src["_via"] = f"history/nrada: подій {len(out)}"
        if not out:
            raise RuntimeError("не знайдено жодної дати")
        return out

    idx = 0
    for btn in soup.find_all("button", attrs={"data-target": True}):
        name = btn.get_text(" ", strip=True).upper().split(" ")[0] if btn.get_text(strip=True) else ""
        m = HIST_MONTHS.get(name)
        card = soup.select_one(btn["data-target"]) if m else None
        if not card:
            continue
        day, tail, seen, skipping = None, False, set(), False
        for p in card.find_all(["p", "li"]):
            txt = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).replace(" ,", ",").replace(" .", ".")
            if len(txt) < 15:
                continue
            if re.match(r"^Цього\s+місяця", txt):   # далі йде перелік ювілеїв без прив'язки до дня
                tail = True
                continue
            if tail:
                dm = re.search(r"(?<!\d)(\d{1,2})\.(\d{2})\.(?:\s*)\d{4}", txt)
                key = re.sub(r"\W+", "", txt.lower())[:50]
                if dm and int(dm.group(2)) == m and 1 <= int(dm.group(1)) <= 31 and key not in seen:
                    seen.add(key)
                    idx += 1
                    add(m, int(dm.group(1)), txt, idx)
                elif key not in seen:
                    seen.add(key)
                    undated += 1
                    idx += 1
                    add(m, 1, "(без точної дати в місяці) " + txt, idx)
                continue
            lead, rest = None, txt
            strong = p.find(["strong", "b"])
            st = re.sub(r"\s+", " ", strong.get_text(" ", strip=True)) if strong else ""
            if st and txt.startswith(st) and re.fullmatch(r"\d{1,2}(\s*[–—-]\s*\d{1,2})?", st):
                lead, rest = int(re.match(r"\d+", st).group()), txt[len(st):].lstrip(" –—-.")
            else:
                mm = re.match(r"^(\d{1,2})(?:\s*[–—-]\s*\d{1,2})?\s*[–—-]\s+(\S.*)$", txt)
                if mm and not re.match(r"^\d+\s*(рок|рік|р\.)", txt):
                    lead, rest = int(mm.group(1)), mm.group(2)
            if lead is not None and not 1 <= lead <= 31:
                lead, rest = None, txt
            if lead is not None:
                skipping = False
                if day is not None and lead < day:
                    nonmono += 1
                day = lead
            elif day is None:
                dm = re.search(r"\((\d{2})\.(\d{2})\.\d{4}", txt)
                if dm and int(dm.group(2)) == m:
                    day = int(dm.group(1))
                else:
                    day = 1
                    bad += 1
            if skipping:                        # біографії в підпереліку «Вінничани – Герої України» не розносимо окремими подіями
                skipped += 1
                continue
            seen.add(re.sub(r"\W+", "", txt.lower())[:50])
            idx += 1
            add(m, day, rest, idx)
            if re.match(r"^Вінничани\s*[–—-]\s*Герої", rest):
                skipping = True
    src["_via"] = f"history/library: подій {len(out)}, по місяцях {[per_month.get(i, 0) for i in range(1, 13)]}, без дня {bad}, збій порядку {nonmono}, без точної дати (на 1-ше число) {undated}, пропущено біографій героїв {skipped}"
    if not out:
        raise RuntimeError("не знайдено жодної події")
    return out


def fetch_probe(src):
    """Діагностика (тимчасово): результат у status.via."""
    r = get(src["url"])
    t = r.text
    mode = src.get("mode", "")
    info = f"HTTP {r.status_code} {len(r.content)}B "
    if mode == "regions":
        soup = BeautifulSoup(r.content, "html.parser")
        out = []
        for i in soup.find_all("input", {"name": ["region", "court", "sort", "rv", "qd___R__", "qt___R__"]}):
            lab = i.find_parent("label") or (soup.find("label", {"for": i.get("id")}) if i.get("id") else None)
            txt = (lab.get_text(" ", strip=True) if lab else i.parent.get_text(" ", strip=True))[:40]
            if i.get("name") in ("region",) and "Вінниц" not in txt and "Всі" not in txt:
                continue
            if i.get("name") == "court" and "Вінниц" not in txt:
                continue
            out.append(f"{i.get('name')}={i.get('value')}|{i.get('id')}|{txt}")
        info += " ;; ".join(out)[:2300]
    elif mode == "keys":
        j = r.json()
        o = j[0] if isinstance(j, list) else j["data"][0]
        def keys(o, d=0):
            if isinstance(o, dict):
                return "{" + ",".join(k + (":" + keys(v, d+1) if d < 3 and isinstance(v, (dict, list)) else "") for k, v in o.items()) + "}"
            if isinstance(o, list):
                return "[" + (keys(o[0], d+1) if o else "") + "]"
            return ""
        info += keys(o)[:2300]
    elif mode == "links":
        soup = BeautifulSoup(r.content, "html.parser")
        seen, out = set(), []
        for a in soup.find_all("a", href=True):
            h = a["href"]
            if re.search(r"/(auction|lot|catalog)", h) and h not in seen:
                seen.add(h)
                out.append(h.replace("https://setam.net.ua", "") + "|" + re.sub(r"\s+", " ", a.get_text(" ", strip=True))[:60])
        info += f"links={len(out)} vin={t.count('Вінниц')} :: " + " ;; ".join(out[:22])
        for cls in ("lot", "auction", "card", "item"):
            els = soup.select(f"[class*={cls}]")
            if els:
                info += f" || .{cls}: {len(els)} e.g. {re.sub(chr(32)+'+', ' ', els[0].get_text(' ', strip=True))[:200]}"
    elif mode == "pager":
        soup = BeautifulSoup(r.content, "html.parser")
        out = []
        for a in soup.find_all("a", href=True):
            tx = a.get_text(" ", strip=True)
            if re.fullmatch(r"\d{1,3}|»|›|>|Наступна|Далі|Last|Next|Остання", tx) or re.search(r"page|/p/|offset", a["href"], re.I):
                out.append(a["href"].replace("https://setam.net.ua", "")[:110] + "|" + tx[:12])
        m = re.search(r"Показано[^<]{0,80}|Всього[^<]{0,80}|Знайдено[^<]{0,80}", soup.get_text(" ", strip=True))
        info += f"pager={len(out)} " + " ;; ".join(out[:14]) + " || total: " + (m.group(0) if m else "-")
    elif mode == "hist2":
        soup = BeautifulSoup(r.content, "html.parser")
        card = soup.find(id="collapseFive3")
        body = card.find(class_="card-body") if card else None
        kids = [k for k in (body.children if body else []) if getattr(k, "name", None)]
        out = [f"kids={len(kids)} cards={len(soup.select('.card-body'))} ids={[c.get('id') for c in soup.select('div.collapse')][:14]}"]
        for k in kids[:7]:
            out.append(f"<{k.name} {k.get('class')}> " + re.sub(r"\s+", " ", str(k))[:230].replace("<", "‹").replace(">", "›"))
        info += " ## ".join(out)[:2700]
    elif mode == "hist":
        out = []
        for key, n in (("ЛЮТИЙ", 2), ("БЕРЕЗЕНЬ", 1)):
            pos = [m.start() for m in re.finditer(key, t)]
            for p in pos[:n]:
                out.append(f"[{key}@{p}/{len(pos)}] " + re.sub(r"\s+", " ", t[max(0, p - 120):p + 700]).replace("<", "‹").replace(">", "›"))
        info += " ## ".join(out)[:2600]
    elif mode == "text":
        info += re.sub(r"\s+", " ", t)[:1800]
    elif mode == "ids":
        j = r.json()
        info += f"n={len(j)} first={j[0].get('_id')} {j[0].get('_meta')} last={j[-1].get('_id')} {j[-1].get('_meta')} auctionId={j[0].get('auctionId')} keys={[k for k in j[0] if 'id' in k.lower() or 'url' in k.lower()]}"
    elif mode == "table":
        soup = BeautifulSoup(r.content, "html.parser")
        rows = soup.select("table tr")[:4]
        info += f"rows={len(soup.select('table tr'))} " + " || ".join(re.sub(r"\s+", " ", x.get_text(" ", strip=True))[:230] for x in rows)
        info += " LINKS=" + ",".join(a.get("href", "") for a in soup.select("table a")[:3])
    src["_via"] = info
    return []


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



# ---------- auto: знайти RSS або розібрати список новин ----------
COMMON_FEEDS = ["/rss.xml", "/feed", "/feed/", "/rss", "/rss/", "/index.php?format=feed&type=rss",
                "/?feed=rss2", "/news/rss", "/uk/rss", "/ua/rss"]
DATE_RX = re.compile(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4})\b")
UK_MONTHS = {"січня": 1, "лютого": 2, "березня": 3, "квітня": 4, "травня": 5, "червня": 6, "липня": 7,
             "серпня": 8, "вересня": 9, "жовтня": 10, "листопада": 11, "грудня": 12}
UK_DATE = re.compile(r"(\d{1,2})\s+(" + "|".join(UK_MONTHS) + r")\s+(\d{4})", re.I)
SKIP_TITLE = re.compile(r"^(читати далі|докладніше|детальніше|більше|всі новини|усі новини|архів|read more)", re.I)


def site_root(url):
    from urllib.parse import urlsplit
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


def same_site(a, b):
    from urllib.parse import urlsplit
    ha, hb = urlsplit(a).netloc.lower().removeprefix("www."), urlsplit(b).netloc.lower().removeprefix("www.")
    return ha == hb


def uk_date(m):
    try:
        return dt.datetime(int(m.group(3)), UK_MONTHS[m.group(2).lower()], int(m.group(1)), 12, tzinfo=dt.timezone.utc).isoformat()
    except (ValueError, KeyError):
        return None


def find_date(a):
    """Шукаємо дату біля посилання: <time datetime>, або dd.mm.yyyy у батьківських блоках."""
    node = a
    for _ in range(4):
        node = node.parent
        if node is None:
            break
        t = node.find("time", attrs={"datetime": True})
        if t is not None:
            try:
                return dt.datetime.fromisoformat(t["datetime"].replace("Z", "+00:00")).astimezone(dt.timezone.utc).isoformat()
            except ValueError:
                pass
        txt = node.get_text(" ", strip=True)[:400]
        mu = UK_DATE.search(txt)
        if mu and uk_date(mu):
            return uk_date(mu)
        m = DATE_RX.search(txt)
        if m:
            try:
                d, mo, y = map(int, m.groups())
                return dt.datetime(y, mo, d, 12, tzinfo=dt.timezone.utc).isoformat()
            except ValueError:
                pass
    return None


def heuristic_items(src, soup, base_url, limit):
    """Без RSS: беремо посилання з довгим текстом (схоже на заголовок новини) на тому ж сайті."""
    seen, out = set(), []
    sel = "article a[href], h1 a[href], h2 a[href], h3 a[href], h4 a[href], [class*=news] a[href], [class*=post] a[href], [class*=title] a[href], [class*=article] a[href]"
    for a in soup.select(sel):
        href = urljoin(base_url, a["href"].strip())
        title = clean(a.get_text(" "))
        lead = UK_DATE.match(title)
        lead_date = None
        if lead:
            lead_date = uk_date(lead)
            title = title[lead.end():].lstrip(" -–—:·.")
        if (len(title) < 28 or href.startswith(("mailto:", "tel:", "javascript:")) or "#" in href.split("/")[-1]
                or not same_site(href, base_url) or href.rstrip("/") == base_url.rstrip("/")
                or SKIP_TITLE.match(title) or href in seen):
            continue
        seen.add(href)
        out.append(make_item(src["name"], title, href, lead_date or find_date(a), ""))
        if len(out) >= limit:
            break
    return out


def fetch_auto(src):
    url = src["url"]
    verify = not src.get("insecure", False)
    r = get(url, verify=verify)
    soup = BeautifulSoup(r.content, "html.parser")
    # 1) <link rel="alternate" type="application/rss+xml">
    cands = []
    for l in soup.find_all("link", attrs={"rel": re.compile("alternate", re.I)}):
        t = (l.get("type") or "").lower()
        if l.get("href") and ("rss" in t or "atom" in t or "xml" in t):
            cands.append(urljoin(url, l["href"]))
    # 2) типові адреси стрічок
    root = site_root(url)
    cands += [root + p for p in COMMON_FEEDS]
    tried = set()
    t_start = time.time()
    fails = 0
    for i, c in enumerate(cands):
        if c in tried:
            continue
        tried.add(c)
        # підбір лент не довше ~25 с на сайт; оголошені в <link> перевіряємо завжди
        if time.time() - t_start > 25 and c.startswith(root) and i >= len(cands) - len(COMMON_FEEDS):
            break
        try:
            items = parse_rss_bytes(src, get(c, timeout=6, verify=verify).content)
        except Exception:
            fails += 1
            if fails >= 4 and c.startswith(root):
                break
            continue
        if items:
            src["_via"] = f"rss: {c}"
            return items[: src.get("limit", 40)]
    src["_via"] = "html-auto"
    return heuristic_items(src, soup, url, src.get("limit", 30))


SCI_TERMS = ["Vinnytsia", "Vinnitsa", "Vinnytsya", "Vinnica", "Winnica", "Winniza", "Вінниця", "Вінниччина", "Винница"]


def _sci_date(v):
    """Дата публікації → ISO UTC; майбутні дати (онлайн-випуск наперед) стискаємо до «зараз»."""
    if not v:
        return None
    v = str(v)[:10]
    try:
        d = dt.datetime.fromisoformat(v if len(v) == 10 else v + "-01").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None
    return min(d, dt.datetime.now(dt.timezone.utc)).isoformat()


def _oa_abstract(inv, limit=300):
    if not inv:
        return ""
    pos = sorted((p, w) for w, ps in inv.items() for p in ps)
    return " ".join(w for _, w in pos)[:limit]


def fetch_science(src):
    """Наукові публікації про Вінницю: OpenAlex (згадка в назві/анотації або афіліація), Europe PMC, Crossref, Zenodo.
    Посилання завжди на DOI (якщо він є) — тому однакові статті з різних баз зливаються за id."""
    prov, days = src.get("provider", "openalex"), src.get("lookback_days", 40)
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    out = []

    def link_of(doi, fallback):
        doi = (doi or "").replace("https://doi.org/", "").strip()
        return ("https://doi.org/" + doi) if doi else fallback

    def authors(lst, n=3):
        lst = [a for a in lst if a]
        return ", ".join(lst[:n]) + (" та ін" if len(lst) > n else "")

    if prov in ("openalex", "openalex_aff"):
        field = "title_and_abstract.search" if prov == "openalex" else "raw_affiliation_strings.search"
        terms = "|".join(SCI_TERMS if prov == "openalex" else ["Vinnytsia", "Vinnitsa", "Вінниця", "Винница"])
        from urllib.parse import quote
        tag = "Згадка в тексті" if prov == "openalex" else "Афіліація автора з Вінниці"
        for page in range(1, 6):
            u = ("https://api.openalex.org/works?per-page=100&page=%d&sort=publication_date:desc"
                 "&select=doi,title,publication_date,primary_location,authorships,abstract_inverted_index,id"
                 "&filter=from_publication_date:%s,%s:%s") % (page, since, field, quote(terms))
            res = get(u, timeout=40).json().get("results", [])
            for w in res:
                title = w.get("title")
                if not title:
                    continue
                loc = (w.get("primary_location") or {}).get("source") or {}
                names = [(a.get("author") or {}).get("display_name") for a in w.get("authorships", [])]
                summ = f"{tag}. " + (f"{loc['display_name']}. " if loc.get("display_name") else "") + \
                       (authors(names) + ". " if names else "") + _oa_abstract(w.get("abstract_inverted_index"))
                out.append(make_item(src["name"], title, link_of(w.get("doi"), w.get("id") or ""), _sci_date(w.get("publication_date")), summ))
            if len(res) < 100:
                break
    elif prov == "europepmc":
        q = "(" + " OR ".join(f'"{t}"' for t in SCI_TERMS[:6]) + f") AND (FIRST_PDATE:[{since} TO 3000-01-01])"
        from urllib.parse import quote
        r = get("https://www.ebi.ac.uk/europepmc/webservices/rest/search?format=json&resultType=lite&pageSize=100&sort=P_PDATE_D%20desc&query=" + quote(q), timeout=40).json()
        for w in (r.get("resultList") or {}).get("result", []):
            link = link_of(w.get("doi"), f"https://europepmc.org/article/{w.get('source')}/{w.get('id')}")
            summ = "Згадка в тексті або афіліація. " + (f"{w['journalTitle']}. " if w.get("journalTitle") else "") + (w.get("authorString") or "")[:200]
            out.append(make_item(src["name"], w.get("title", "").rstrip("."), link, _sci_date(w.get("firstPublicationDate")), summ))
    elif prov == "crossref":
        from urllib.parse import quote
        r = get("https://api.crossref.org/works?rows=100&sort=published&order=desc&select=DOI,title,container-title,issued,author"
                f"&query.affiliation=Vinnytsia&filter=from-pub-date:{since}", timeout=40).json()
        for w in (r.get("message") or {}).get("items", []):
            if not w.get("title"):
                continue
            parts = (w.get("issued") or {}).get("date-parts", [[None]])[0]
            ds = "-".join(f"{p:02d}" if i else str(p) for i, p in enumerate([p for p in parts if p])) if parts and parts[0] else None
            names = [" ".join(filter(None, [a.get("given"), a.get("family")])) for a in w.get("author", [])]
            summ = "Афіліація автора з Вінниці. " + ((w.get("container-title") or [""])[0] + ". " if w.get("container-title") else "") + authors(names)
            out.append(make_item(src["name"], w["title"][0], link_of(w.get("DOI"), ""), _sci_date(ds), summ))
    elif prov == "zenodo":
        from urllib.parse import quote
        q = "(" + " OR ".join(f'"{t}"' for t in SCI_TERMS) + f") AND publication_date:[{since} TO *]"
        hits = []
        for page in (1, 2, 3):                      # без ключа Zenodo віддає ≤25 записів на сторінку
            h = ((get(f"https://zenodo.org/api/records?size=25&page={page}&sort=newest&q=" + quote(q), timeout=40).json()).get("hits") or {}).get("hits", [])
            hits += h
            if len(h) < 25:
                break
        for w in hits:
            m = w.get("metadata") or {}
            names = [(c.get("name") or "") for c in m.get("creators", [])]
            desc = re.sub(r"<[^>]+>", " ", m.get("description") or "")
            summ = "Zenodo, можливо без рецензування. " + authors(names) + ". " + desc[:250]
            out.append(make_item(src["name"], m.get("title") or w.get("id"), link_of(m.get("doi"), (w.get("links") or {}).get("html", "")), _sci_date(m.get("publication_date")), summ))
    src["_via"] = f"science/{prov}: від {since}, знайдено {len(out)}"
    seen, uniq = set(), []
    for it in out:
        if it["id"] not in seen and it["link"]:
            seen.add(it["id"])
            uniq.append(it)
    return uniq

def fetch_lots_file(src):
    """Лоти колекціонерських аукціонів з вінницькою прив'язкою. Сайти під захистом від ботів (Violity) збирає Claude через Chrome
    користувача й завантажує файл lots_violity.json: [{"id","url","title","added","ends","price","buy_now","place","q"}]."""
    p = ROOT / src.get("file", "lots_violity.json")
    if not p.exists():
        src["_via"] = "файл лотів ще не завантажено"
        return []
    rows = json.loads(p.read_text(encoding="utf-8"))
    out = []
    for r in rows:
        if not r.get("url") or not r.get("title"):
            continue
        pub = None
        if r.get("added"):
            try:
                pub = _sci_date(r["added"])
            except Exception:
                pub = None
        bits = [src.get("label", "Violity")]
        if r.get("price"):
            bits.append(f"Ціна: {r['price']} грн" + (f", купити зараз: {r['buy_now']} грн" if r.get("buy_now") else ""))
        if r.get("ends"):
            bits.append(f"Завершення: {r['ends']}")
        if r.get("place"):
            bits.append(r["place"])
        out.append(make_item(src["name"], r["title"], r["url"], pub, ". ".join(bits) + "."))
    src["_via"] = f"lots: у файлі {len(rows)}, лотів {len(out)}"
    return out


EUR_RX = re.compile(r"vinnyts|vinnit|vinnic|winnic|winniz|вінниц|винниц|вінничч", re.I)


def fetch_europeana(src):
    """Колекції Europeana (архівні фото, карти, документи, поштівки) зі згадкою Вінниці. Ключ — секрет EUROPEANA_API_KEY (в логах не показується)."""
    key = os.environ.get("EUROPEANA_API_KEY", "").strip()
    if not key:
        src["_via"] = "europeana: немає секрету EUROPEANA_API_KEY"
        return []
    from urllib.parse import quote
    days = src.get("lookback_days", 60)
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%dT00:00:00Z")
    terms = src.get("terms") or ["Vinnytsia", "Vinnitsa", "Vinnica", "Winnica", "Winniza", "Вінниця", "Винница"]
    q = "(" + " OR ".join(f'"{t}"' for t in terms) + ")"
    out, total = [], None
    try:
        for page in range(1, 4):
            u = ("https://api.europeana.eu/record/v2/search.json?rows=100&profile=standard&start=%d&query=%s"
                 "&qf=%s&sort=timestamp_created+desc&wskey=%s") % (
                     (page - 1) * 100 + 1, quote(q), quote(f"timestamp_created:[{since} TO *]"), quote(key))
            r = requests.get(u, headers={"User-Agent": UA}, timeout=40)
            if r.status_code != 200:
                src["_via"] = f"europeana: HTTP {r.status_code}"
                return out
            j = r.json()
            total = j.get("totalResults", total)
            items = j.get("items") or []
            for w in items:
                title = (w.get("title") or [""])[0].strip()
                link = (w.get("edmIsShownAt") or [""])[0] or w.get("guid", "")
                link = link.split("?")[0] if "europeana.eu" in link else link
                if not title or not link:
                    continue
                blob = json.dumps({k: v for k, v in w.items() if k not in ("guid", "link", "edmPreview", "edmIsShownBy", "rights", "id")}, ensure_ascii=False)
                m = EUR_RX.search(blob)
                if not m:
                    continue                                  # повнотекстовий пошук Europeana дає багато шуму — лишаємо лише записи, де справді є Вінниця
                bits = ["Europeana", "Збіг: " + m.group(0)]
                if w.get("dataProvider"):
                    bits.append(w["dataProvider"][0])
                if w.get("year"):
                    bits.append("Рік: " + str(w["year"][0]))
                if w.get("country"):
                    bits.append(w["country"][0])
                desc = re.sub(r"\s+", " ", (w.get("dcDescription") or [""])[0])[:250]
                out.append(make_item(src["name"], title[:200], link, _sci_date((w.get("timestamp_created") or "")[:10]), ". ".join(bits) + ". " + desc))
            if len(items) < 100:
                break
    except Exception as e:
        src["_via"] = "europeana: помилка " + type(e).__name__
        return out
    src["_via"] = f"europeana: від {since[:10]}, всього {total}, взято {len(out)}"
    return out

def fetch_ebay(src):
    """Оголошення eBay (Browse API) зі згадкою Вінниці: листівки, карти, значки, монети. Ключі — секрети EBAY_CLIENT_ID / EBAY_CLIENT_SECRET."""
    cid, sec = os.environ.get("EBAY_CLIENT_ID", "").strip(), os.environ.get("EBAY_CLIENT_SECRET", "").strip()
    if not cid or not sec:
        src["_via"] = "ebay: немає секретів EBAY_CLIENT_ID/EBAY_CLIENT_SECRET"
        return []
    out, stats = [], []
    try:
        r = requests.post("https://api.ebay.com/identity/v1/oauth2/token", auth=(cid, sec), timeout=30,
                          headers={"User-Agent": UA}, data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"})
        if r.status_code != 200:
            src["_via"] = f"ebay: токен HTTP {r.status_code}"
            return []
        tok = r.json().get("access_token", "")
        terms = src.get("terms") or ["Vinnytsia", "Vinnitsa", "Vinnica", "Winnica", "Winniza", "Вінниця", "Винница"]
        q = "(" + ",".join(terms) + ")"
        for mp in src.get("marketplaces") or ["EBAY_DE", "EBAY_PL", "EBAY_US", "EBAY_GB"]:
            rr = requests.get("https://api.ebay.com/buy/browse/v1/item_summary/search", timeout=40,
                              headers={"Authorization": "Bearer " + tok, "X-EBAY-C-MARKETPLACE-ID": mp, "User-Agent": UA},
                              params={"q": q, "limit": 100, "sort": "newlyListed"})
            if rr.status_code != 200:
                stats.append(f"{mp}:HTTP {rr.status_code}")
                continue
            got = 0
            for w in rr.json().get("itemSummaries") or []:
                title = (w.get("title") or "").strip()
                link = (w.get("itemWebUrl") or "").split("?")[0]
                if not title or not link or not EUR_RX.search(title):
                    continue                                  # лишаємо лише ті, де Вінниця є в назві
                pr = w.get("price") or {}
                bits = ["eBay " + mp.replace("EBAY_", "")]
                if pr.get("value"):
                    bits.append(f"Ціна: {pr['value']} {pr.get('currency', '')}")
                if (w.get("itemLocation") or {}).get("country"):
                    bits.append("Країна: " + w["itemLocation"]["country"])
                out.append(make_item(src["name"], title[:200], link, _sci_date((w.get("itemCreationDate") or "")[:10]), ". ".join(bits) + "."))
                got += 1
            stats.append(f"{mp}:{got}")
    except Exception as e:
        src["_via"] = "ebay: помилка " + type(e).__name__
        return out
    src["_via"] = "ebay: " + ", ".join(stats) + f"; разом {len(out)}"
    return out

FETCHERS = {"ebay": fetch_ebay, "europeana": fetch_europeana, "lots_file": fetch_lots_file, "science": fetch_science, "auto": fetch_auto, "rss": fetch_rss, "trends": fetch_trends, "html": fetch_html, "telegram": fetch_telegram, "probe": fetch_probe, "prozorro": fetch_prozorro, "prozorro_sale": fetch_prozorro_sale, "setam": fetch_setam, "history": fetch_history}


DATE_TYPES = ("auto", "html", "rss")      # джерела, де дата може бути невідомою → читаємо її зі сторінки статті


def page_date(url):
    """Дата публікації зі сторінки статті. Повертає ISO UTC або None (сторінка є, дати немає). Мережева помилка → виняток."""
    from zoneinfo import ZoneInfo
    r = get(url, timeout=15)
    soup = BeautifulSoup(r.content, "html.parser")
    now = dt.datetime.now(dt.timezone.utc)

    def parse(v):
        v = (v or "").strip()
        if not v:
            return None
        try:
            d = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
        if d.tzinfo is None:
            d = d.replace(tzinfo=ZoneInfo("Europe/Kyiv")) if len(v) > 10 else d.replace(hour=12, tzinfo=dt.timezone.utc)
        d = d.astimezone(dt.timezone.utc)
        return d.isoformat() if d <= now + dt.timedelta(days=1) else None
    cands = []
    for m in soup.find_all("meta"):
        key = (m.get("property") or m.get("name") or m.get("itemprop") or "").lower()
        if key in ("article:published_time", "og:article:published_time", "og:published_time", "datepublished",
                   "pubdate", "publishdate", "date", "dc.date.issued", "dc.date"):
            cands.append(m.get("content"))
    cands += re.findall(r'"datePublished"\s*:\s*"([^"]+)"', r.text)
    for t in soup.find_all(attrs={"itemprop": "datePublished"}):
        cands.append(t.get("datetime") or t.get("content"))
    t = soup.find("time", attrs={"datetime": True})
    if t is not None:
        cands.append(t["datetime"])
    for c in cands:
        out = parse(c)
        if out:
            return out
    h = soup.find("h1")                       # останній шанс: дата текстом поруч із заголовком
    node = h
    for _ in range(3):
        if node is None:
            break
        txt = node.get_text(" ", strip=True)[:600]
        mu = UK_DATE.search(txt)
        if mu and uk_date(mu):
            return uk_date(mu)
        m = DATE_RX.search(txt)
        if m:
            try:
                d_, mo, y = map(int, m.groups())
                return parse(f"{y:04d}-{mo:02d}-{d_:02d}")
            except ValueError:
                pass
        node = node.parent
    return None


def lifestyle_filter(cfg, fresh, need_topic=True):
    """Вкладка «Лайфстайл»: лишаємо матеріали з потрібних тем, відсікаємо політику/плітки/закони інших країн."""
    lf = cfg.get("lifestyle_filter")
    if not lf:
        return
    from urllib.parse import unquote
    topics = {k: [w.lower() for w in v] for k, v in (lf.get("topics") or {}).items()}
    skip = [re.compile(r"(?<![^\W\d_])" + re.escape(w.lower())) for w in lf.get("skip", [])]
    keep, no_topic, skipped = [], 0, 0
    for it in fresh:
        if it.get("group") != "lifestyle":
            keep.append(it)
            continue
        head = (it["title"] + " " + it["summary"]).lower()
        if any(r.search(head) for r in skip):
            skipped += 1
            continue
        hay = head + " " + unquote(it["link"]).lower()
        tags = [t for t, ws in topics.items() if any(w in hay for w in ws)]
        if not tags and need_topic:
            no_topic += 1
            continue
        it["tags"] = tags
        keep.append(it)
    fresh[:] = keep
    print(f"[лайфстайл] відсічено за фільтром {skipped}, поза темами {no_topic}", file=sys.stderr)


LS_PROMPT = """Ти — редактор-відбірник для українського регіонального медіа. З іноземних сайтів-донорів (німецьких, польських, американських) відбираєш матеріали, які редактор зможе переробити для українського читача.

БРАТИ (тема → мітка):
1. Побут і економія: прибирання, прання, видалення плям/плісняви/накипу, догляд за побутовою технікою, економія світла та тепла.
2. Сад і рослини: сезонна обрізка, підживлення (попіл, лушпиння, прості засоби), догляд за кімнатними рослинами, зберігання врожаю.
3. Кулінарія: зберігання продуктів, виправлення помилок у приготуванні, прості пропорції, кулінарні лайфхаки.
4. Здоров'я: доказове, базове — сон, тиск, вода, користь доступних продуктів, самопочуття при зміні погоди.
5. Техніка і смартфони: економія заряду батареї, очищення пам'яті, корисні налаштування Android/Windows/Telegram.
6. Сезонна безпека: авто взимку/влітку, ожеледиця, обігрівачі/генератори, захист від спеки чи морозу.

ІГНОРУВАТИ: політику, шоу-бізнес, гороскопи, плітки, кримінал; локальні закони/штрафи/ціни іншої країни, що не працюють в Україні; товари, бренди чи інгредієнти, яких немає у звичайних українських магазинах; очевидну воду без конкретної інструкції, цифр, температур чи пропорцій; рекламні добірки товарів.

Для кожного матеріалу з пронумерованого списку вирішуй лише за заголовком, анонсом і адресою. Якщо сумніваєшся — не бери.
Відповідь — ЛИШЕ JSON-масив без пояснень: [{"i": <номер>, "take": true|false, "topic": "<мітка теми 1-6 або порожньо>", "uk": "<заголовок українською, до 90 символів, лише якщо take=true>"}]"""


def lifestyle_llm(cfg, fresh, old, now):
    """Відбір «Лайфстайлу» за змістом через Claude. Рішення кешуються (docs/lifestyle_judged.json), щоб не платити двічі.
    Без ANTHROPIC_API_KEY лишається лише грубий фільтр за ключовими словами."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key or not cfg.get("lifestyle_filter"):
        return False
    path = DOCS / "lifestyle_judged.json"
    judged = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    maxage = (cfg.get("max_age_days_group") or {}).get("lifestyle", cfg.get("max_age_days", 30))
    cutoff = (now - dt.timedelta(days=maxage)).isoformat()
    cand = [it for it in fresh if it.get("group") == "lifestyle" and it["id"] not in old
            and it["id"] not in judged and it.get("published") and it["published"] >= cutoff]
    cand = cand[:cfg.get("lifestyle_llm_per_run", 120)]
    model = cfg.get("lifestyle_model", "claude-haiku-5-5")
    verdict = {}
    for k in range(0, len(cand), 25):
        batch = cand[k:k + 25]
        lines = "\n".join(f'{n}. [{it["source"]}] {it["title"]} — {it["summary"][:250]} ({it["link"][:140]})' for n, it in enumerate(batch))
        try:
            r = requests.post("https://api.anthropic.com/v1/messages", timeout=90,
                              headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                              json={"model": model, "max_tokens": 4000, "system": LS_PROMPT,
                                    "messages": [{"role": "user", "content": lines}]})
            r.raise_for_status()
            text = "".join(b.get("text", "") for b in r.json().get("content", []))
            arr = json.loads(text[text.index("["): text.rindex("]") + 1])
        except Exception as ex:
            print(f"[лайфстайл-llm] збій пакета {k // 25}: {str(ex)[:120]}", file=sys.stderr)
            continue                                   # не кешуємо — спробуємо наступного запуску
        for v in arr:
            try:
                verdict[batch[int(v["i"])]["id"]] = v
            except (KeyError, ValueError, IndexError, TypeError):
                pass
    for it in cand:
        v = verdict.get(it["id"])
        if v is not None:
            judged[it["id"]] = ({"topic": str(v.get("topic", ""))[:40], "uk": str(v.get("uk", ""))[:120]} if v.get("take") is True else 0)
    keep = []
    for it in fresh:
        if it.get("group") != "lifestyle":
            keep.append(it)
            continue
        j = judged.get(it["id"])
        if it["id"] in old:
            keep.append(it)                            # вже відібране раніше
        elif isinstance(j, dict):
            it["tags"] = [j["topic"]] if j.get("topic") else it.get("tags", [])
            if j.get("uk"):
                it["title_uk"] = j["uk"]
            keep.append(it)
    fresh[:] = keep
    if len(judged) > 6000:                             # кеш не росте безмежно: лишаємо найновіші рішення
        judged = dict(list(judged.items())[-4000:])
    path.write_text(json.dumps(judged, ensure_ascii=False), encoding="utf-8")
    print(f"[лайфстайл-llm] оцінено {len(verdict)}, взято {sum(1 for i in verdict if isinstance(judged.get(i), dict))}", file=sys.stderr)
    return True


def science_manual(cfg, fresh, old, now):
    """Українські заголовки для «Науки» без API-ключа. Статті показуються одразу (мовою оригіналу); кандидати на переклад
    складаються в docs/science_pending.json, а раз на день Claude завантажує science_verdicts.json: {id: {"uk": "...", "desc": "..."}}."""
    ver_p, pend_p = ROOT / "science_verdicts.json", DOCS / "science_pending.json"
    try:
        verdicts = json.loads(ver_p.read_text(encoding="utf-8")) if ver_p.exists() else {}
    except ValueError:
        verdicts = {}
    cyr = lambda t: sum("а" <= c.lower() <= "я" or c.lower() in "іїєґ" for c in t) > 0.4 * max(1, sum(c.isalpha() for c in t))
    need = []
    for it in list(fresh) + list(old.values()):
        if it.get("group") != "science":
            continue
        v, prev = verdicts.get(it["id"]), old.get(it["id"]) or {}
        if isinstance(v, dict) and v.get("uk"):
            it["title_uk"] = v["uk"]
            if v.get("desc"):
                it["desc"] = v["desc"]
        else:
            for k in ("title_uk", "desc"):
                if prev.get(k) and not it.get(k):
                    it[k] = prev[k]
        if not it.get("title_uk") and not cyr(it["title"]):
            need.append({k: it.get(k) for k in ("id", "source", "title", "link", "published")})
    seen, uniq = set(), []
    for e in sorted(need, key=lambda e: e["published"] or "", reverse=True):
        if e["id"] not in seen:
            seen.add(e["id"])
            uniq.append(e)
    DOCS.mkdir(exist_ok=True)
    pend_p.write_text(json.dumps({"generated": now.isoformat(), "items": uniq[:300]}, ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"[наука] чекають на український заголовок {len(uniq)}", file=sys.stderr)


def lots_manual(cfg, fresh, old, now):
    """Українські заголовки для «Лотів» (eBay та ін.): lots_verdicts.json {id: {"uk": "..."}}; кандидати — docs/lots_pending.json."""
    ver_p, pend_p = ROOT / "lots_verdicts.json", DOCS / "lots_pending.json"
    try:
        verdicts = json.loads(ver_p.read_text(encoding="utf-8")) if ver_p.exists() else {}
    except ValueError:
        verdicts = {}
    cyr = lambda t: sum("а" <= c.lower() <= "я" or c.lower() in "іїєґ" for c in t) > 0.4 * max(1, sum(c.isalpha() for c in t))
    need, seen = [], set()
    for it in list(fresh) + list(old.values()):
        if it.get("group") != "lots":
            continue
        m = re.search(r"/itm/(\d+)", it.get("link") or "")
        v, prev = verdicts.get(it["id"]) or (verdicts.get("itm:" + m.group(1)) if m else None), old.get(it["id"]) or {}
        if isinstance(v, dict) and v.get("uk"):
            it["title_uk"] = v["uk"]
        elif prev.get("title_uk") and not it.get("title_uk"):
            it["title_uk"] = prev["title_uk"]
        if not it.get("title_uk") and not cyr(it["title"]) and it["id"] not in seen:
            seen.add(it["id"])
            need.append({k: it.get(k) for k in ("id", "source", "title", "link", "published")})
    DOCS.mkdir(exist_ok=True)
    pend_p.write_text(json.dumps({"generated": now.isoformat(), "items": need[:300]}, ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"[лоти] чекають на український заголовок {len(need)}", file=sys.stderr)


def lifestyle_manual(cfg, fresh, old, now):
    """Відбір «Лайфстайлу» без API-ключа. Збирач складає кандидатів у docs/lifestyle_pending.json; раз на день Claude
    оцінює їх і завантажує lifestyle_verdicts.json. Вердикт: схвалення = {"topic","uk"}; відхилення = 0 або
    {"reject": "<український переклад заголовка>", "why": "причина", "src": "джерело"}. Відхилене записується в
    docs/lifestyle_rejected_log.json (його видно у вкладці), а схвалення повертає й раніше відхилене."""
    if not cfg.get("lifestyle_filter"):
        return
    pend_p, rej_p, ver_p = DOCS / "lifestyle_pending.json", DOCS / "lifestyle_rejected.json", ROOT / "lifestyle_verdicts.json"
    log_p = DOCS / "lifestyle_rejected_log.json"
    rd = lambda p, d: json.loads(p.read_text(encoding="utf-8")) if p.exists() else d
    try:
        pending, rejected, verdicts = {e["id"]: e for e in rd(pend_p, {}).get("items", [])}, set(rd(rej_p, [])), rd(ver_p, {})
        rlog = rd(log_p, [])
    except ValueError:
        pending, rejected, verdicts, rlog = {}, set(), {}, []
    ok = lambda v: isinstance(v, dict) and "reject" not in v
    no = lambda v: v == 0 or v is False or (isinstance(v, dict) and "reject" in v)
    maxage = (cfg.get("max_age_days_group") or {}).get("lifestyle", cfg.get("max_age_days", 30))
    cutoff = (now - dt.timedelta(days=maxage)).isoformat()
    info = dict(pending)
    for it in fresh:
        if it.get("group") == "lifestyle":
            info.setdefault(it["id"], {k: it.get(k) for k in ("id", "source", "title", "link", "published")})
    rejected -= {i for i, v in verdicts.items() if ok(v)}
    rlog = [r for r in rlog if not ok(verdicts.get(r["id"]))]
    keep, added = [], 0
    for it in fresh:
        if it.get("group") != "lifestyle" or it["id"] in old:
            v0 = verdicts.get(it["id"])
            if it.get("group") == "lifestyle" and ok(v0):   # уточнення вердикту для вже відомих записів
                if v0.get("uk"):
                    it["title_uk"] = v0["uk"]
                if v0.get("desc"):
                    it["desc"] = v0["desc"]
                if v0.get("topic"):
                    it["tags"] = [v0["topic"]]
            keep.append(it)
            continue
        v = verdicts.get(it["id"])
        if ok(v):
            it["tags"] = [v["topic"]] if v.get("topic") else it.get("tags", [])
            if v.get("uk"):
                it["title_uk"] = v["uk"]
            if v.get("desc"):
                it["desc"] = v["desc"]
            keep.append(it)
            pending.pop(it["id"], None)
            added += 1
        elif it.get("published") and it["published"] >= cutoff and it["id"] not in rejected and v is None:
            pending.setdefault(it["id"], {k: it.get(k) for k in ("id", "source", "title", "link", "published", "summary", "tags")})
    fresh[:] = keep
    logged = {r["id"] for r in rlog}
    for i, v in verdicts.items():
        if no(v):
            rejected.add(i)
            e = info.get(i) or {}
            pending.pop(i, None)
            if isinstance(v, dict) and i not in logged:
                rlog.append({"id": i, "source": e.get("source") or v.get("src", ""), "title": e.get("title", ""), "uk": v["reject"],
                             "why": v.get("why", ""), "link": e.get("link", ""), "date": now.date().isoformat()})
        elif ok(v) and i in pending and i not in old:
            e = pending.pop(i)
            fresh.append({"id": i, "source": e["source"], "title": e["title"], "link": e["link"], "published": e["published"],
                          "summary": e["summary"], "_full": e["summary"], "group": "lifestyle",
                          "tags": [v["topic"]] if v.get("topic") else (e.get("tags") or []),
                          **({"title_uk": v["uk"]} if v.get("uk") else {}), **({"desc": v["desc"]} if v.get("desc") else {})})
            added += 1
    for i, v in verdicts.items():             # уточнення українського заголовка/опису вже відібраних
        if ok(v) and i in old:
            if v.get("uk"):
                old[i]["title_uk"] = v["uk"]
            if v.get("desc"):
                old[i]["desc"] = v["desc"]
            if v.get("topic"):
                old[i]["tags"] = [v["topic"]]
    pending = {i: e for i, e in pending.items() if e["published"] >= cutoff and i not in rejected and i not in verdicts}
    if len(pending) > 300:
        pending = dict(sorted(pending.items(), key=lambda x: x[1]["published"], reverse=True)[:300])
    DOCS.mkdir(exist_ok=True)
    pend_p.write_text(json.dumps({"generated": now.isoformat(), "items": list(pending.values())}, ensure_ascii=False, indent=0), encoding="utf-8")
    rej_p.write_text(json.dumps(sorted(rejected)[-6000:]), encoding="utf-8")
    log_p.write_text(json.dumps(rlog[-300:], ensure_ascii=False), encoding="utf-8")
    print(f"[лайфстайл] у черзі на оцінку {len(pending)}, схвалено зараз {added}, відхилених у пам'яті {len(rejected)}", file=sys.stderr)



DEEP_BUDGET = 300
DEEP_SKIP_GROUPS = {"trends"}   # у «Трендах» немає статей; решта вкладок перевіряється повністю


def deep_scan(fresh, old, rx):
    """Глибокий пошук «вінницького сліду»: для нових записів, де ключа немає в заголовку/анонсі,
    відкриваємо сторінку статті й шукаємо ключі в усьому тексті (хоч одне слово в кінці).
    Текст в items.json не зберігається — лише позначка збігів. Блокування/403/429 не обходимо."""
    from urllib.parse import urlparse
    cand = []
    for it in fresh:
        if it.get("group") in DEEP_SKIP_GROUPS:
            continue
        prev = old.get(it["id"])
        if prev and prev.get("deep"):
            continue
        host = urlparse(it["link"]).netloc
        if not host or host.endswith("t.me") or host == "news.google.com":
            continue
        if rx.search(norm(it["title"] + " " + it["summary"] + " " + it["_full"])):
            continue
        cand.append(it)
    cand = cand[:DEEP_BUDGET]

    def work(it):
        try:
            r = requests.get(it["link"], headers={"User-Agent": UA}, timeout=15)
            if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
                return
            soup = BeautifulSoup(r.content, "html.parser")
            for t in soup(["script", "style", "nav", "header", "footer", "aside", "form", "noscript"]):
                t.decompose()
            root = (soup.select_one("[itemprop=articleBody]") or soup.find("article") or soup.find("main")
                    or soup.select_one(".entry-content, .post-content, .article-content, .news-text") or soup.body)
            if root is not None:
                it["_full"] = clean(root.get_text(" "))[:30000]
                it["deep"] = True
        except Exception:
            pass

    if cand:
        with ThreadPoolExecutor(max_workers=6) as ex:
            list(ex.map(work, cand))
        print(f"deep scan: {len(cand)} перевірено, ok {sum(1 for i in cand if i.get('deep'))}")


def resolve_dates(cfg, fresh, old, now):
    """Новини без власної дати не вважаємо «щойно з'явилися»: беремо дату зі статті; немає дати — не показуємо."""
    stype = {s["name"]: s.get("type", "auto") for s in cfg["sources"]}
    skip_groups = ("history", "trends", "procure", "auctions")
    for it in fresh:                          # дату вже з'ясовано раніше — беремо збережену
        o = old.get(it["id"])
        if not it["published"] and o and o.get("published") and o["published"] != o.get("first_seen"):
            it["published"] = o["published"]
    targets = [it for it in fresh if not it["published"] and stype.get(it["source"]) in DATE_TYPES]
    tids = {t["id"] for t in targets}
    for it in old.values():                   # міграція: раніше такі отримували дату першого побачення
        if (it.get("published") == it.get("first_seen") and stype.get(it["source"]) in DATE_TYPES
                and it.get("group") not in skip_groups and it.get("id") not in tids):
            targets.append(it)
    cap = cfg.get("date_lookups_per_run", 150)
    targets = targets[:cap]
    t0, res = time.time(), {}

    def one(it):
        if time.time() - t0 > 150:
            return it["id"], "skip"
        try:
            return it["id"], page_date(it["link"]) or "none"
        except Exception:
            return it["id"], "skip"
    with ThreadPoolExecutor(max_workers=8) as pool:
        for i, v in pool.map(one, targets):
            res[i] = v
    dropped = fixed = 0
    keep = []
    for it in fresh:
        v = res.get(it["id"])
        if it["published"] or v is None:
            keep.append(it)
        elif v not in ("none", "skip"):
            it["published"] = v
            fixed += 1
            keep.append(it)
        else:
            dropped += 1                      # дати немає/не вдалось прочитати — не публікуємо (спробуємо наступного разу)
    fresh[:] = keep
    for i, v in res.items():
        if i in old:
            if v == "none":
                del old[i]
                dropped += 1
            elif v != "skip":
                old[i]["published"] = v
                fixed += 1
    print(f"[дати] перевірено {len(res)}, виправлено {fixed}, відкинуто {dropped}", file=sys.stderr)


# ---------- збірка ----------
def main():
    cfg = yaml.safe_load((ROOT / "config.yml").read_text(encoding="utf-8"))
    now = dt.datetime.now(dt.timezone.utc)
    rx = kw_regex(cfg["keywords"])

    # старі дані
    store_path = DOCS / "items.json"
    old = {}
    old_status = {}
    if store_path.exists():
        old_status = {x["source"]: x for x in json.loads(store_path.read_text(encoding="utf-8")).get("status", [])}
    if store_path.exists():
        for it in json.loads(store_path.read_text(encoding="utf-8")).get("items", []):
            if it.get("group") == "courts":      # вкладку «Суди» прибрано
                continue
            if it.get("group") == "orgs":        # «Установи» об'єднано з «Місто»
                it["group"] = "city"
            old[it["id"]] = it
    # прибрати старі записи джерел, яких уже немає в конфігу (вкладки область/місто/держава)
    _names = {s["name"] for s in cfg["sources"]}
    old = {k: v for k, v in old.items()
           if not (v.get("group") in (None, "", "oblast", "city", "state") and v.get("source") not in _names)}

    old = {k: v for k, v in old.items() if not str(v.get("source") or "").startswith("Violity")}
    _gids = {g["id"] for g in cfg["groups"]} | {"oblast"}
    old = {k: v for k, v in old.items() if (v.get("group") or "oblast") in _gids}   # вкладку прибрано з конфігу → її записи теж

    fresh, status = [], []
    offline = sys.argv[sys.argv.index("--offline") + 1] if "--offline" in sys.argv else None

    def run(src):
        t0 = time.time()
        try:
            if offline:
                items = parse_rss_bytes(src, Path(offline).read_bytes())
            else:
                items = FETCHERS[src.get("type", "auto")](src)
            for it in items:
                it["group"] = src.get("group", "oblast")
            return src, items, {"source": src["name"], "ok": True, "count": len(items),
                                "via": src.get("_via", src.get("type", "auto")), "sec": round(time.time() - t0, 1),
                                "ts": int(time.time()), "cursor": src.get("_cursor_new", src.get("_cursor_old"))}
        except Exception as ex:  # одне джерело не валить решту
            print(f"[!] {src['name']}: {ex}", file=sys.stderr)
            return src, [], {"source": src["name"], "ok": False, "error": str(ex)[:160], "sec": round(time.time() - t0, 1),
                                         "ts": int(time.time()), "cursor": src.get("_cursor_old")}

    from concurrent.futures import wait as fwait
    ex = ThreadPoolExecutor(max_workers=12)
    # щадимо сайти: джерело, успішно опитане менше ніж MIN_GAP хв тому, пропускаємо (крім Telegram)
    MIN_GAP = cfg.get("min_gap_minutes", 50)
    todo = []
    for src in cfg["sources"]:
        o = old_status.get(src["name"])
        if (not offline and o and src.get("type") not in ("telegram", "probe", "prozorro") and o.get("ts")
                and time.time() - o["ts"] < src.get("min_gap_minutes", MIN_GAP) * 60):
            status.append(o)
        else:
            src["_cursor_old"] = (o or {}).get("cursor")
            todo.append(src)
    futs = {ex.submit(run, s): s for s in todo}
    done, pending = fwait(futs, timeout=600)  # загальний ліміт, щоб один «завислий» сайт не блокував усе
    for f in futs:  # зберігаємо порядок конфігу
        if f in done:
            src, items, st = f.result()
            status.append(st)
            fresh += items
        else:
            status.append({"source": futs[f]["name"], "ok": False, "error": "timeout (завис)", "sec": 600,
                           "cursor": futs[f].get("_cursor_old")})
            print(f"[!] {futs[f]['name']}: hung", file=sys.stderr)
    ex.shutdown(wait=False, cancel_futures=True)

    use_llm = bool(os.environ.get("ANTHROPIC_API_KEY"))
    lifestyle_filter(cfg, fresh, need_topic=False)
    resolve_dates(cfg, fresh, old, now)
    deep_scan(fresh, old, rx)
    if use_llm:
        lifestyle_llm(cfg, fresh, old, now)
    else:
        lifestyle_manual(cfg, fresh, old, now)
    science_manual(cfg, fresh, old, now)
    lots_manual(cfg, fresh, old, now)
    for it in fresh:
        full = it.pop("_full")
        found = sorted({m.group(0) for m in rx.finditer(norm(it["title"] + " " + it["summary"] + " " + full))})
        prev = old.get(it["id"])
        if prev and prev.get("deep"):          # глибокий збіг, знайдений раніше, не губимо
            found = sorted(set(found) | set(prev.get("mentions", [])))
            it["deep"] = True
        it["mentions"] = found
        it["in_title"] = bool(rx.search(norm(it["title"])))
        it["first_seen"] = prev["first_seen"] if prev else now.isoformat()
        if it.get("group") != "history" and (not it["published"] or it["published"] > (now + dt.timedelta(days=1)).isoformat()):
            it["published"] = it["first_seen"]  # немає дати або помилково «з майбутнього»
        old[it["id"]] = it

    items = list(old.values())
    for i in items:
        i.setdefault("group", "oblast")
    items = [i for i in items if i.get("group") != "collections" or EUR_RX.search((i.get("title") or "") + " " + (i.get("summary") or ""))]
    if cfg.get("max_age_days"):
        cutoff = (now - dt.timedelta(days=cfg["max_age_days"])).isoformat()
        gages = cfg.get("max_age_days_group") or {}
        items = [i for i in items if i["published"] >= (
                 (now - dt.timedelta(days=gages[i["group"]])).isoformat() if i.get("group") in gages
                 else cutoff)]
    items.sort(key=lambda i: i["published"], reverse=True)
    # ліміт — на кожну вкладку окремо, щоб потік закупівель не витісняв новини
    caps = cfg.get("max_items_per_group") or {}
    dflt = caps.get("default", cfg.get("max_items", 1500))
    cnt, kept = {}, []
    for i in items:                                  # items уже відсортовані від нових до старих
        g = i.get("group", "oblast")
        cnt[g] = cnt.get(g, 0) + 1
        if cnt[g] <= caps.get(g, dflt):
            kept.append(i)
    items = kept

    # у JSON не пишемо updated, якщо нічого не змінилось — щоб не множити коміти
    prev_items = json.loads(store_path.read_text(encoding="utf-8")).get("items") if store_path.exists() else None
    groups = cfg.get("groups") or [{"id": "oblast", "title": "Область"}]
    data = {"keywords": cfg["keywords"], "groups": groups, "status": status, "items": items}
    if prev_items == items and store_path.exists():
        data["updated"] = json.loads(store_path.read_text(encoding="utf-8")).get("updated")
    else:
        data["updated"] = now.isoformat()

    DOCS.mkdir(exist_ok=True)
    store_path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    write_feed([i for i in items if i["group"] not in ("history", "lifestyle", "science", "lots", "collections")], data["updated"])
    for g in groups:
        write_feed([i for i in items if i["group"] == g["id"]], data["updated"], f"feed-{g['id']}.xml", g["title"])
    write_page(data)
    print(f"items: {len(items)}, with mentions: {sum(1 for i in items if i['mentions'])}")
    for s in status:
        print(" ", s)


def write_feed(items, updated, fname="feed.xml", title="VinFeed"):
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<rss version="2.0"><channel><title>' + escape(title) + '</title><link>.</link>'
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
    (DOCS / fname).write_text("\n".join(parts), encoding="utf-8")


def write_page(data):
    tpl = (ROOT / "template.html").read_text(encoding="utf-8")
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    (DOCS / "index.html").write_text(tpl.replace("__DATA__", blob), encoding="utf-8")


if __name__ == "__main__":
    main()
    sys.stdout.flush(); sys.stderr.flush()
    os._exit(0)  # не чекаємо «завислі» потоки
