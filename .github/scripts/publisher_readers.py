"""Read public author, analysis and product pages with date precision preserved."""
from datetime import datetime
from html import escape
from html.parser import HTMLParser
import json
import re


SPECIAL = {"Dario Amodei", "Luma AI", "Artificial Analysis"}
CHANGELOG = "Google Antigravity"
_MONTH = (r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?"
          r"|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)")
_DATES = re.compile(r"\b(?:" + _MONTH + r"(?: \d{1,2},?)? 20\d\d|20\d\d-\d\d-\d\d)\b", re.I)
_VERSION = re.compile(r"v\d{1,3}(?:\.\d{1,6}){2,3}", re.I)


def _calendar(value):
    """Partial dates are for display only. Never add a time or UTC offset."""
    for fmt in ("%B %d %Y", "%b %d %Y", "%Y-%m-%d", "%B %Y", "%b %Y"):
        try:
            day = datetime.strptime(value.replace(",", ""), fmt)
            return day.strftime("%Y-%m" if fmt in ("%B %Y", "%b %Y") else "%Y-%m-%d")
        except ValueError:
            continue
    return ""


class Visible(HTMLParser):
    def __init__(self, body):
        super().__init__()
        self.text, self.headers, self.skip, self.active = [], [], 0, ""
        self.published, self.ld = "", ""
        self.feed(body)
        self.close()

    def handle_starttag(self, tag, attrs):
        att = dict(attrs)
        if tag in ("style", "script", "noscript", "svg", "nav", "footer"):
            self.skip += 1
            if tag == "script" and att.get("type") == "application/ld+json":
                self.ld = "json"
        if not self.skip and tag in ("h1", "h2", "h3"):
            self.active = tag
            self.headers.append([tag, "", len(self.text)])

    def handle_endtag(self, tag):
        if tag in ("style", "script", "noscript", "svg", "nav", "footer"):
            self.skip = max(0, self.skip - 1)
            if tag == "script":
                self.ld = ""
        if tag == self.active:
            self.active = ""

    def handle_data(self, value):
        if self.ld and len(value) < 100000:
            try:
                node = json.loads(value)
                if isinstance(node, dict) and node.get("@type") in ("Article", "BlogPosting", "NewsArticle"):
                    date = node.get("datePublished")
                    if isinstance(date, str):
                        self.published = date
            except (ValueError, RecursionError):
                pass
        value = " ".join(value.split())
        if self.skip or not value:
            return
        self.text.append(value)
        if self.active:
            self.headers[-1][1] += value


def _dated(item, line, iso=""):
    if iso:
        try:
            stamp = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        except ValueError:
            pass
        else:
            if stamp.tzinfo:
                item["published"] = iso
            item["display_date"] = stamp.date().isoformat()
            return
    hit = _DATES.search(line)
    if hit and (date := _calendar(hit.group())):
        item["display_date"] = date


def _signals(item, text):
    from page_signals import extract
    signals = extract(text, item["url"])
    if signals:
        item["rss_signals"] = dict(signals, index_origin="publisher")
    return item


def annotate_article(item, raw, date):
    page = Visible(raw)
    h1 = next((i for tag, _, i in page.headers if tag == "h1"), None)
    byline = ""
    if h1 is not None:
        # Either above or directly below the title. Never use a later date
        # mentioned in article prose as the publication day.
        for i in (h1 - 1, h1 + 1, h1 + 2):
            if 0 <= i < len(page.text):
                candidate = page.text[i]
                if _DATES.fullmatch(candidate) or re.fullmatch(r"By .{1,70} · .{4,30}", candidate):
                    byline = candidate
                    break
    _dated(item, byline, date or page.published)
    return _signals(item, raw)


def markdown_links(raw):
    return re.findall(r"^###\s+\[.*?\]\((https://lumalabs\.ai/news/[A-Za-z0-9_-]+/?)\)", raw, re.M)


def markdown_article(url, raw):
    canonical = re.search(r'^canonical:\s*["\x27]?([^"\x27\s]+)', raw[:2048], re.M)
    headline = re.search(r"^# (.{5,280})$", raw, re.M)
    if not canonical or canonical.group(1).rstrip("/") != url.rstrip("/") or not headline:
        return None
    pieces = [s.strip() for s in raw[headline.end():].splitlines() if s.strip()]
    if not pieces or len(" ".join(pieces)) < 140:
        return None
    item = dict(url=url, title=headline.group(1)[:220], published="", article_verified=True,
                discovery="publisher_article")
    if re.fullmatch(r"_By .{1,90} · .{4,30}_", pieces[0]):
        _dated(item, pieces.pop(0).strip("_"))
    paragraphs = [f"<p>{escape(s)}</p>" for s in pieces[:8] if not s.startswith(("#", "-", "!", "["))]
    return _signals(item, "".join(paragraphs))


def app_update(url, raw):
    """One changelog URL covers many products. Keep only the newest App note."""
    page = Visible(raw)
    active = False
    for idx, (tag, line, start) in enumerate(page.headers[:-1]):
        if tag == "h2":
            active = line.strip().casefold() == "antigravity app"
        if not active or tag != "h3":
            continue
        version = _VERSION.fullmatch(line.strip().removesuffix("Latest").strip())
        if not version:
            continue
        nt, title, end = page.headers[idx + 1]
        if nt != "h3" or _VERSION.fullmatch(title.strip()) or len(title.strip()) < 5:
            return []
        hit = _DATES.search(" ".join(page.text[start:end]))
        if not hit or not (day := _calendar(hit.group())) or len(day) != 10:
            return []
        item = dict(url=url, title=f"{version.group()} Google Antigravity App · {title.strip()}"[:220],
                    published="", display_date=day, article_verified=True,
                    discovery="publisher_changelog", release_version=version.group())
        stop = page.headers[idx+2][2] if idx+2 < len(page.headers) else len(page.text)
        detail = next((t for t in page.text[end + 1:stop] if len(t) >= 30), "")
        return [_signals(item, f"<p>{escape(detail)}</p>")]
    return []
