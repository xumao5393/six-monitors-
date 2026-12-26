"""Public, bounded time-sensitive technology sources and evidence trails."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
import json
import re
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from page_signals import _public_link, extract

ENDPOINTS = {
    "ITHome": "https://www.ithome.com/rss/",
    "Techmeme": "https://www.techmeme.com/feed.xml",
    "HN": "https://hn.algolia.com/api/v1/search_by_date?tags=story&numericFilters=points%3E%3D5&hitsPerPage=100",
    "OpenAI": "https://status.openai.com/api/v2/incidents.json",
    "Claude": "https://status.claude.com/api/v2/incidents.json",
}
TECH = re.compile(
    r"(?<![a-z0-9])(?:AI|GPT|anthropic|gemini|openai|deepseek|vllm|claude|chatgpt|"
    r"llms?|machine learning|generative|inference|nvidia|gpu|copilot|AI agents?|"
    r"coding agents?|spacex|meta|apple|github|robotics|codex|qwen|llama|waymo|"
    r"antigravity|tesla|open source|deepmind|robot|chips?)(?![a-z0-9])|"
    r"算力|大模型|芯片|显卡|深度求索|开源|人工智能|千问|智能体|英伟达|机器人|自动驾驶|"
    r"空间计算|智谱|苹果公司|马斯克|半导体|推理模型|混元|字节跳动|谷歌|快手可灵", re.I)
SKIP = re.compile(r"(?i)优惠券|预售价|京东|淘[宝口]|领券|大促|补贴价|限时抢|coupon|sponsored|deal of the day")


def date(value):
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return None
    return dt.astimezone(timezone.utc) if dt and dt.tzinfo else None


def stamp(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def recent(when, now, hours):
    return when and timedelta(0) <= now - when <= timedelta(hours=hours)


def direct(raw):
    if not isinstance(raw, str) or not raw.startswith("https://"):
        return None
    addr = _public_link("https://example.org/", raw)
    if not addr:
        return None
    u = urlsplit(addr)
    host = u.hostname.lower()
    if (not u.path.strip("/") or host in ("news.google.com", "t.co", "bit.ly", "tinyurl.com",
            "trends.google.com", "s.weibo.com", "www.google.com", "www.baidu.com") or
            re.search(r"/(?:search|trending|results)(?:/|$)", u.path, re.I)):
        return None
    return addr


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            link = direct(dict(attrs).get("href"))
            if link:
                self.links.append(link)


def _rss(name, body, now):
    root = ET.fromstring(body)
    if not root.findall(".//item"):
        raise ValueError("no items")
    rows = []
    for item in root.findall(".//item")[:70]:
        title = " ".join(unescape(item.findtext("title") or "").split())[:220]
        if not TECH.search(title) or SKIP.search(title):
            continue
        dt = date(item.findtext("pubDate"))
        if not recent(dt, now, 18):
            continue
        url = direct((item.findtext("link") or "").strip())
        desc = (item.findtext("description") or "")[:24000]
        if name == "ITHome":
            if not url or not re.fullmatch(r"https://(?:www\.)?ithome\.com/0/\d+/\d+\.htm",url):
                continue
            item = dict(title=title, url=url, published=stamp(dt), kind="reported", grade="repost",
                        publisher="IT之家", rss_signals=extract(desc, url))
        else:
            # Techmeme's first external article anchor identifies its attributed
            # report. Later anchors can discuss different stories.
            links = _Links()
            links.feed(desc)
            ref = next((v for v in links.links if not urlsplit(v).hostname.endswith("techmeme.com")), None)
            if not ref or not url or urlsplit(url).hostname not in ("techmeme.com","www.techmeme.com"):
                continue
            item = dict(title=title, url=ref, listed_at=stamp(dt), index_url=url,
                        kind="listed", grade="repost", publisher="Techmeme")
        rows.append(item)
    return rows[:10]


def discussion(row):
    oid = str(row.get("objectID") or "")
    if not re.fullmatch("[1-9][0-9]{3,11}", oid):
        return {}
    ref = dict(kind="discussion", url="https://news.ycombinator.com/item?id="+oid)
    listed = date(row.get("created_at"))
    if listed:
        ref["submitted_at"] = stamp(listed)
    for key in ("points", "num_comments"):
        if type(row.get(key)) is int and row[key] >= 0:
            ref[key] = row[key]
    return ref


def _hn(body, now):
    doc = json.loads(body)
    if not isinstance(doc.get("hits"), list):
        raise ValueError("no hits")
    rows = []
    for r in doc["hits"][:100]:
        title = " ".join((r.get("title") or "").split())[:220]
        dt = date(r.get("created_at"))
        if (not recent(dt, now, 8) or not TECH.search(title) or SKIP.search(title)
                or type(r.get("points")) is not int or r["points"] < 5):
            continue
        ref = discussion(r)
        if not ref:
            continue
        url = direct(r.get("url")) or ref["url"]
        rows.append(dict(title=title, url=url, listed_at=stamp(dt), kind="discussion",
                         grade="repost", publisher="Hacker News", discussion=ref))
    return rows[:10]


def _incidents(name, body, now):
    doc = json.loads(body)
    origin = "https://" + urlsplit(ENDPOINTS[name]).hostname
    if not isinstance(doc.get("incidents"), list) or (doc.get("page") or {}).get("url","").rstrip("/") != origin:
        raise ValueError("wrong service")
    rows = []
    for r in doc["incidents"][:15]:
        created, updated = date(r.get("created_at")), date(r.get("updated_at"))
        uid = str(r.get("id") or "")
        title = " ".join((r.get("name") or "").split())[:175]
        status = r.get("status")
        if (not re.fullmatch(r"[a-zA-Z0-9]{8,36}", uid) or not title or not created
                or not recent(updated, now, 48) or created > updated or status not in
                ("investigating","identified","monitoring","resolved","postmortem")):
            continue
        event = dict(status=status, updated_at=stamp(updated))
        ended = date(r.get("resolved_at"))
        if status in ("resolved","postmortem") and ended and created <= ended <= now:
            event["resolved_at"] = stamp(ended)
        rows.append(dict(title=f"{name} [{status}] {title}", url=origin+"/incidents/"+uid,
                         published=stamp(created), kind="official_status", grade="vendor",
                         publisher=name+" Status", incident=event))
    return rows[:3]


def collect(now_iso, get):
    """Only fixed endpoints are requested. Empty and unavailable are distinct."""
    now = date(now_iso)
    def one(name):
        code = None
        try:
            code, raw = get(ENDPOINTS[name])
            if code != 200 or not raw or len(raw) > 4000000:
                return name, dict(http=code, ok=False, count=0), []
            if name in ("ITHome", "Techmeme"):
                rows = _rss(name, raw, now)
            elif name == "HN":
                rows = _hn(raw, now)
            else:
                rows = _incidents(name, raw, now)
            return name, dict(http=code, ok=True, count=len(rows)), rows
        except Exception:
            return name, dict(http=code, ok=False, count=0, error="read_or_parse"), []
    signals, sources = [], {}
    with ThreadPoolExecutor(max_workers=5) as pool:
        for name, st, rows in pool.map(one, ENDPOINTS):
            sources[name] = st
            signals.extend(rows)
    ok = any(v["ok"] for v in sources.values())
    return dict(schema_version=1, ok=ok, checked_at=now_iso, fetched_at=now_iso if ok else None,
                sources=sources, items=signals, note="listed_at 是进入索引或提交讨论的时间，不能当作原文发布。服务状态以厂商详情页为准。")


def related_news(node):
    refs = []
    for block in node:
        if block.tag.rsplit("}",1)[-1] != "news_item":
            continue
        fields = {v.tag.rsplit("}",1)[-1]:(v.text or "").strip() for v in block}
        url = direct(fields.get("news_item_url"))
        if not url or url in {r["url"] for r in refs} or not fields.get("news_item_title"):
            continue
        refs.append(dict(kind="related_coverage",url=url,title=fields["news_item_title"][:220],
                         publisher=fields.get("news_item_source","")[:90]))
        if len(refs) == 3:
            break
    return refs


def match_reports(quotes, fresh, now_iso):
    """Join an exact long headline and publisher host to a unique recent article."""
    now = date(now_iso)
    index = {}

    def key(title, link):
        try:
            host = (urlsplit(link).hostname or "").lower().removeprefix("www.")
        except ValueError:
            return None
        title = " ".join(unescape(title).split()).casefold()
        if len(title) < 12 or len(set(title)) < 7 or not host:
            return None
        return host, title

    def consider(item):
        url = direct(item.get("url"))
        if not url or not recent(date(item.get("published")), now, 96):
            return
        k = key(item.get("title", ""), url)
        if k:
            index.setdefault(k, set()).add(url)

    if quotes.get("checked_at") == now_iso:
        for source in quotes.get("sources", []):
            if source.get("group") != "media_caution" and source.get("status") == "ok":
                for item in source.get("items", []):
                    if item.get("last_seen_at") == now_iso and not item.get("time_anomaly"):
                        consider(item)
    if fresh.get("checked_at") == now_iso:
        for item in fresh.get("items", []):
            if item.get("kind") == "reported":
                consider(item)

    def lookup(item):
        headline = item.get("title") or ""
        if item.get("publisher"):
            headline = headline.removesuffix(" - " + item["publisher"])
        results = index.get(key(headline, item.get("publisher_url") or "")) or ()
        if len(results) == 1:
            return dict(url=next(iter(results)), kind="exact_headline_and_host", title=headline)
        return None
    return lookup
