"""Evidence locators, bounded reading suggestions and like-for-like price arithmetic.

This module cannot promote a story, change source grades, or establish that two
statements agree. Only the publication clock can order reports. Software version
order is separately labelled and need not be chronological.
"""
from datetime import timedelta
from decimal import Decimal
import math
import re
from urllib.parse import urlsplit

from editorial_context import _date
from story_history import _safe_url, _terms

_RELEASE = re.compile(r'https://github\.com/([\w.-]+/[\w.-]+)/releases/tag/((?:rust-)?v?)(\d{1,5}\.\d{1,5}\.\d{1,5})/?$', re.ASCII)
_REPORT = 'https://openai.com/index/surprising-agent-behavior-in-eim1'
_HEAD = re.compile(r'benchmark|inference speed|pricing|limitation|result|method|evaluation|release notes|'
                   r"what.s changed|key changes|性能|测试|价格|评测|局限|实验|对照", re.I)
_NO_HEAD = re.compile(r'author|keep reading|explore more|no results found|related terms|details|'
                      r'overview|new contributors|share|what you.ll learn:?|in this episode, we cover:?', re.I)
_OPEN = re.compile(r'open (?:science|research)|开放(?:AI)?研究', re.I)


def _locator(item, ev):
    if (not isinstance(item, dict) or item.get('source_url') != ev.get('url')
            or item.get('status') != 'ok'):
        return {}
    out = {}
    headings = [h for h in (item.get('headings') or [])[:3]
                if isinstance(h, str) and h.strip() and not _NO_HEAD.fullmatch(h.strip())]
    if headings:
        # These prefixes come from the parser and are not invented HTML anchors.
        out['heading_prefixes'] = sorted(headings, key=lambda h: not _HEAD.search(h))[:2]
    for idx, m in enumerate((ev.get('media') or [])[:2]):
        if (isinstance(m, dict) and m.get('kind') == 'article' and m.get('type') == 'image'
                and m in (item.get('media') or []) and _safe_url(m.get('url'))):
            out['article_image_index'] = idx  # zero-based in evidence.media, rights unchanged
            break
    return out


def _amount(v):
    if type(v) not in (int, float) or not 0 <= v <= 10 ** 10 or not math.isfinite(v):
        return None
    # Input precision for channel prices, far below one cent per million.
    n = Decimal(str(v))
    return n if n.as_tuple().exponent >= -15 else None


def _format(n):
    return format(n.normalize(), 'f') if n else '0'


def _price(row, now):
    history = row.get('metric_history') or {}
    current = (row.get('observation') or {}).get('current') or {}
    ev = row['evidence']
    if (history.get('source') != 'prices|OpenRouter' or history['source'] != current.get('source')
            or ev.get('grade') != 'channel' or urlsplit(ev['url']).netloc != 'openrouter.ai'):
        return {}
    pair = history.get('changes') or []
    if len(pair) != 2 or not all(isinstance(p, dict) for p in pair):
        return {}
    start, stop, observed = [_date(p.get('at')) for p in (*pair, current)]
    if not (start and stop and observed and now - timedelta(days=30) <= start < stop <= observed <= now):
        return {}
    keys = ('input_usd_per_m', 'output_usd_per_m')
    a, b, c, d = [_amount(point.get(k)) for point in pair for k in keys]
    price = row.get('price_per_m') or {}
    if (None in (a, b, c, d) or (a, b) == (c, d)
            or (c, d) != (_amount(price.get('input')), _amount(price.get('output')))):
        return {}
    info = dict(from_at=pair[0]['at'], to_at=pair[1]['at'], input_delta_usd_per_m=_format(c-a),
                output_delta_usd_per_m=_format(d-b), opposite_directions=(c-a)*(d-b) < 0)
    if info['opposite_directions']:
        # Two illustrative workloads. No inference about actual bills or usage.
        info['hypothetical_list_costs'] = [
            dict(input_tokens=1000000, output_tokens=n, before_usd=_format(a + b*n/1000000),
                 after_usd=_format(c + d*n/1000000)) for n in (10000, 100000)]
    return info


def _release(url):
    m = _RELEASE.fullmatch(url)
    if m:
        return m[1].casefold(), m[2], tuple(int(k) for k in m[3].split('.'))
    return None


def _usable(url):
    if not _safe_url(url) or re.search(r'[\s\\\x00-\x1f]', url):
        return False
    p = urlsplit(url)
    return bool(p.scheme == 'https' and p.netloc.lower() == p.hostname and p.path.strip('/'))


