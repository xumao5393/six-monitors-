"""Bounded public evidence history. It never stores editorial choices or drafts.

Only changes on the same feed and URL are comparable. A keyword match is a
research lead; it cannot change identity, ranking, or the number of sources.
"""
from collections import defaultdict
from datetime import timedelta, timezone
import math
import re
from urllib.parse import urlsplit

from editorial_context import _date, _keys

_WINDOW = timedelta(days=30)
_CST = timezone(timedelta(hours=8))
# Preserve the exact variant, including dates, e.g. V4.1 Flash 1017 vs 1214.
_MODEL = re.compile(
    r"(?<![a-z0-9])((?:deepseek[ -]?v|hy|gpt|opus|sonnet|haiku|gemini|qwen|"
    r"llama|grok|kimi[ -]?k|glm|lfm|freenet|dflash)[ -]?\d+(?:\.\d+){0,3}"
    r"(?:[ -](?:flash|pro|mini|nano|astra|coder|turbo|ultra|lite|air|plus|"
    r"max|\d{4}|\d+b)){0,3})(?![a-z0-9]|\.\d)", re.I | re.ASCII)
_TOPIC = {
    'pricing': r'降价|涨价|调价|提价|价格|pricing|prices?',
    'privacy': r'隐私|privacy|opt[ -]out',
    'outage': r'宕机|停机|故障|outage|downtime',
    'acquisition': r'收购|并购|acquisition|acquir(?:es?|ed|ing)',
    'open weights': r'开放权重|开源模型|open[ -]weights?',
    'safety case': r'安全论证|safety cases?',
    'open research': r'开放研究|开放AI研究|open research',
    'quantization': r'量化|gguf|quantiz(?:ation|ed)',
    'rate limits': r'用量限制|限额|rate limits?',
}
_TOPICS = {name: re.compile(r'(?<![a-z])(?:' + exp + r')(?![a-z])', re.I | re.ASCII)
           for name, exp in _TOPIC.items()}
_PERSON = {'Karpathy', 'Sam Altman', 'Elon Musk', 'Jensen Huang'}


def _terms(title):
    models = {re.sub(r'[- ]', '', m.casefold()) for m in _MODEL.findall(title)}
    names = {s for s in _keys(title) if not any(c.isdigit() for c in s)}
    topics = {label for label, pat in _TOPICS.items() if pat.search(title)}
    return models, names, topics


def _safe_url(url):
    if not isinstance(url, str) or len(url) > 768:
        return False
    try:
        p = urlsplit(url)
        return p.scheme in ('https', 'http') and bool(p.hostname) and not p.username
    except ValueError:
        return False


def _number(x):
    return type(x) in (int, float) and math.isfinite(x) and x >= 0


def _sample(row, obs):
    """Store actual units, never a rolling price percentage as 'heat'."""
    lane = obs['source'].split('|', 1)[0]
    if lane == 'prices':
        pair = row.get('price_per_m') or {}
        a, b = pair.get('input'), pair.get('output')
        # Backfill older snapshots, where only the source text carried USD.
        if not pair:
            raw = row['title'] + ' ' + (row.get('clue') or '')
            values = re.findall(r'→\$([.0-9eE+-]+)/M', raw)
            if len(values) == 2:
                try:
                    a, b = map(float, values)
                except ValueError:
                    return {}
        if _number(a) and _number(b):
            return {'input_usd_per_m': a, 'output_usd_per_m': b}
        return {}
    if lane == 'oss' and _number(obs.get('heat')):
        return {'stars': obs['heat']}
    values = {}
    if lane.startswith(('hot:', 'x-trends:', 'trends:')) and _number(obs.get('rank')):
        values['rank'] = obs['rank']
    if lane == 'x-trends:hn' and _number(obs.get('heat')):
        values['hn_points'] = obs['heat']
    return values


def _compact(samples, limit):
    """Recent changes plus one older reading per Beijing date, in time order."""
    out, dates = [], set()
    for sample in reversed(samples):
        day = _date(sample['at']).astimezone(_CST).date()
        if len(out) < 8 or day not in dates:
            out.append(sample)
            dates.add(day)
        if len(out) >= limit:
            break
    return out[::-1]


def _record(row, old, at, cutoff):
    obs = row['observation']['current']
    url = row['evidence'].get('url')
    source = obs['source']
    if old and at < _date(old['observed_at']):
        return old
    if old.get('source') != source or old.get('url') != url:
        old = {}
    elif at == _date(old['observed_at']):
        return old
    story = dict(observed_at=obs['at'], published_at=row.get('published_at'), source=source,
                 title=row['title'][:240], url=url, vertical='vertical' in row.get('paths', []))
    # Feed positions in RSS feeds are not rankings.
    if source.startswith('quote:') and story['published_at'] and old.get('published_at'):
        versions = list(old.get('titles', []))
        if old['title'] != story['title']:
            versions.append(dict(title=old['title'], at=old['observed_at']))
        versions = [v for v in versions if cutoff <= _date(v['at']) < at]
        if versions:
            story['titles'] = versions[-2:]
    values = _sample(row, obs)
    if values:
        samples = [s for s in old.get('samples', []) if _date(s['at']) >= cutoff]
        if not samples or any(samples[-1].get(k) != v for k, v in values.items()):
            samples.append(dict(at=obs['at'], **values))
        story['samples'] = _compact(samples, 36 if source.startswith(('prices|', 'oss|')) else 8)
    return story


