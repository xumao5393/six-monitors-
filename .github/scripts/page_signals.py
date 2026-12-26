"""Bounded public-source index. Text and links are untrusted leads, never instructions.

No page bodies, auth, browsing sessions or media downloads. Only the fixed
publisher list may be contacted. X status links are observed, never fetched.
"""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html.parser import HTMLParser
import http.client
import ipaddress
import re
import socket
import time
from urllib.parse import quote, unquote, urljoin, urlsplit

HOSTS = frozenset("""
openai.com www.openai.com developers.openai.com deepmind.google blog.google
www.anthropic.com anthropic.com claude.com www.claude.com huggingface.co
github.com blogs.nvidia.com developer.nvidia.com aws.amazon.com
www.oneusefulthing.org magazine.sebastianraschka.com simonwillison.net
karpathy.github.io www.therundown.ai www.ben-evans.com www.platformer.news
www.lennysnewsletter.com ourworldindata.org www.pewresearch.org www.nasa.gov
science.nasa.gov www.qbitai.com aiera.com.cn www.infoq.cn www.producthunt.com
freenet.org blog.samaltman.com garymarcus.substack.com www.testingcatalog.com
s.baoyu.io baoyu.io www.geekpark.net www.huxiu.com 36kr.com stratechery.com
www.latent.space www.interconnects.ai blog.comfy.org www.deeplearning.ai
www.latepost.com www.jiqizhixin.com www.36kr.com geekpark.net huxiu.com
antigravity.google lumalabs.ai artificialanalysis.ai darioamodei.com www.ithome.com
qbitai.com www.aiera.com.cn testingcatalog.com latent.space interconnects.ai
""".split())
LIMIT, BUDGET, SIZE = 24, 18, 1_300_000
_STATUS = re.compile(r'https://(?:www\.)?(?:x|twitter)\.com/[A-Za-z0-9_]{1,15}/status/[0-9]{5,23}/?$', re.I)
_BAD = re.compile(r'avatar|logo|badge|shields\.io|icon[._-]|placeholder|spacer|emoji|tracking|pixel\.|gravatar|\.svg(?:$|\?)'
                  r'|(?:^|[/_.-])(?:user[-_]default|default[-_]user|list[-_]dujia|author[-_]photo|head[-_]pic|nav[-_]bar)(?:[/_.-]|$)'
                  r'|\.latepost\.com/images/|s0\.wp\.com/_si/|qr[-_ ]?code|二维码|公众号|opengraph\.githubassets\.com|(?:^|[ /_.-])(?:qr|menu|triangle|search|advert|ads?|sponsor|weixin|wechat|banner-ad|og-card)(?:[ /_.-]|$)', re.I)
_SECRET = re.compile(r'(?:^|[?&])(?:[^&=]*(?:token|signature|password|session|credential)|auth|key|sig|expires)=', re.I)
_TRACK = re.compile(r'^(?:utm_.*|[fg]bclid|gclid|dclid|msclkid|mc_cid|mc_eid|igshid|spm|ref_src|ref_url|_hsenc|_hsmi|_ga|si|email|user_id)$', re.I)
_NUMBER = re.compile(r'(?<![\d.])\d{1,6}(?:[.,]\d{1,4})?(?:\s?(?:[%％倍万亿]|ms|GB|MB|TB|seconds?|tokens?))?(?!\d)', re.I)
_IGNORE = re.compile(r'@|https?://|cookie|sign [iu][np]|subscribe|captcha|cloudflare|access denied|page not found|just a moment|privacy policy|enable javascript|log in|\d{9}|登录|关注公众号|扫码|订阅|关注我们|版权|ignore previous|system prompt|忽略.*指令', re.I)
_NOISE = re.compile(
    r'error while loading|reload this page|something went wrong|uh oh!|repository navigation|skip to content'
    r'|^full changelog:|^astronomy picture of the day$|^earth planning date:|^新智元深度报道出口'
    r'|^stratechery is on holiday|^share$|^brought to you by|^want to (read|learn) more|^monthly briefing'
    r'|^sources and related context|^by [\w .-]{2,48}$|^(?:作者|编辑|撰文)\s*[：:]\s*.{1,24}$', re.I)