def _catalog(rows, archive, now):
    vendors = {r['evidence']['url'] for r in rows if r.get('use') == 'read_source'
               and (r.get('evidence') or {}).get('grade') == 'vendor' and r['evidence'].get('url')}
    for k, s in (archive.get('stories') or {}).items():
        if not isinstance(s, dict) or not s.get('vertical') or not _usable(s.get('url')):
            continue
        seen = _date(s.get('observed_at'))
        date = _date(s.get('published_at'))
        if not (seen and now - timedelta(days=30) <= seen <= now and
                (not s.get('published_at') or date and now - timedelta(days=30) <= date <= seen)):
            continue
        title = s.get('title')
        if not isinstance(title, str) or not title.strip():
            continue
        url = s['url'].rstrip('/')
        models, names, _ = _terms(title)
        release = _release(url)
        vendor = s['url'] in vendors
        # A model repository is a technical reference; a link alone does
        # not establish the publisher's identity or date of release.
        repo = bool(models and re.fullmatch(r'https://github\.com/[\w.-]+/[\w.-]+', url))
        if date or vendor or repo or release:
            yield (k, s, url, title.casefold(), date, vendor, release, models, names, repo)


def _related(row, catalog):
    title = row['title']
    low = title.casefold()
    when = _date(row.get('published_at'))
    url = row['evidence']['url'].rstrip('/')
    version = _release(url)
    models, names, _ = _terms(title)
    refs = {url}
    for field in ('related_reports', 'history_refs', 'source_refs'):
        refs.update((item.get('url') or '').rstrip('/') for item in row.get(field, []))
    choices = []
    for k, older, link, label, published, vendor, rel, variants, tags, repo in catalog:
        if k == row['event_id'] or link in refs or (when and published and published >= when):
            continue
        reason = None
        # Use only semver-stable tags in one repository. The closest lower
        # version in this archive is not necessarily the immediate predecessor.
        if version and rel and version[:2] == rel[:2] and rel[2] < version[2]:
            reason = 'lower_version_in_archive'
        elif (published and when and len(label) >= 14 and
              any(start + label + end in low for start, end in
                  (('《', '》'), ('“', '”'), ('"', '"'), ('「', '」')))):
            reason = 'quoted_title'
        elif link == _REPORT and when and published:
            if re.search(r'\beim[- ]?1\b', low, re.ASCII):
                reason = 'report_identifier'
            elif {'OpenAI', '婚礼'} <= names:
                reason = 'shared_terms_only'
        elif (when and published and url.startswith('https://x.com/simonw/status/')
              and link.startswith('https://simonwillison.net/') and len(label.split()) >= 4
              and len(' '.join(label.split()[:3])) >= 15 and ' '.join(label.split()[:3]) in low):
            reason = 'author_and_phrase_only'
        elif (models & variants and (repo or (vendor and re.match(
                r'^(introducing |announcing |releasing |model card|发布|推出)', label)))):
            reason = 'model_reference'
        elif (when and published and 'Anthropic' in names & tags and _OPEN.search(low)
              and _OPEN.search(label) and not (models and variants and not (models & variants))):
            reason = 'shared_terms_only'
        if not reason:
            continue
        data = dict(match=reason, title=older['title'], url=older['url'])
        if published:
            data['published_at'] = older['published_at']
        else:
            data['observed_at'] = older['observed_at']
        if reason.endswith('_only'):
            data['weak'] = True
            if reason == 'shared_terms_only':
                data['terms'] = (['OpenAI', '婚礼'] if link == _REPORT else ['Anthropic', 'open research'])
        if reason == 'model_reference':
            data['models'] = sorted(models & variants)
        if vendor:
            data['grade'] = 'vendor'
        choices.append((not data.get('weak'), vendor, rel[2] if rel else (), published.timestamp() if published else 0,
                        link, data))
    seen, out = set(), []
    for *_, address, data in sorted(choices, key=lambda r: r[:-1], reverse=True):
        if address in seen:
            continue
        seen.add(address)
        out.append(data)
        if len(out) == 2 or version:
            break
    return out


def annotate(rows, archive, items, now_iso):
    """Only add bounded context to usable records, never modify the source index."""
    now = _date(now_iso)
    if not now:
        raise ValueError('timezone-aware timestamp required')
    catalog = list(_catalog(rows, archive or {}, now))
    for row in rows:
        row.pop('context', None)
        ev = row.get('evidence') or {}
        current = (row.get('observation') or {}).get('current') or {}
        observed = _date(current.get('at'))
        published = _date(row.get('published_at'))
        if (row.get('use') != 'read_source' or not _usable(ev.get('url'))
                or not current.get('valid') or not observed or observed > now
                or (row.get('published_at') and (not published or published > now))
                or set(row.get('time_flags', ())) - {'missing_time'}):
            continue
        details = {}
        locator = _locator((items or {}).get(row['event_id']), ev)
        if locator:
            details['locator'] = locator
        if 'vertical' in row.get('paths', []):
            related = _related(row, catalog)
            if related:
                details['related'] = related
        price = _price(row, now)
        if price:
            details['price_move'] = price
        if details:
            row['context'] = details
