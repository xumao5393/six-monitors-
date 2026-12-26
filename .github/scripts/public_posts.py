"""Resolve published status permalinks. No profile calls, probe data or search."""
from datetime import datetime, timedelta, timezone
import base64
import json
import re
import time
from urllib.parse import urlencode

from x_compare import identity, normalized, oembed, plain, request, stamp

ARCHIVE = "https://raw.githubusercontent.com/siweimidu/ai-daily-xmon/main/report/out/wall-"
CONTENTS = "https://api.github.com/repos/siweimidu/ai-daily-xmon/contents/"
PROJECTS = frozenset(("vllm_project langchain fireworksai_hq heygen nousresearch "
                      "sourcegraph openclaw nebiusai hume_ai qualcomm amd databricks "
                      "huggingpapers natolambert").split())
LIMIT = 10
INDEX_LIMIT = 30
LIFE = 36 * 3600


def _epoch(value):
    try:
        dt = datetime.fromisoformat(value)
        return int(dt.timestamp()) if dt.tzinfo is not None else 0
    except (ValueError, TypeError, OverflowError):
        return 0


def _posted(sid):
    return ((int(sid) >> 22) + 1288834974657) // 1000


def _cacheable(row, now):
    if not isinstance(row, dict) or not isinstance(row.get("handle"), str):
        return False
    sid = identity(row.get("url"), row["handle"])
    if not sid or row.get("id") != sid or row.get("verification") != "x_oembed_author_id_prefix":
        return False
    when = _posted(sid)
    checked = _epoch(row.get("verified_at"))
    n = row.get("prefix_chars", 24)
    return (type(n) is int and 8 <= n <= 24 and 0 <= now - when <= LIFE and when == _epoch(row.get("published_at"))
            and when <= checked <= now
            and isinstance(row.get("excerpt"), str) and len(row["excerpt"]) <= 110
            and min(24, len(normalized(row["excerpt"]))) == n)


def valid(row, now):
    return (_cacheable(row, now) and not row.get("stale")
            and now - _epoch(row["verified_at"]) < 21600)


def _matches(body, excerpt):
    key = normalized(body)
    if len(key) >= 24:
        return normalized(excerpt)[:24] == key[:24]
    # Preserve punctuation and case for short statements.
    return 8 <= len(key) and " ".join(body.split()) == excerpt