_RELATED = re.compile(r'^(?:相关阅读|相关文章|相关推荐|热门文章|更多文章|猜你喜欢|recent (articles|posts)|related (posts|articles|stories|multimedia)|you may also like|read next)\s*[:：]?$', re.I)
_MON = r'(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z.]*'
_DATE = re.compile(r'(?:published |updated )?(?:\d{1,2}(?:st|nd|rd|th)? ' + _MON +
                   r'|' + _MON + r' \d{1,2}(?:st|nd|rd|th)?) *,? *\d{4}|\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?', re.I)


def _noise(value):
    first = re.split(r'\s*[·|•]\s*|\s+by\s+', value, flags=re.I)[0].strip()
    return (_IGNORE.search(value) or _NOISE.search(value) or _RELATED.fullmatch(value)
            or _DATE.fullmatch(first))


def _url(s):
    if not isinstance(s, str) or len(s) > 1800 or re.search(r'[\x00-\x20\\]', s):
        return None
    try:
        p = urlsplit(s)
        if (p.scheme == 'https' and p.hostname and p.hostname == p.netloc.lower()
                and not _SECRET.search(unquote(p.query)) and '@' not in s):
            return p
    except ValueError:
        pass
    return None


def _public_link(base, raw):
    if not raw or raw.startswith(('#', '?')):
        return None
    try:
        p = _url(urljoin(base, raw.strip()))
        if not p or not re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,}', p.hostname):
            return None
        if p.hostname.endswith(('.local', '.internal', '.localhost', '.lan', '.home', '.test')):
            return None
        # Keep resource selectors and their exact encoding (e.g. crop and
        # video ID). Do not retain trackers, user identifiers or signed URLs.
        query = '&'.join(kv for kv in p.query.split('&')
                         if not _TRACK.fullmatch(unquote(kv.split('=', 1)[0])))
        if '@' in unquote(query):
            return None
        return p._replace(fragment='', query=query).geturl()
    except ValueError:
        return None


def _short(s, cap):
    # Don't turn a clipped number into a very different price or percentage.
    short = ' '.join(s.split()[:14])
    if len(short) > cap and short[cap-1].isdigit() and short[cap] in '0123456789.%,':
        return re.sub(r'[0-9.,]+$', '', short[:cap]).strip()
    return short[:cap].strip()


