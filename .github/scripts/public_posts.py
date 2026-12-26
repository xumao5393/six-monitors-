"""Resolve published status permalinks. Never consume probe data or search results."""
from datetime import datetime, timedelta, timezone
import base64
import json
import re
import time
from urllib.parse import urlencode

from x_compare import POST, identity, normalized, oembed, plain, request, stamp

ARCHIVE = "https://raw.githubusercontent.com/siweimidu/ai-daily-xmon/main/report/out/wall-"
CONTENTS = "https://api.github.com/repos/siweimidu/ai-daily-xmon/contents/"
# Public JSON used by siweimidu/ai-daily-xmon's GitHub Pages live.html.
# Never send the roster to this service. Match links locally.
LIVE_URL = "https://ai-xmon-b-0.aixmon-b352.workers.dev/api/live?limit=300&f=all"
PRIMARY_URL = "https://ai-xmon-0.352388732.workers.dev/api/live?limit=300&f=all"
LIVE_INTERVAL = 210
SUPPLEMENTS = {
    "signal": "https://raw.githubusercontent.com/Benboerba620/ai-signal/main/feeds/feed-x.json",
    "relay": "https://raw.githubusercontent.com/kekekeainie-pixel/ai-news-relay/main/data/latest.json",
}
PROJECTS = frozenset(("vllm_project langchain fireworksai_hq heygen nousresearch "
                      "sourcegraph openclaw nebiusai hume_ai qualcomm amd databricks "
                      "huggingpapers natolambert sgl_project ollama mistralai aiatmeta "
                      "qwenlm deepseek_ai zhipuai minimax_ai kimi_moonshot moonshotai "
                      "xai grok perplexity_ai cursor_ai github copilotkit langgraph "
                      "elevenlabsio stabilityai runwayml togethercompute nvidia nvidiaai "
                      "googleai googleresearch anthropicai claudeai openaidevs opencua "
                      "aravsrinivas sundarpichai satyanadella gregisenberg goodside "
                      "mattshumer_ jiqizhixin theaigrid scaling01 venturetwins "
                      "andrewcurran_ thsottiaux xudong07452910 koltregaskes "
                      "brianroemmele teortaxestex kimmonismus nooriefyi "
                      "alibaba_qwen alibaba_cloud minimax__ai zai_org baidu_inc tencenthunyuan "
                      "swyx bcherny alexalbert__ rauchg amandaaskell jietang openbmb "
                      "arena valsai epochairesearch sakanaailabs claudedevs replit "
                      "fal kling_ai cognition cohere comfyui n8n_io metr_evals "
                      "thinkymachines coreweave llama_index openai").split())
LIMIT = 16
HOURLY_LIMIT = 32
INDEX_LIMIT = 60
LIFE = 36 * 3600
TOPICAL = {"elonmusk", "scobleizer", "sawyermerritt", "rainmaker1973"}
TECH = re.compile(r"\b(?:ai|agi|grok\w*|xai|llms?|openai|claude|codex|chatgpt|gemini|"
                  r"robot\w*|spacex|starship|optimus|fsd|gpu\w*|nvidia|tesla|inference|agents?|"
                  r"computer[s]?|speech recognition|voice (?:mode|model|assistant)|"
                  r"software|open source|machine learning|autonomous|humanoid\w*)\b", re.I)


def _epoch(value):
    try:
        dt = datetime.fromisoformat(value)
        return int(dt.timestamp()) if dt.tzinfo is not None else 0
    except (ValueError, TypeError, OverflowError, OSError):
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


def _ordered(pool, roster, now):
    """One turn per author in each age band. Alternate publishers and projects."""
    first = set()
    buckets = {}
    for sid in sorted(pool, key=int, reverse=True):
        name = pool[sid][0]
        age = now - _posted(sid)
        band = 0 if age <= 3600 else 1 if age <= 21600 else 2 if age <= 86400 else 3
        only_link = pool[sid][1] is None
        pair = buckets.setdefault((band, only_link, name in first), ([], []))
        pair[int(name not in roster)].append(sid)
        if not only_link:
            first.add(name)
    for key in sorted(buckets):
        groups = buckets[key]
        # Start with the freshest record in the band, then alternate origins.
        groups = sorted(groups, key=lambda rows: -int(rows[0]) if rows else 0)
        for i in range(max(map(len, groups))):
            for group in groups:
                if i < len(group):
                    yield group[i]


