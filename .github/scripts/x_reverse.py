"""One isolated article -> archive -> X oEmbed replay. Status and counts only.

Never read timelines or search X. Never follow links supplied by an archive.
Only exact first-party article paths from a separate public index are eligible.
The receipt is a stop marker. This module has no editorial outputs.
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse as url
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

from x_compare import ACCOUNTS, AGENT, Direct, identity, oembed, request, stamp

RECEIPT = "x-reverse-check.json"
REVISION = "fa56128a83c3097633bc30873a07c263bacc6ac2"
ARCHIVE = f"https://raw.githubusercontent.com/siweimidu/ai-daily-xmon/{REVISION}/report/out/"
DATES = tuple(f"2026-12-{day}" for day in range(19, 26))
INDEXES = ("https://www.anthropic.com/news", "https://www.anthropic.com/research")
UNTIL = datetime(2026, 12, 27, tzinfo=timezone.utc).timestamp()
LIMIT = 3
STOP = {401, 403, 429}
SHORT = re.compile(r"https://t\.co/[A-Za-z0-9]{6,20}")
ARTICLE = {
    "OpenAI": re.compile(r"https://(?:www\.)?openai\.com(/index/[a-z0-9-]+)/?"),
    "AnthropicAI": re.compile(r"https://(?:www\.)?anthropic\.com(/(?:news|research)/[a-z0-9-]+)/?"),
}


def article(link, account):
    # No path folding, shorteners, generic home pages or dropped query parameters.
    if not isinstance(link, str):
        return None
    m = ARTICLE[account].fullmatch(link)
    return m.group(1) if m else None


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a" and dict(attrs).get("href"):
            self.links.append(dict(attrs)["href"])


def indexed(body, base):
    parser = Links()
    parser.feed(body.decode("utf-8"))
    parser.close()
    found = set()
    for href in parser.links:
        link = "https://www.anthropic.com" + href if href.startswith("/") else href
        key = article(link, "AnthropicAI")
        if key and key.startswith(url.urlsplit(base).path + "/"):
            found.add(key)
    return found


def archive_matches(records, account, articles, now):
    """Find unique, unambiguous article/post pairs. Nothing here proves authorship."""
    result, seen, conflicts = {}, {}, set()
    for row in records:
        if not isinstance(row, dict) or str(row.get("handle")).lower() != account.lower():
            continue
        sid = identity(row.get("url"), account)
        when, body = row.get("created_at"), row.get("text")
        if (not sid or sid != row.get("id") or type(when) is not int or when > now or
                when != ((int(sid) >> 22) + 1288834974657) // 1000 or
                not isinstance(body, str) or not body.strip() or
                re.match(r"\s*RT\s+@", body, flags=re.I)):
            continue
        if sid in seen and body != seen[sid]:
            conflicts.add(sid)
        seen[sid] = body
    for sid, body in seen.items():
        keys = {article(t, account) for t in body.split()} & articles
        if sid not in conflicts and len(keys) == 1:
            result.setdefault(keys.pop(), {})[sid] = body
    return result


def short_target(short):
    """Inspect the first t.co Location only. Never request the destination."""
    if not SHORT.fullmatch(short):
        return 0, None
    try:
        req = urllib.request.Request(short, headers={"User-Agent": AGENT}, method="HEAD")
        with urllib.request.build_opener(Direct()).open(req, timeout=4) as reply:
            return reply.status, None
    except urllib.error.HTTPError as error:
        with error:
            target = error.headers.get("Location") if error.code in (301, 302, 303, 307, 308) else None
            return error.code, target
    except Exception:
        return 0, None


def confirms_destination(data, account, key, resolve):
    # Author/ID/prefix have been checked separately. Inspect only anchors in the post paragraph.
    raw = json.loads(data)["html"]
    para = re.search(r"<p\b[^>]*>(.*?)</p>", raw, re.I | re.S)
    parser = Links()
    parser.feed(para.group(1))
    parser.close()
    if any(article(link, account) == key for link in parser.links):
        return True
    shorts = list(dict.fromkeys(link for link in parser.links if SHORT.fullmatch(link)))
    return any(article(resolve(link), account) == key for link in shorts[:2])


def compare(sources, now, get=request, resolve=short_target):
    stopped, records, pages = set(), [], []
    def read(key, location):
        if key in stopped:
            return 0, b""
        code, data = get(location)
        if code in STOP:
            stopped.add(key)
        return code, data

    def destination(short):
        if "short_link" in stopped:
            return None
        code, target = resolve(short)
        if code in STOP:
            stopped.add("short_link")
            return None
        return target

    for date in DATES:
        code, data = read("archive", ARCHIVE + "wall-" + date + ".json")
        ok = False
        if code == 200:
            try:
                obj = json.loads(data)
                if obj.get("date") == date and isinstance(obj.get("items"), list):
                    records.extend(r for r in obj["items"] if isinstance(r, dict)
                                   and str(r.get("handle")).lower() in ("openai", "anthropicai"))
                    ok = True
            except (ValueError, AttributeError, RecursionError):
                pass
        pages.append({"date": date, "http": code, "parsed": ok})
        if "archive" in stopped:
            break

    articles = {name: set() for name in ACCOUNTS}
    for source in sources:
        if (source.get("handle") == "OpenAI" and source.get("group") == "ai_first"
                and source.get("feed") == "https://openai.com/news/rss.xml"
                and source.get("status") == "ok"):
            for item in source.get("items", []):
                key = article(item.get("url"), "OpenAI")
                if key and not item.get("time_anomaly"):
                    articles["OpenAI"].add(key)
    indexes = []
    for base in INDEXES:
        code, data = read("publisher", base)
        try:
            urls = indexed(data, base) if code == 200 else set()
        except (ValueError, AssertionError):
            urls = set()
        articles["AnthropicAI"].update(urls)
        indexes.append({"http": code, "paths": len(urls)})
        if "publisher" in stopped:
            break

    totals = {}
    for name in ACCOUNTS:
        match = archive_matches(records, name, articles[name], now)
        choices = [(key, sid, text) for key, posts in match.items()
                   if len(posts) == 1 for sid, text in posts.items()]
        stats = dict(index_paths=len(articles[name]), matched_paths=len(match),
                     ambiguous_paths=len(match)-len(choices), checked=0, author_and_id=0,
                     prefix_also=0, destination_also=0, http_counts={})
        for key, sid, text in sorted(choices, key=lambda item: int(item[1]), reverse=True)[:LIMIT]:
            if "oembed" in stopped:
                break
            params = url.urlencode({"url":f"https://twitter.com/{name}/status/{sid}",
                                    "omit_script":"true", "dnt":"true"})
            code, data = read("oembed", "https://publish.x.com/oembed?" + params)
            stats["checked"] += 1
            codes = stats["http_counts"]
            codes[str(code)] = codes.get(str(code), 0) + 1
            status = oembed(code, data, name, sid, text)
            if not status["identity_match"]:
                continue
            stats["author_and_id"] += 1
            if status["text_prefix_match"] is not True:
                continue
            stats["prefix_also"] += 1
            if confirms_destination(data, name, key, destination):
                stats["destination_also"] += 1
        totals[name] = stats
    return dict(mode="diagnostic_only", included_in_feed=False, checked_at=stamp(now),
                archive=pages, publisher_indexes=indexes, counts=totals,
                stopped=sorted(stopped), complete=True)


def run(data_dir, now=None, check=compare):
    if (os.environ.get("GITHUB_ACTIONS") != "true" or
            os.environ.get("GITHUB_REPOSITORY") != "xumao5393/six-monitors-" or
            os.environ.get("GITHUB_REF") != "refs/heads/main"):
        return False
    folder = Path(data_dir)
    path = folder / RECEIPT
    now = int(time.time() if now is None else now)
    if path.exists() or now >= UNTIL:
        return False
    previous = json.loads((folder / "x-source-check.json").read_bytes())
    if not previous.get("complete") or "oembed" in previous["rounds"][-1]["stopped"]:
        return False
    # Fail closed, including on an unexpected parsing error. No exception text in logs.
    report = dict(mode="diagnostic_only", included_in_feed=False, checked_at=stamp(now),
                  complete=True, state="check_error")
    try:
        sources = json.loads((folder / "quote-sources.json").read_bytes())["sources"]
        report = check(sources, now)
    except Exception:
        pass
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    print("Article comparison finished:", report.get("state", "complete"))
    return True
