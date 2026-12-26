"""Opt-in publisher feeds for quote-sources. No X requests or caller credentials.

Feed paths are fixed. An HTML listing is *not* evidence. Follow only recognized
same-site article paths, require a matching article page and keep the URL and
short title, never the page body. Missing publication dates stay missing.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
import json
import re
from time import monotonic
from urllib.parse import urljoin, urlsplit

import publisher_readers as readers


@dataclass(frozen=True)
class Publisher:
    name: str
    url: str
    group: str
    grade: str
    article_path: str = ""

    @property
    def kind(self):
        if self.name == readers.CHANGELOG:
            return "publisher_changelog"
        if self.article_path:
            return "verified_index"
        if self.url.endswith("/releases.atom"):
            return "release_feed"
        return "rss_atom"


FIRST = "ai_first"
TOOLS = "ai_creators"
CN = "industry_data_cn"
VENDOR = "vendor"
AUTHOR = "independent"
MEDIA = "repost"

# Preserve exact names when upgrading a link-only source. A company product
# blog must never be presented as the personal feed of its CEO.
PUBLISHERS = (
    Publisher("Artificial Analysis", "https://artificialanalysis.ai/articles", TOOLS, AUTHOR,
              r"/articles/[A-Za-z0-9_-]+/?"),
    Publisher("Google Antigravity", "https://antigravity.google/docs/changelog/", FIRST, VENDOR),
    Publisher("Dario Amodei", "https://darioamodei.com/", FIRST, AUTHOR,
              r"/(?:post|essay)/[A-Za-z0-9_-]+/?"),
    Publisher("Luma AI", "https://lumalabs.ai/news", TOOLS, VENDOR, r"/news/[A-Za-z0-9_-]+/?"),
    Publisher("Anthropic", "https://www.anthropic.com/news", FIRST, VENDOR,
              r"/(?:news/[a-z0-9-]+|claude-[a-z0-9-]+)/?"),
    Publisher("Anthropic Research", "https://www.anthropic.com/research", FIRST,
              VENDOR, r"/research/[a-z0-9-]+/?"),
    Publisher("Anthropic Engineering", "https://www.anthropic.com/engineering",
              FIRST, VENDOR, r"/(?:engineering|research)/[a-z0-9-]+/?"),
    Publisher("晚点 LatePost", "https://www.latepost.com/", CN, MEDIA,
              r"/news/dj_detail\?id=[0-9]+"),
    Publisher("机器之心", "https://www.jiqizhixin.com/articles", CN, MEDIA,
              r"/articles/[a-zA-Z0-9_-]+/?"),
    Publisher("36氪", "https://36kr.com/feed", CN, MEDIA),
    Publisher("虎嗅", "https://www.huxiu.com/rss/0.xml", CN, MEDIA),
    Publisher("极客公园", "https://www.geekpark.net/rss", CN, MEDIA),
    Publisher("Sam Altman", "https://blog.samaltman.com/posts.atom", FIRST, AUTHOR),
    Publisher("Gary Marcus", "https://garymarcus.substack.com/feed", FIRST, AUTHOR),
    Publisher("AI News | TestingCatalog", "https://www.testingcatalog.com/rss/", TOOLS, MEDIA),
    Publisher("宝玉", "https://s.baoyu.io/feed.xml", TOOLS, MEDIA),
    Publisher("Ben Thompson", "https://stratechery.com/feed/", CN, AUTHOR),
    Publisher("Google AI", "https://blog.google/technology/ai/rss/", FIRST, VENDOR),
    Publisher("NVIDIA Blog", "https://blogs.nvidia.com/feed/", FIRST, VENDOR),
    Publisher("NVIDIA Developer", "https://developer.nvidia.com/blog/feed/", FIRST, VENDOR),
    Publisher("AWS ML", "https://aws.amazon.com/blogs/machine-learning/feed/", FIRST, VENDOR),
    Publisher("Claude Code", "https://github.com/anthropics/claude-code/releases.atom", TOOLS, VENDOR),
    Publisher("OpenAI Codex", "https://github.com/openai/codex/releases.atom", TOOLS, VENDOR),
    Publisher("Ollama", "https://github.com/ollama/ollama/releases.atom", TOOLS, VENDOR),
    Publisher("ComfyUI", "https://github.com/Comfy-Org/ComfyUI/releases.atom", TOOLS, VENDOR),
    Publisher("ComfyUI Blog", "https://blog.comfy.org/feed", TOOLS, VENDOR),
    Publisher("Latent Space", "https://www.latent.space/feed", TOOLS, AUTHOR),
    Publisher("Nathan Lambert", "https://www.interconnects.ai/feed", TOOLS, AUTHOR),
)

CODEX_LATEST = "https://api.github.com/repos/openai/codex/releases/latest"
TIME_BUDGET = 24
MAX_ARTICLES = 3
MAX_BYTES = 4 * 1024 * 1024


class _Page(HTMLParser):
    def __init__(self, body):
        super().__init__()
        self.links, self.titles, self.paragraphs = [], [], []
        self.meta = {}
        self.section = ""
        self.canonical = ""
        self.dated = ""
        self.feed(body.decode("utf-8", "replace"))
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])
        elif tag == "link" and a.get("rel") == "canonical":
            self.canonical = a.get("href", "")
        elif tag == "meta" and a.get("content"):
            self.meta[a.get("property") or a.get("name")] = a["content"]
        elif tag == "time" and a.get("itemprop") == "datePublished":
            self.dated = a.get("datetime")
        elif tag in ("title", "h1", "p"):
            self.section = tag

    def handle_endtag(self, tag):
        if tag == self.section:
            self.section = ""

    def handle_data(self, data):
        if self.section == "p":
            self.paragraphs.append(data.strip())
        elif self.section in ("title", "h1"):
            self.titles.append(data.strip())


def _valid(spec, url):
    """Reject accidental syndication links, index pages and cross-host URLs."""
    if not isinstance(url, str) or len(url) > 1600 or re.search(r"[\x00-\x20<>\\]", url):
        return False
    if spec.name == readers.CHANGELOG:
        return url == spec.url
    source = urlsplit(spec.url)
    try:
        target = urlsplit(url)
    except ValueError:
        return False
    hosts = {source.netloc, source.netloc.removeprefix("www.")}
    if spec.name == "宝玉":
        hosts.add("baoyu.io")
    if spec.name == "36氪":
        hosts.add("www.36kr.com")
    if (target.scheme not in ("https", "http") or target.netloc not in hosts or
            not target.path.strip("/") or target.path.rstrip("/") == source.path.rstrip("/") or
            re.search(r"(?:^|&)(?:sig|key|token|auth|signature|access_token|session)=", target.query, re.I)):
        return False
    if spec.kind == "release_feed":
        prefix = source.path.removesuffix(".atom") + "/tag/"
        return target.path.startswith(prefix) and len(target.path) > len(prefix)
    if spec.article_path:
        path = target.path + ("?" + target.query if target.query else "")
        return (target.scheme == "https" and target.netloc == source.netloc and
                re.fullmatch(spec.article_path, path) is not None and
                target.path.rstrip("/") not in {"/news/announcements", "/news/policy",
                                                "/news/science", "/news/features"})
    return True


def _check_article(spec, url, body):
    if spec.name == "Luma AI" and body.lstrip().startswith(b"---"):
        return readers.markdown_article(url, body.decode("utf-8", "replace"))
    page = _Page(body)
    canonical = page.canonical or page.meta.get("og:url")
    if canonical and urljoin(url, canonical).rstrip("/") != url.rstrip("/"):
        return None
    title = (page.meta.get("og:title") or next((v for v in page.titles if v), "")).strip()
    if len(title) < 5 or len("".join(page.paragraphs)) < 140:
        return None
    if re.search(r"not found|captcha|just a moment|access denied|安全检测|页面不存在|验证访问", title, re.I):
        return None
    date = page.meta.get("article:published_time") or page.meta.get("datePublished") or page.dated or ""
    if spec.name in readers.SPECIAL:
        result = dict(url=url, title=title[:220], published="", article_verified=True,
                      discovery="publisher_article")
        return readers.annotate_article(result, body.decode("utf-8", "replace"), date)
    try:
        if not datetime.fromisoformat(date.replace("Z", "+00:00")).tzinfo:
            date = ""
    except ValueError:
        date = ""
    return dict(url=url, title=title[:220], published=date, article_verified=True,
                discovery="publisher_article")


def _codex_release(request):
    # A busy alpha channel can fill the entire Atom page. Query GitHub's
    # stable release endpoint only after a successful Atom response.
    data = json.loads(request(CODEX_LATEST))
    if not isinstance(data, dict) or data.get("draft") is not False or data.get("prerelease") is not False:
        return []
    tag, url, date = data.get("tag_name"), data.get("html_url"), data.get("published_at")
    if (not isinstance(tag, str) or not re.fullmatch(r"(?:rust-)?v?[0-9]+(?:\.[0-9]+){1,3}", tag)
            or url != "https://github.com/openai/codex/releases/tag/" + tag
            or not isinstance(date, str)):
        return []
    try:
        if not datetime.fromisoformat(date.replace("Z", "+00:00")).tzinfo:
            return []
    except ValueError:
        return []
    return [dict(title="OpenAI Codex " + tag, url=url, published=date,
                 discovery="github_latest_release", release_api=CODEX_LATEST)]


def _read(spec, request, parse_feed):
    body = request(spec.url)
    if spec.name == readers.CHANGELOG:
        return readers.app_update(spec.url, body.decode("utf-8", "replace"))
    if (spec.name == "36氪" and not re.search(rb"<(?:rss|feed)\b", body[:2048], re.I)
            and ("安全检测".encode() in body or b"captcha" in body[:2048].lower())):
        raise OSError("access_challenge")
    if spec.kind != "verified_index":
        entries = parse_feed(body, limit=24)
        result = []
        # Pre-release builds must not push stable product launches out.
        for item in entries:
            if not _valid(spec, item.get("url", "")) or not item.get("title"):
                continue
            if spec.kind == "release_feed":
                tag = item["url"].rsplit("/", 1)[-1]
                if re.search(r"alpha|beta|nightly|preview|(?:^|[-.])rc\d*", tag, re.I):
                    continue
                item = dict(item, title=(spec.name + " " + item["title"])[:220],
                            published="")  # Atom updated is not release time.
            result.append(item)
        if not result and spec.name == "OpenAI Codex" and re.search(rb"<feed\b", body):
            return _codex_release(request)
        return result
    links = []
    if spec.name == "Luma AI" and body.lstrip().startswith(b"---"):
        hrefs = readers.markdown_links(body.decode("utf-8", "replace"))
    else:
        hrefs = _Page(body).links
    if spec.name == "Dario Amodei":
        hrefs.sort(key=lambda h: "/post/" not in h)
    for href in hrefs:
        try:
            url = urljoin(spec.url, href).split("#", 1)[0]
        except ValueError:
            continue
        if _valid(spec, url) and url not in links:
            links.append(url)
            if len(links) == MAX_ARTICLES:
                break
    result = []
    for url in links:
        try:
            article = _check_article(spec, url, request(url))
        except OSError as exc:
            if str(exc) in ("http_401", "http_403", "http_429", "budget"):
                if not result:
                    raise
                break
            continue
        if article:
            result.append(article)
    return result


def extend(sources, now_iso, fetch, parse_feed, prior, merge_items=None):
    """Refresh fixed public sources in parallel, with per-source fallback."""
    if merge_items is None:
        from snapshot import _qs_merge_items as merge_items
    deadline = monotonic() + TIME_BUDGET
    prior = prior or {}
    history = {r["name"]: r for r in prior.get("sources", []) if isinstance(r, dict) and r.get("name")}
    output = list(sources)
    by_name = {r["name"]: i for i, r in enumerate(output)}
    pending = []
    for spec in PUBLISHERS:
        if spec.name not in by_name:
            by_name[spec.name] = len(output)
            output.append(dict(name=spec.name, group=spec.group, handle="", x_url="",
                               note="公开发布记录" if spec.kind == "release_feed" else "公开补充源",
                               status="link_only"))
        row = output[by_name[spec.name]]
        if row["group"] == spec.group and row["status"] == "link_only":
            pending.append((spec, row))

    def request(url):
        left = deadline - monotonic()
        if left < 0.5:
            raise OSError("budget")
        status, body = fetch(url, timeout=min(5, left))
        if status != 200:
            raise OSError("http_" + str(status) if isinstance(status, int) else "network")
        if not body or len(body) > MAX_BYTES:
            raise OSError("empty_or_large")
        return body

    def refresh(pair):
        spec, row = pair
        old = history.get(spec.name, {})
        problem = None
        try:
            entries = _read(spec, request, parse_feed)
            if not entries:
                problem = "no_verified_articles"
        except OSError as exc:
            entries = []
            problem = str(exc) if re.fullmatch("http_[0-9]{3}|budget|network|empty_or_large|access_challenge", str(exc)) else "network"
        except Exception:
            entries, problem = [], "parse_failed"
        old_items = [x for x in old.get("items", []) if isinstance(x, dict)
                     and _valid(spec, x.get("url", ""))
                     and (spec.kind not in ("publisher_changelog", "verified_index") or x.get("article_verified") is True)]
        values = merge_items(entries, old_items, now_iso, limit=5,
                             legacy_seen_at=prior.get("fetched_at"))
        status = "ok" if entries else "stale" if values else "unavailable"
        result = dict(row, feed=spec.url, source_kind=spec.kind, grade=spec.grade,
                      status=status, items=values, item_count=len(values), checked_at=now_iso,
                      last_success_at=now_iso if entries else old.get("last_success_at"))
        if problem:
            result["fetch_error"] = problem
        else:
            result.pop("fetch_error", None)
        return result

    with ThreadPoolExecutor(max_workers=6) as pool:
        for result in pool.map(refresh, pending):
            output[by_name[result["name"]]] = result
    return output