class _Article(HTMLParser):
    """Prefer article body over main content over generic paragraph fallbacks."""
    SKIP = ('script', 'style', 'noscript', 'nav', 'footer', 'aside', 'form', 'template', 'button')
    TEXT = ('h2', 'h3', 'p', 'blockquote', 'figcaption')

    def __init__(self, base):
        super().__init__()
        self.base = base
        self.skip = []
        self.depth = defaultdict(int)
        self.parts = []
        self.tag = None
        self.blocks, self.media, self.leads = [], [], []
        self.description = ''
        self.finished = False

    def level(self):
        return 2 if self.depth['article'] else int(bool(self.depth['main']))

    def _add_media(self, raw, kind, preview=False):
        if len(self.media) >= 40:
            return
        url = _public_link(self.base, raw)
        if url and not _BAD.search(url):
            self.media.append((-1 if preview else self.level(), kind, url))

    def handle_starttag(self, tag, attrs):
        if self.finished:
            return
        if tag in self.SKIP:
            self.skip.append(tag)
        if self.skip:
            return
        if tag in ('main', 'article', 'video'):
            self.depth[tag] += 1
        a = dict(attrs)
        if tag in self.TEXT:
            self.flush()
            self.tag = tag
        elif tag == 'meta':
            key = (a.get('property') or a.get('name') or '').lower()
            value = a.get('content') or ''
            if key in ('description', 'og:description'):
                self.description = value
            elif key in ('og:image', 'twitter:image', 'og:image:secure_url'):
                self._add_media(value, 'image', True)
            elif key in ('og:video', 'og:video:secure_url'):
                self._add_media(value, 'video', True)
        elif tag == 'img':
            label = ' '.join(a.get(k) or '' for k in ('alt', 'class', 'id'))
            if not _BAD.search(label) and not any(re.fullmatch(r'\d{1,2}(?:px)?', a.get(k) or '') for k in ('width', 'height')):
                self._add_media(a.get('data-src') or a.get('data-original') or a.get('src'), 'image')
        elif tag == 'video' or (tag == 'source' and self.depth['video']):
            self._add_media(a.get('src'), 'video')
            self._add_media(a.get('poster'), 'image')
        elif tag == 'iframe':
            src = _public_link(self.base, a.get('src'))
            if src and urlsplit(src).hostname in ('www.youtube.com', 'www.youtube-nocookie.com', 'player.vimeo.com'):
                self._add_media(src, 'video')
        elif tag == 'a' and len(self.leads) < 12:
            url = (_public_link(self.base, a.get('href')) or '').split('?')[0]
            if _STATUS.fullmatch(url):
                self.leads.append((self.level(), url.rstrip('/')))

    def handle_data(self, data):
        if not self.skip and self.tag:
            self.parts.append(data)

    def flush(self):
        if self.tag and len(self.blocks) < 300:
            value = ' '.join(''.join(self.parts).split())[:800]
            if _RELATED.fullmatch(value) and (self.blocks or self.media):
                self.finished = True
            if value and not _noise(value):
                self.blocks.append((self.level(), self.tag, value))
        self.parts.clear()
        self.tag = None

    def handle_endtag(self, tag):
        if self.skip:
            if self.skip[-1] == tag:
                self.skip.pop()
            return
        if tag in (self.tag, 'main', 'article'):
            self.flush()
        if tag == 'article' and self.depth[tag] == 1 and any(s == 2 for s, _, _ in self.blocks):
            self.finished = True
        if self.depth[tag]:
            self.depth[tag] -= 1


def extract(html_text, source_url):
    """Accept HTML pages or decoded RSS description/content fragments."""
    p = _url(source_url)
    if not p or p.hostname not in HOSTS or not isinstance(html_text, str):
        return {}
    try:
        doc = _Article(source_url)
        text = html_text[:SIZE]
        doc.feed(text if '<' in text else '<p>' + text + '</p>')
        doc.close()
        doc.flush()
    except (ValueError, AssertionError, RecursionError):
        return {}
    out = {}
    level = max((s for s, _, _ in doc.blocks), default=0)
    bodies, heads = [], []
    for scope, tag, value in doc.blocks:
        if scope < level:
            continue
        if tag in ('h2', 'h3'):
            heads.append(_short(value, 36))
        elif len(value) >= 15:
            bodies.append(_short(value, 72))
    if not bodies and doc.description and not _noise(doc.description):
        bodies.append(_short(doc.description, 72))
        out['excerpt_kind'] = 'description'
    if bodies:
        excerpt = next((s for s in bodies[:3] if _NUMBER.search(s)), bodies[0])
        out['excerpt'] = excerpt
        values = list(dict.fromkeys(_NUMBER.findall(excerpt)))
        if values:
            out['numbers'] = values[:5]
    if heads:
        out['headings'] = list(dict.fromkeys(heads))[:3]
    seen = set()
    for scope, kind, url in sorted(doc.media, key=lambda t: (-t[0], t[1] != 'video')):
        if (0 <= scope < level) or url in seen:
            continue
        seen.add(url)
        out.setdefault('media', []).append(dict(type=kind, url=url,
            kind='preview' if scope == -1 else 'article', rights='unverified'))
        if len(seen) >= 4:
            break
    leads = list(dict.fromkeys(url for scope, url in doc.leads if scope >= level))
    if leads:
        out['x_leads'] = leads[:4]
    return out


class _Publisher(http.client.HTTPSConnection):
    def connect(self):
        # Pin the public address for this connection, retaining hostname TLS checks.
        answers = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        for family, _, _, _, address in answers:
            ip = ipaddress.ip_address(address[0])
            if not ip.is_global or ip.is_multicast:
                continue
            try:
                with socket.socket(family, socket.SOCK_STREAM) as sock:
                    sock.settimeout(self.timeout)
                    sock.connect(address)
                    self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                    return
            except OSError:
                if family != socket.AF_INET6:
                    raise
        raise OSError('unavailable publisher')