def _media(row, sid):
    """Only pass through known public previews alongside verified permalinks."""
    images = row.get("images")
    if not isinstance(images, list):
        return []
    allowed = (r"https://pub-0708f297139a4d9a96070f16eb21ca4f\.r2\.dev/media/"
               r"\d{4}/\d{2}/\d{2}/" + sid + r"/(?:image|thumb)_\d+\.(?:jpg|png|webp)")
    result = []
    for url in images[:4]:
        if not isinstance(url, str):
            continue
        if (re.fullmatch(allowed, url) or
                re.fullmatch(r"https://pbs\.twimg\.com/media/[a-zA-Z0-9_-]{5,48}\.(?:jpg|jpeg|png|webp)", url)):
            result.append(dict(type="image", kind="post_preview", url=url, rights="unverified",
                               origin="public_index", check_with_original=True))
    return result[:2]


def _eligible(rows, allowed, now, previews=None):
    for r in rows:
        if not isinstance(r, dict):
            continue
        name = str(r.get("handle") or "").lower()
        if name not in allowed or str(r.get("monitored") or name).lower() != name:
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
        if name in TOPICAL and not TECH.search(re.sub(r"https?://\S+", "", body)):
            continue
        if previews is not None and (assets := _media(r, sid)):
            previews.setdefault(sid, assets)
        yield sid, name, body


def _supplement(key, data, now):
    """Read public snapshots only. Never infer a tweet date from publication of a feed."""
    doc = json.loads(data)
    if not isinstance(doc, dict):
        raise ValueError
    batch = _epoch(doc.get("generated_at"))
    if not 0 <= now - batch <= LIFE:
        raise ValueError
    groups = doc.get("x" if key == "signal" else "items")
    if not isinstance(groups, list) or len(groups) > 2000:
        raise ValueError
    rows = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        if key == "signal":
            handle = group.get("handle")
            items = group.get("tweets")
        else:
            owner = re.fullmatch(r"X @([a-zA-Z0-9_]{1,15})", str(group.get("source")))
            if not owner:
                continue
            handle, items = owner[1], [group]
        if not isinstance(handle,str) or not isinstance(items,list):
            continue
        for item in items[:100]:
            if not isinstance(item,dict):
                continue
            sid = identity(item.get("url"),handle)
            if not sid or (item.get("id") is not None and item["id"] != sid):
                continue
            when = _epoch(item.get("created_at")) if key=="signal" else item.get("ts")
            text = item.get("text" if key=="signal" else "desc")
            if (type(when) is not int or when > batch or not isinstance(text,str)
                    or text.lstrip().startswith("@")):
                continue
            rows.append(dict(item, handle=handle, id=sid, text=text, created_at=when))
    return rows, stamp(batch)