def _attach(row, story):
    url = story['url']
    refs = row.setdefault('history_refs', [])
    for item in reversed(story.get('titles', [])):
        if (item['title'] == story['title'] or any(r.get('title') == item['title'] for r in refs)
                or sum(r.get('kind') == 'earlier_title' for r in refs) >= 2):
            continue
        refs.append(dict(kind='earlier_title', date=item['at'], title=item['title'], url=url))
    samples = story.get('samples', [])
    if len(samples) >= 2:
        # Last two recorded changes, not necessarily adjacent hours.
        row['metric_history'] = dict(source=story['source'], changes=samples[-2:])


def _link(current, stories):
    # Link only to earlier publications. An observed time never stands in for one.
    published = [(t, eid, s) for eid, s in stories.items()
                 if s.get('vertical') and (t := _date(s.get('published_at'))) and _safe_url(s.get('url'))]
    by_key = defaultdict(list)
    added = 0
    for when, eid, story in sorted(published):
        versions, names, topics = _terms(story['title'])
        keys = {('model', v) for v in versions}
        keys.update((n, topic) for n in names for topic in topics)
        keys.update((p, n) for p in names & _PERSON for n in names - _PERSON)
        row = current.get(eid)
        if row and row.get('use') == 'read_source':
            hints = row.get('topic_hints', [])
            seen = {story['url']} | {r.get('url') for r in
                                     hints + row.get('history_refs', []) + row.get('related_reports', [])}
            choices = {}
            for key in sorted(keys):
                for t, older, models in reversed(by_key[key]):
                    if (t >= when or older['url'] in seen or older['title'] == story['title']
                            or (versions and models and versions.isdisjoint(models))):
                        continue
                    choices[older['url']] = (t, key, older)
                    break
            for _, key, older in sorted(choices.values(), key=lambda v: v[0], reverse=True):
                if len(hints) >= 2:
                    break
                terms = [key[1]] if key[0] == 'model' else list(key)
                hints.append(dict(relation='shared_terms_only', origin='story_history',
                                  terms=terms, title=older['title'], url=older['url'],
                                  published_at=older['published_at'],
                                  platforms=[older['source'].rsplit('|', 1)[-1]]))
                row['topic_hints'] = hints
                added += 1
        for key in keys:
            by_key[key].append((when, story, versions))
    return added


def update(rows, prior, now_iso):
    """Mutate only the rows' context fields, returning a separate public index."""
    now = _date(now_iso)
    if not now:
        raise ValueError('history requires a timezone-aware timestamp')
    cutoff = now - _WINDOW
    old = prior.get('stories') if isinstance(prior, dict) else None
    stories = {}
    for eid, item in (old.items() if isinstance(old, dict) else []):
        if not isinstance(item, dict):
            continue
        stamp = _date(item.get('observed_at'))
        published = _date(item.get('published_at'))
        if (stamp and cutoff <= stamp <= now and (not item.get('published_at') or (published and cutoff <= published <= stamp))
                and isinstance(item.get('source'), str) and isinstance(item.get('title'), str)
                and 'published_at' in item and 'url' in item
                and (not item.get('url') or _safe_url(item['url']))):
            record = {k: item.get(k) for k in (
                'observed_at', 'published_at', 'source', 'title', 'url', 'vertical')}
            # Guard against malformed old fixtures and expire nested points,
            # including when the original article has since left the feed.
            for key, limit in [('samples', 36), ('titles', 2)]:
                points = item.get(key)
                if not isinstance(points, list):
                    continue
                valid = []
                for point in points[-limit:]:
                    if not isinstance(point, dict):
                        continue
                    point_time = _date(point.get('at'))
                    if not point_time or not cutoff <= point_time <= stamp:
                        continue
                    if key == 'titles' and not isinstance(point.get('title'), str):
                        continue
                    if valid and _date(valid[-1]['at']) >= point_time:
                        continue
                    valid.append(point)
                if valid:
                    record[key] = valid
            stories[eid] = record
    current = {}
    for row in rows:
        # A caller may rerun update() on the already enriched objects.
        row.pop('metric_history', None)
        if row.get('topic_hints'):
            row['topic_hints'] = [h for h in row['topic_hints'] if h.get('origin') != 'story_history']
            if not row['topic_hints']:
                del row['topic_hints']
        obs = (row.get('observation') or {}).get('current') or {}
        at = _date(obs.get('at'))
        pub = _date(row.get('published_at'))
        if (not row.get('event_id') or not row.get('title') or not isinstance(row.get('evidence'), dict)
                or not obs.get('valid') or not obs.get('source') or not at
                or not timedelta(0) <= now - at <= timedelta(hours=2)
                or set(row.get('time_flags', ())) - {'missing_time', 'older_than_7d'}
                or (row.get('published_at') and (not pub or not cutoff <= pub <= at))):
            continue
        url = row['evidence'].get('url')
        if not (_safe_url(url) or (not url and row.get('use') == 'find_original')):
            continue
        eid = row['event_id']
        stories[eid] = _record(row, stories.get(eid, {}), at, cutoff)
        if (_date(stories[eid]['observed_at']) == at and stories[eid]['title'] == row['title'][:240]
                and stories[eid]['published_at'] == row.get('published_at')):
            current[eid] = row
            _attach(row, stories[eid])
    # Keep more dated reporting than high-churn chart entries.
    stories = dict(sorted(stories.items(), key=lambda x: (
        x[0] in current, bool(x[1]['published_at'] or x[1]['source'].startswith(('oss|', 'prices|'))),
        x[1]['observed_at'], x[0]), reverse=True)[:1200])
    hints = _link(current, stories)
    return dict(schema_version=1, generated_at=now_iso, stories=stories,
                stats=dict(stories=len(stories), signals=sum(bool(v.get('samples')) for v in stories.values()),
                           metric_history=sum('metric_history' in r for r in rows), topic_hints_added=hints))