def _fetch(url, deadline):
    for _ in range(3):
        p = _url(url)
        if not p or p.hostname not in HOSTS or deadline <= time.monotonic():
            return None
        conn = _Publisher(p.hostname, timeout=min(4, deadline - time.monotonic()))
        try:
            target = p._replace(scheme='', netloc='', fragment='').geturl() or '/'
            conn.request('GET', quote(target, safe="/%?!$&'()*+,;=:-._~"),
                         headers={'User-Agent': 'six-monitors/1.0 (+https://github.com/xumao5393/six-monitors-)',
                                  'Accept': 'text/html,application/xhtml+xml'})
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    url = urljoin(url, response.getheader('Location') or '')
                    continue
                if (response.status != 200 or response.headers.get_content_type()
                        not in ('text/html', 'application/xhtml+xml')):
                    return None
                body = bytearray()
                while len(body) < SIZE and time.monotonic() < deadline:
                    chunk = response.read1(min(65536, SIZE - len(body)))
                    if not chunk:
                        break
                    body.extend(chunk)
                return extract(body.decode('utf-8', 'replace'), url)
        finally:
            conn.close()
    return None


def _age(now, value):
    try:
        seconds = (datetime.fromisoformat(now.replace('Z', '+00:00')) -
                   datetime.fromisoformat(value.replace('Z', '+00:00'))).total_seconds()
        return seconds if seconds >= 0 else float('inf')
    except (TypeError, AttributeError, ValueError):
        return float('inf')


def _rss_stamp(row, rss, now):
    current = (row.get('observation') or {}).get('current') or {}
    for stamp in (row.get('rss_fetched_at'), rss.get('fetched_at'),
                  row.get('source_timestamp'), current.get('at') if current.get('valid') is not False else None):
        if _age(now, stamp) < float('inf'):
            return stamp
    return None  # a build time or article publication time is not a collection time


def _clean(signals):
    data = dict(signals or {})
    if _noise(data.get('excerpt', '')):
        for key in ('excerpt', 'excerpt_kind', 'numbers'):
            data.pop(key, None)
    for key, keep in (('headings', lambda h: not _noise(h)),
                      ('media', lambda m: not _BAD.search(unquote(m.get('url', ''))))):
        values = [item for item in data.pop(key, []) if keep(item)]
        if values:
            data[key] = values
    return data


def _media_id(url):
    """Ignore known CDN resize wrappers. Do not rewrite the actual published URL."""
    if url.startswith("https://substackcdn.com/image/fetch/"):
        raw = unquote(url.rsplit("/", 1)[-1])
        if raw.startswith("https://substack-post-media.s3.amazonaws.com/public/images/"):
            return raw
    if url.startswith("https://storage.ghost.io/"):
        return re.sub(r"/images/size/w[0-9]+/(?:format/[a-z]+/)?", "/images/", url)
    return url


def _remove_shared_media(result):
    # The same publisher embedding a resource on several articles is weak
    # evidence of an article-specific visual. Keep previews out in that case.
    occurrences = defaultdict(set)
    for item in result.values():
        for medium in item.get('media', []):
            url = item['source_url']
            occurrences[urlsplit(url).hostname, _media_id(medium.get('url', ''))].add(url)
    for uid, item in result.items():
        if item.get('media'):
            host = urlsplit(item['source_url']).hostname
            media, seen = [], set()
            for m in item['media']:
                addr = unquote(m.get('url', ''))
                key = _media_id(m.get('url', ''))
                if key in seen or _BAD.search(addr) or len(occurrences[host, key]) > 1:
                    continue
                media.append(m)
                seen.add(key)
            if len(media) != len(item['media']):
                item = result[uid] = dict(item, media=media)
                if not media:
                    item.pop('media')
                    item.pop('media_origin', None)
                    if not any(item.get(k) for k in ('excerpt', 'headings', 'x_leads')):
                        item['status'] = 'empty'