def collect(sources, prior, now_iso, get=request):
    """Only confirm individual discovered posts. Stop on explicit access denial."""
    now = _epoch(now_iso)
    base = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).date()
    roster = {str(s.get("handle")).lower() for s in sources if s.get("handle")
              and s.get("group") in ("ai_first", "ai_creators", "industry_data_cn")}
    allowed = roster | PROJECTS
    old = {r["id"]: r for r in prior.get("items", [])
           if _cacheable(r, now) and r["handle"].lower() in allowed}
    deferred = {sid: until for sid, until in (prior.get("deferred") or {}).items()
                if re.fullmatch(r"[1-9][0-9]{14,19}", sid) and now < _epoch(until) <= now + 10800}
    invalid = set()
    stats = dict(archives=0, discovered=0, requested=0, confirmed=0, reused=0, rejected=0)
    pages, pool, conflicts = [], {}, set()
    resume = {k: v for k, v in (prior.get("retry_after") or {}).items()
              if k in ("archive", "embed") and _epoch(v) > now}
    # Manual reruns in the same hour must not multiply the request budget.
    last = _epoch(prior.get("checked_at"))
    previous = prior.get("hour_requests", (prior.get("stats") or {}).get("requested", 0))
    used = previous if last // 3600 == now // 3600 and type(previous) is int else 0
    deadline = time.monotonic() + 40

    def read(service, url):
        if service in resume or time.monotonic() >= deadline:
            return 0, b""
        code, data = get(url)
        if code in (401, 403, 429):
            resume[service] = stamp(now + (6 if code == 429 else 24) * 3600)
        return code, data

    for day in (base, base - timedelta(days=1)):
        if "archive" in resume:
            break
        day = day.isoformat()
        code, data = read("archive", ARCHIVE + day + ".json")
        receipt = dict(date=day, http=code, parsed=False)
        pages.append(receipt)
        # A raw-file CDN failure need not take the entire date out of service.
        # Read exactly the same public file once through GitHub Contents.
        # Never retry a denial, a rate limit or a missing day on another endpoint.
        if code in (0, 500, 502, 503, 504) and time.monotonic() < deadline:
            path = f"report/out/wall-{day}.json"
            code, data = read("archive", CONTENTS + path + "?ref=main")
            receipt["contents_http"] = code
            if code == 200:
                try:
                    blob = json.loads(data)
                    if (not isinstance(blob, dict) or blob.get("path") != path
                            or blob.get("type") != "file" or blob.get("encoding") != "base64"
                            or not isinstance(blob.get("content"), str)):
                        continue
                    data = base64.b64decode("".join(blob["content"].split()), validate=True)
                    if len(data) != blob.get("size") or len(data) > 1_048_576:
                        continue
                except (ValueError, RecursionError):
                    continue
        if code != 200:
            continue
        try:
            doc = json.loads(data)
            if not (isinstance(doc, dict) and doc.get("date") == day
                    and isinstance(doc.get("items"), list)):
                continue
        except (ValueError, RecursionError):
            continue
        receipt["parsed"] = True
        stats["archives"] += 1
        for r in doc["items"][:5000]:
            if not isinstance(r, dict):
                continue
            name = str(r.get("handle") or "").lower()
            if name not in allowed:
                continue
            sid = identity(r.get("url"), name)
            body = r.get("text")
            if (not sid or sid != r.get("id") or _posted(sid) != r.get("created_at")
                    or not 0 <= now - _posted(sid) <= LIFE or not isinstance(body, str)
                    or len(body) > 50000 or re.match(r"\s*RT\s+@", body, re.I)
                    or any(r.get(k) for k in ("in_reply_to_status_id", "in_reply_to_status_id_str",
                                               "is_reply", "is_retweet", "retweeted_status"))
                    or len(normalized(body)) < 8):
                continue
            if sid in pool and pool[sid][:2] != (name, body):
                conflicts.add(sid)
            pool.setdefault(sid, (name, body, day))
    for sid in conflicts:
        pool.pop(sid, None)
        old.pop(sid, None)
    stats["discovered"] = len(pool)
    # First one recent post per author, then a second if there is capacity.
    selected, authors, backlog = [], set(), []
    for sid in sorted(pool, key=lambda k: (_posted(k) < now - 86400, pool[k][0] not in roster, -int(k))):
        name = pool[sid][0]
        (backlog if name in authors else selected).append(sid)
        authors.add(name)
    counts, kept = {}, []
    for sid in selected + backlog:
        name, body, day = pool[sid]
        if len(kept) >= INDEX_LIMIT:
            break
        if counts.get(name, 0) >= 2:
            continue
        item = old.get(sid)
        if item and (item["handle"].lower() != name or
                     not _matches(body, item["excerpt"])):
            invalid.add(sid)
            continue
        if item and now - _epoch(item["verified_at"]) < 21600:
            item = {k: v for k, v in item.items() if k != "stale"}
            stats["reused"] += 1
        else:
            if (sid in deferred or "embed" in resume or stats["requested"] + used >= LIMIT
                    or time.monotonic() >= deadline):
                continue
            query = urlencode({"url": "https://twitter.com/" + name + "/status/" + sid,
                               "omit_script": "true", "dnt": "true"})
            code, data = read("embed", "https://publish.x.com/oembed?" + query)
            stats["requested"] += 1
            check = oembed(code, data, name, sid, body)
            if not check["identity_match"]:
                if "embed" not in resume:
                    deferred[sid] = stamp(now + 10800)
                if code in (200, 404, 410):
                    invalid.add(sid)
                stats["rejected"] += 1
                continue
            raw = json.loads(data)["html"]
            snippet = plain(re.search(r"<p\b[^>]*>(.*?)</p>", raw, re.S | re.I).group(1))
            original = snippet
            snippet = re.sub(r"https?://\S+|pic\.twitter\.com/\S+", "", snippet).strip()
            n = min(24, len(normalized(body)))
            excerpt = snippet if n < 24 else " ".join(snippet.split()[:18])[:110]
            if (len(excerpt) > 110 or (n < 24 and original != snippet) or not _matches(body, excerpt)
                    or (n == 24 and not check["text_prefix_match"])):
                deferred[sid] = stamp(now + 10800)
                invalid.add(sid)
                stats["rejected"] += 1
                continue
            item = dict(id=sid, handle=name, url=f"https://x.com/{name}/status/{sid}",
                        published_at=stamp(_posted(sid)), verified_at=now_iso, excerpt=excerpt,
                        verification="x_oembed_author_id_prefix", archive_date=day, prefix_chars=n)
            stats["confirmed"] += 1
        kept.append(item)
        counts[name] = counts.get(name, 0) + 1
    # Never renew verification from a cache hit. Keep stale rows for inspection
    # only, within the original post lifetime, and never after an explicit mismatch.
    failed = {p["date"] for p in pages if not p["parsed"]}
    seen = {item["id"] for item in kept}
    for sid, item in old.items():
        if len(kept) >= INDEX_LIMIT:
            break
        if sid in invalid or sid in seen:
            continue
        if (not stats["archives"] or item.get("archive_date") in failed or sid in pool
                or ("archive" in resume and stats["archives"] < 2)):
            kept.append(dict(item, stale=True))
    stats["items"] = len(kept)
    stats["stale"] = sum(bool(i.get("stale")) for i in kept)
    fresh = stats["archives"] > 0
    partial = stats["archives"] != 2 or bool(resume) or bool(stats["stale"])
    return dict(schema_version=1, checked_at=now_iso, ok=fresh, partial=partial,
                deferred=deferred, hour_requests=used + stats["requested"],
                fetched_at=now_iso if fresh else prior.get("fetched_at"),
                archives=pages, retry_after=resume, stats=stats, items=kept,
                note="公开索引只提供线索。逐帖核对 X 嵌入页作者、帖号和开头。摘录不代表已核实帖内事实。")