def collect(sources, prior, now_iso, get=request, leads=None, live=False, fast=False, supplements=False,
            author_result=None):
    """Only confirm individual discovered posts. Stop on explicit access denial."""
    now = _epoch(now_iso)
    base = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).date()
    roster = {str(s.get("handle")).lower() for s in sources if s.get("handle")
              and s.get("group") in ("ai_first", "ai_creators", "industry_data_cn")}
    excluded = {str(s.get("handle")).lower() for s in sources if s.get("group") == "media_caution"}
    from news_wires import WATCH_HANDLES
    allowed = (roster | PROJECTS | TOPICAL | WATCH_HANDLES) - excluded
    old = {r["id"]: r for r in prior.get("items", [])
           if _cacheable(r, now) and r["handle"].lower() in allowed}
    deferred = {sid: until for sid, until in (prior.get("deferred") or {}).items()
                if re.fullmatch(r"[1-9][0-9]{14,19}", sid) and now < _epoch(until) <= now + 10800}
    invalid = set()
    stats = dict(archives=0, discovered=0, requested=0, confirmed=0, reused=0, rejected=0)
    pages, pool, conflicts = [], {}, set()
    resume = {k: v for k, v in (prior.get("retry_after") or {}).items()
              if k in ("archive", "embed", "live", "supplement", "resets", "watch") and _epoch(v) > now}
    # Manual reruns in the same hour must not multiply the request budget.
    last = _epoch(prior.get("checked_at"))
    previous = prior.get("hour_requests", (prior.get("stats") or {}).get("requested", 0))
    used = max(0, previous) if last // 3600 == now // 3600 and type(previous) is int else 0
    link_used = prior.get("hour_link_requests")
    link_used = max(0, link_used) if used and type(link_used) is int else 0
    deadline = time.monotonic() + 40

    def read(service, url):
        if service in resume or time.monotonic() >= deadline:
            return 0, b""
        code, data = get(url)
        if code in (401, 403, 429):
            resume[service] = stamp(now + (6 if code == 429 else 24) * 3600)
        return code, data

    live_info = dict(state="disabled")
    live_ids = set()
    previews = {}
    if live:
        previous_live = prior.get("live") or {}
        if "live" in resume:
            live_info = dict(state="backoff")
        elif ("streams" in previous_live and
              0 <= now - _epoch(previous_live.get("checked_at")) < LIVE_INTERVAL):
            live_info = dict(previous_live, reused=True)
        else:
            streams = {}
            for key, url in (("b", LIVE_URL), ("a", PRIMARY_URL)):
                if "live" in resume:
                    break
                code, data = read("live", url)
                info = streams[key] = dict(http=code, ok=False)
                if code != 200:
                    continue
                try:
                    doc = json.loads(data)
                    if (not isinstance(doc, dict) or doc.get("ok") is not True
                            or not isinstance(doc.get("items"), list) or len(doc["items"]) > 300):
                        raise ValueError
                    found = set()
                    raw = [r["created_at"] for r in doc["items"] if isinstance(r,dict)
                           and type(r.get("created_at")) is int and 0 < r["created_at"] <= now]
                    info.update(latest_raw_at=stamp(max(raw)) if raw else None,
                                raw_within_1h=sum(now-t<=3600 for t in raw))
                    for sid, name, body in _eligible(doc["items"], allowed, now, previews):
                        if sid in pool and pool[sid][:2] != (name, body):
                            conflicts.add(sid)
                        pool[sid] = (name, body, None)
                        live_ids.add(sid)
                        found.add(sid)
                    info.update(ok=True, received=len(doc["items"]), matched=len(found),
                                latest_at=stamp(_posted(max(found, key=int))) if found else None)
                except (ValueError, RecursionError):
                    info["parse_error"] = True
            clean = live_ids - conflicts
            good = sum(s["ok"] for s in streams.values())
            live_info = dict(state=("ok" if clean else "empty") if good else "unavailable",
                             checked_at=now_iso, streams=streams, partial=good<2,
                             received=sum(s.get("received",0) for s in streams.values()),
                             matched=len(clean), latest_at=stamp(_posted(max(clean,key=int))) if clean else None)

    for day in (() if fast else (base, base - timedelta(days=1))):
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
        for sid, name, body in _eligible(doc["items"][:5000], allowed, now, previews):
            if sid in pool and pool[sid][:2] != (name, body):
                conflicts.add(sid)
            pool[sid] = (name, body, day)
    extra, origins = {}, {}
    if supplements and not fast:
        for key, url in SUPPLEMENTS.items():
            if "supplement" in resume or "archive" in resume:
                break
            code, data = read("supplement",url)
            info = extra[key] = dict(http=code,ok=False)
            if code != 200:
                continue
            try:
                candidates, generated = _supplement(key,data,now)
            except (ValueError,RecursionError):
                continue
            info.update(ok=True,generated_at=generated,matched=0,added=0)
            for sid,name,body in _eligible(candidates,allowed,now):
                info["matched"] += 1
                if sid in pool:
                    other, original, _ = pool[sid]
                    # A short archive may truncate a longer post. Never let a
                    # disagreement replace the original or confer verification.
                    if other != name or not _matches(original,body):
                        conflicts.add(sid)
                    continue
                pool[sid] = (name,body,None)
                origins[sid] = key
                info["added"] += 1
    wires = {}
    wire_ids = set()
    if author_result is not None:
        from news_wires import collect as read_wires
        def wire_get(key,url):
            if key=="watch" and ("archive" in resume or "supplement" in resume):
                return 0,b""
            return read(key,url)
        wire_rows,wires=read_wires(wire_get,now,_epoch)
        for key, candidate in wire_rows:
            for sid,name,body in _eligible([candidate],allowed,now):
                if key=="watch" and name not in roster and not TECH.search(re.sub(r"https?://\S+", "", body)):
                    continue
                wire_ids.add(sid)
                if sid in pool:
                    other,original,_=pool[sid]
                    if other!=name or not _matches(original,body):
                        conflicts.add(sid)
                    continue
                pool[sid]=(name,body,None)
                origins[sid]=key
    # Independent subscriptions run alongside the aggregate requests. Never
    # persist unverified text. Truncated copies often have different suffixes.
    authors = {}
    if author_result is not None:
        started = time.monotonic()
        try:
            candidates,authors = author_result()
        except Exception:
            candidates,authors = [],dict(prior.get("authors",{}),state="failed",batch={})
        deadline += time.monotonic()-started
        matched, added = set(), set()
        for sid,name,body in _eligible(candidates,roster-excluded,now):
            matched.add(sid)
            if sid in pool:
                other,original,_ = pool[sid]
                if name != other or not _matches(original,body):
                    conflicts.add(sid)
                continue
            pool[sid]=(name,body,None)
            origins[sid]="author_rss"
            added.add(sid)
        eligible = matched-conflicts
        # Count reference posts without publishing unverified text or links.
        from x_metrics import fingerprint
        authors["reference"] = {fingerprint(sid):_posted(sid) for sid in sorted(eligible)
                                if now-_posted(sid)<=86400}
        authors.update(matched=len(eligible),added=len(added-conflicts),
                       latest_at=stamp(max(map(_posted,eligible))) if eligible else None)
    for sid in conflicts:
        pool.pop(sid, None)
        old.pop(sid, None)
    stats["discovered"] = len(pool)
    # A live window can slide forward within six hours. Preserve already
    # checked items in normal chronological order without renewing their TTL.
    for sid, item in old.items():
        if (sid not in pool and (fast or item.get("discovery") in SUPPLEMENTS or item.get("discovery") in ("author_rss","resets","watch")
                                or (not item.get("archive_date") and item.get("discovery")=="public_live"))
                and valid(item, now) and sid not in deferred):
            pool[sid] = (item["handle"], item["excerpt"], item.get("archive_date"))
    # Include retained live discoveries when reusing this hour's live response.
    latest_discovered = stamp(_posted(max(pool, key=int))) if pool else None
    # Origin-only links have no independent body. They can never enter items.
    # Cap their share of the same request budget, and skip all out-of-scope handles.
    owner_only, checks = {}, []
    for url in (leads or [])[:500]:
        match = POST.fullmatch(str(url).strip())
        if not match:
            continue
        name, sid = match.group(1).lower(), match.group(2)
        if (name not in allowed or name in TOPICAL or sid in pool or sid in conflicts or sid in old
                or not 0 <= now - _posted(sid) <= LIFE):
            continue
        if sid in owner_only and owner_only[sid][0] != name:
            conflicts.add(sid)
            owner_only.pop(sid)
        else:
            owner_only[sid] = (name, None, None)
    past_checks = {}
    for item in prior.get("link_checks", []):
        if not isinstance(item, dict):
            continue
        sid = item.get("id")
        if (isinstance(sid, str) and sid in owner_only and owner_only[sid][0] == item.get("handle")
                and identity(item.get("url"), item["handle"]) == sid
                and item.get("verification") == "x_oembed_author_id"
                and 0 <= now - _epoch(item.get("verified_at")) < 21600):
            past_checks[sid] = item
    counts, kept, displaced = {}, [], set()
    link_requests = 0
    order = list(_ordered({**pool, **owner_only}, roster, now))
    # Give each currently unrepresented roster account a chance before
    # older project backfill. Keep the first hour in chronological bands.
    covered_before = {r["handle"] for r in old.values() if valid(r,now)}
    backfilled = set()
    waiting = set((prior.get("authors") or {}).get("waiting", ())) & roster
    waiting.difference_update(authors.get("batch",{}))
    # Allocate the first usable post of every roster member before filling the
    # index with repeats. Keep breaking news in front even when the index is full.
    first = {}
    for sid in order:
        if sid in pool and sid not in deferred:
            first.setdefault(pool[sid][0], sid)
    def priority(sid):
        if now - _posted(sid) <= 3600:
            if (author_result is not None and sid in pool and pool[sid][0] in roster
                    and first.get(pool[sid][0]) == sid):
                return -1
            return 0
        if sid in pool:
            name = pool[sid][0]
            if first.get(name) == sid:
                if name in roster:
                    return 2 if name in covered_before else 1
                return 3
        return 4
    for sid in sorted(order, key=priority):
        name, body, day = pool.get(sid) or owner_only[sid]
        if body is None:
            if sid in past_checks:
                checks.append(past_checks[sid])
                continue
            if link_requests + link_used >= 2:
                continue
        if len(kept) >= INDEX_LIMIT:
            break
        if counts.get(name, 0) >= 2:
            # Two newer verified posts replaced this author's older entry.
            # This is normal rotation, not a failed refresh or stale fallback.
            displaced.add(sid)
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
            # Keep eight slots available for breaking posts, even after backfill.
            recent = now - _posted(sid) <= 3600
            # A rotating subscription may not be seen again for several hours.
            # After breaking posts, use at most two spare lookups for distinct
            # missing roster authors, never for an owner-only link.
            fill = fast and not recent
            # Save capacity for late arrivals. A whole archive should never
            # exhaust the hourly budget in the first few minutes.
            paced_limit = HOURLY_LIMIT - (0 if recent else 8)
            if author_result is not None and not recent:
                paced_limit = min(paced_limit, 8 + (now%3600)//180)
            if (author_result is not None and recent and name not in roster
                    and now%3600<3000):
                paced_limit = min(paced_limit,HOURLY_LIMIT-4)
            exhausted = (stats["requested"] + used >= paced_limit
                         or stats["requested"] >= (6 if fast else LIMIT)
                         or (fill and len(backfilled) >= 2))
            if exhausted:
                if name in roster and body and sid not in deferred:
                    waiting.add(name)
                continue
            if fill and (name not in roster or name in covered_before or counts.get(name)
                         or body is None or name in backfilled):
                continue
            if sid in deferred or "embed" in resume or time.monotonic() >= deadline:
                continue
            query = urlencode({"url": "https://twitter.com/" + name + "/status/" + sid,
                               "omit_script": "true", "dnt": "true"})
            code, data = read("embed", "https://publish.x.com/oembed?" + query)
            if fill:
                backfilled.add(name)
                stats["roster_backfill_requests"] = len(backfilled)
            stats["requested"] += 1
            check = oembed(code, data, name, sid, body or "")
            if body is None:
                link_requests += 1
            if not check["identity_match"]:
                reason = "identity" if code==200 else "http_"+str(code)
                failures=stats.setdefault("failure_counts",{})
                failures[reason]=failures.get(reason,0)+1
                if "embed" not in resume:
                    transient = recent and code in (0, 500, 502, 503, 504)
                    deferred[sid] = stamp(now + (1200 if transient else 10800))
                if code in (200, 404, 410):
                    invalid.add(sid)
                stats["rejected"] += 1
                continue
            if body is None:
                checks.append(dict(id=sid, handle=name, url=f"https://x.com/{name}/status/{sid}",
                                   published_at=stamp(_posted(sid)), verified_at=now_iso,
                                   verification="x_oembed_author_id"))
                continue
            raw = json.loads(data)["html"]
            snippet = plain(re.search(r"<p\b[^>]*>(.*?)</p>", raw, re.S | re.I).group(1))
            original = snippet
            snippet = re.sub(r"https?://\S+|pic\.twitter\.com/\S+", "", snippet).strip()
            n = min(24, len(normalized(body)))
            excerpt = snippet if n < 24 else " ".join(snippet.split()[:18])[:110]
            # A terminal X photo link is not part of the short caption. Other
            # URLs, altered words, case or punctuation still fail closed.
            caption = re.sub(r"\s+pic\.twitter\.com/[a-zA-Z0-9]+$", "",original)
            if (len(excerpt) > 110 or (n < 24 and caption != snippet) or not _matches(body, excerpt)
                    or (n == 24 and not check["text_prefix_match"])):
                failures=stats.setdefault("failure_counts",{})
                failures["text"]=failures.get("text",0)+1
                deferred[sid] = stamp(now + 10800)
                invalid.add(sid)
                stats["rejected"] += 1
                continue
            item = dict(id=sid, handle=name, url=f"https://x.com/{name}/status/{sid}",
                        published_at=stamp(_posted(sid)), verified_at=now_iso, excerpt=excerpt,
                        verification="x_oembed_author_id_prefix", archive_date=day, prefix_chars=n)
            if sid in live_ids:
                item["discovery"] = "public_live"
            elif sid in origins:
                item["discovery"] = origins[sid]
            stats["confirmed"] += 1
        if day:
            item = dict(item, archive_date=day)
        if previews.get(sid):
            item = dict(item, media=previews[sid])
        kept.append(item)
        counts[name] = counts.get(name, 0) + 1
    # Never renew verification from a cache hit. Keep stale rows for inspection
    # only, within the original post lifetime, and never after an explicit mismatch.
    failed = {p["date"] for p in pages if not p["parsed"]}
    seen = {item["id"] for item in kept}
    for sid, item in old.items():
        if len(kept) >= INDEX_LIMIT:
            break
        if sid in invalid or sid in seen or sid in displaced:
            continue
        if (not stats["archives"] or item.get("archive_date") in failed or sid in pool
                or ("archive" in resume and stats["archives"] < 2)):
            kept.append(dict(item, stale=True))
    stats["items"] = len(kept)
    stats["stale"] = sum(bool(i.get("stale")) for i in kept)
    fresh = (stats["archives"] > 0 or bool(authors.get("matched")) or bool(wire_ids-conflicts)
             or (live_info["state"] in ("ok","empty") and not live_info.get("reused")))
    partial = ((not fast and stats["archives"] != 2) or bool(resume) or bool(stats["stale"]) or bool(live_info.get("partial"))
               or live_info["state"] not in ("disabled", "ok", "empty"))
    active = [r for r in kept if valid(r, now)]
    latest = max((_posted(r["id"]) for r in active), default=None)
    stats.update(link_requested=link_requests, link_only=len(checks),
                 conflicts=len(conflicts), authors_within_1h=len({r["handle"] for r in active if now-_posted(r["id"])<=3600}),
                 within_15m=sum(now-_posted(r["id"])<=900 for r in active),
                 live_verified=sum(r.get("discovery") == "public_live" for r in active),
                 latest_verified_post_at=stamp(latest) if latest else None,
                 latest_post_age_seconds=now - latest if latest else None,
                 within_1h=sum(now - _posted(r["id"]) <= 3600 for r in active))
    covered = {r["handle"] for r in active}
    discovered = {value[0] for value in pool.values()}
    # Keep out-of-window activity separate. A successfully read timeline
    # is not a verified post, and silence in the index is not inactivity.
    history=authors.get("history",{})
    authors["waiting"] = sorted(n for n in waiting-covered
                                if history.get(n,{}).get("state")=="ok"
                                and 0 <= now//3600-history[n]["at"]//3600 <= 1)
    reviewed={n for n in roster if history.get(n,{}).get("state")=="ok"
              and 0<=now-history[n]["at"]<=21600}
    old_only={n for n in reviewed-discovered if 0<_epoch(history[n].get("latest_at"))<now-LIFE}
    authors["reviewed_6h"]=len(reviewed)
    authors["older_only"]=sorted(old_only)
    authors["no_current_evidence"]=sorted(roster-discovered-old_only)
    newest_wire=max(map(_posted,wire_ids-conflicts),default=0)
    newest_live = max(_epoch(live_info.get("latest_at")),_epoch(authors.get("latest_at")),newest_wire)
    stats["wire_verified"]=sum(r.get("discovery") in ("resets","watch") for r in active)
    stats["latest_live_candidate_at"] = stamp(newest_live) if newest_live else None
    stats["author_rss_verified"] = sum(r.get("discovery")=="author_rss" for r in active)
    stats["live_latest_age_seconds"] = now - newest_live if newest_live else None
    stats["newest_checked_lag_seconds"] = max(0, newest_live - latest) if newest_live and latest else None
    stats["supplement_failures"] = [k for k,v in extra.items() if not v["ok"]]
    stats["supplement_verified"] = sum(r.get("discovery") in SUPPLEMENTS for r in active)
    coverage = dict(status="empty" if not latest else "within_1h" if stats["within_1h"] else "older_only",
                    roster_total=len(roster), roster_verified=len(covered & roster),
                    roster_discovered=len(discovered & roster), roster_unverified=sorted((discovered & roster)-covered),
                    project_verified=len(covered - roster), handles=sorted(covered),
                    latest_discovered_at=latest_discovered)
    return dict(schema_version=1, checked_at=now_iso, ok=fresh, partial=partial, mode="fast" if fast else "full",
                deferred=deferred, hour_requests=used + stats["requested"],
                hour_link_requests=link_used + link_requests,
                fetched_at=now_iso if fresh else prior.get("fetched_at"),
                archives=pages, live=live_info, authors=authors, wires=wires, supplements=extra, link_checks=checks, coverage=coverage,
                retry_after=resume, stats=stats, items=kept,
                note="items 核对 X 嵌入页作者、帖号与正文前缀。stale 排除，link_checks 只核对作者和帖号。帖内事实另行核实。")