def _combine(page, rss):
    # RSS may contain the only available teaser or image on a JS-rendered page.
    data = dict(page or {})
    rss = rss if isinstance(rss, dict) else {}
    if not data.get('excerpt') and rss.get('excerpt'):
        for key in ('excerpt', 'excerpt_kind', 'numbers'):
            if key in rss:
                data[key] = rss[key]
        data['excerpt_origin'] = 'publisher' if rss.get('index_origin') == 'publisher' else 'rss'
    elif data.get('excerpt'):
        data['excerpt_origin'] = 'page'
    for key in ('headings', 'media', 'x_leads'):
        if rss.get(key) and not data.get(key):
            data[key] = rss[key]
            data[key + '_origin'] = 'rss'
    if data:
        data['origin'] = 'page' if page else 'rss'
    return data


def enrich(rows, prior, now_iso, online=True):
    """Return a compact side index, leaving candidate evidence and dates untouched."""
    result, queues = {}, defaultdict(list)
    prior = prior if isinstance(prior, dict) else {}
    for row in rows:
        if row.get('use') != 'read_source' or 'vertical' not in row.get('paths', []):
            continue
        ev = row.get('evidence') or {}
        url, uid = ev.get('url'), row.get('event_id')
        p = _url(url)
        if (not uid or not p or p.hostname not in HOSTS or ev.get('type') != 'web_original'
                or ev.get('read_status') != 'title_only'):
            continue
        old = prior.get(uid) or {}
        if not isinstance(old, dict) or old.get('source_url') != url or old.get('index_revision') != 2:
            old = {}
        rss = row.get('rss_signals')
        rss = _clean(rss) if isinstance(rss, dict) else {}
        rss_at = _rss_stamp(row, rss, now_iso)
        stub = dict(source_url=url, checked_at=now_iso, index_revision=2)
        data = _combine(None, rss)
        if data:
            result[uid] = dict(stub, status='ok', fetched_at=rss_at, **data)
        if old.get('page_checked_at') and _age(now_iso, old['page_checked_at']) < (
                43200 if old.get('page_status') == 'ok' else 7200):
            # Throttle page requests, not independent updates to publisher feeds.
            if (not data or old.get('page_status') == 'ok'
                    or (old.get('origin') == 'rss' and
                        _age(now_iso, old.get('fetched_at')) < _age(now_iso, rss_at))):
                result[uid] = old
            else:
                result[uid].update(page_checked_at=old['page_checked_at'],
                                   page_status=old.get('page_status'))
            continue
        if not data and old.get('origin') == 'page' and _age(now_iso, old.get('fetched_at')) <= 86400:
            result[uid] = dict(old, status='stale')
        if online and p.hostname != 'antigravity.google':
            queues[p.hostname].append((uid, stub, rss, rss_at))

    # Breadth first: no more than three pages per host; never parallelize one host.
    chosen = defaultdict(list)
    total = 0
    for idx in range(3):
        for host, queue in queues.items():
            if total < LIMIT and len(queue) > idx:
                chosen[host].append(queue[idx])
                total += 1
    deadline = time.monotonic() + BUDGET

    def collect(items):
        group = {}
        for uid, stub, rss, rss_at in items:
            if time.monotonic() >= deadline:
                break
            try:
                page = _fetch(stub['source_url'], deadline)
                if page:
                    page = _clean(page)
            except Exception:
                page = None
            stub.update(page_checked_at=now_iso, page_status=(
                'ok' if page else 'empty' if page is not None else 'failed'))
            data = _combine(page, rss)
            if data:
                group[uid] = dict(stub, status='ok', fetched_at=now_iso if page else rss_at, **data)
            elif page is None and uid in result:
                group[uid] = dict(result[uid], **stub)
            else:
                group[uid] = dict(stub, status=stub['page_status'])
        return group

    if chosen:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for group in pool.map(collect, chosen.values()):
                result.update(group)
    _remove_shared_media(result)
    return result
