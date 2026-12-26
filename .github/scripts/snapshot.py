#!/usr/bin/env python3
"""Snapshot pipeline for the six-monitors repo.

Runs in GitHub Actions (see .github/workflows/snapshot.yml) every hour.
Fetches public sources server-side with curl-equivalent HTTP (no CORS in a
runner), writes monitors/data/*.json, and on any source failure KEEPS the
last successful content for that source, marking it ok:false. Two times are
kept apart on purpose: fetched_at = when fresh data last landed (never moves
on a failed run), checked_at = when this run last tried. Never writes
secrets to any file.

Sources (all curl-verified 2026-11-09, see audit doc):
  hot.json    Weibo intl weibointl.api.weibo.cn + Douyin iesdouyin hotsearch
              (+ Bilibili ranking, Zhihu recorded as 401/unavailable)
              + Baidu realtime board + Toutiao hot board + X US trends
              (trends24.in HTML parse). Per-platform circuit breaker
              (3 consecutive failures -> cool down with backoff, probe once
              when due; never a permanent skip) and audit
              (0 items or >80% collapse vs last round -> keep last good).
  ph.json     Product Hunt Atom feed producthunt.com/feed (no votes in RSS)
  trends.json Google Trends NEW rss https://trends.google.com/trending/rss
              geo=US/HK/TW only — geo=CN returns 400, NEVER use it
  prices.json OpenRouter /api/v1/models + models.dev api.json
              (models.dev /api/v1/models is dead, 302; api.json is live;
               Anthropic id is hyphenated: claude-opus-5-5)
  oss.json    GitHub Core API /repos/{full} for the 24-repo whitelist
              (GITHUB_TOKEN via Authorization header for rate limits)
"""
import json
import tempfile
import time
import os
import re
import html
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta

BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
DATA = os.path.join(BASE, "monitors", "data")
LIVE_ENRICHMENT = False
UA = {"User-Agent": "Mozilla/5.0 (six-monitors snapshot; +https://github.com/xumao5393/six-monitors-)"}
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "")

NOW_UTC = datetime.now(timezone.utc)
CST = timezone(timedelta(hours=8))
FETCHED_AT = NOW_UTC.strftime("%Y-%m-%dT%H:%M:%SZ")
FETCHED_CST = NOW_UTC.astimezone(CST).strftime("%Y-%m-%d %H:%M:%S CST")
TODAY = NOW_UTC.astimezone(CST).strftime("%Y-%m-%d")  # Beijing date key
DAY = 86400


def _fetch_once(url, timeout, h):
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        # Some block pages (Reddit's 403) cut the connection mid-body and
        # e.read() raises IncompleteRead — the status is what callers need.
        try:
            return e.code, e.read()
        except Exception:
            return e.code, b""
    except Exception:
        return None, b""


def fetch(url, timeout=25, headers=None):
    """Return (http_status, bytes) or (None, b'') on network failure.
    One retry after 3 s on network failure / 429 / 5xx: a single transient
    blip (seen 2026-11-09 on 2 of 24 GitHub repos) used to cost the whole
    day's history row."""
    h = dict(UA)
    if headers:
        h.update(headers)
    st, body = _fetch_once(url, timeout, h)
    if st is None or st == 429 or st >= 500:
        time.sleep(3)
        st, body = _fetch_once(url, timeout, h)
    return st, body


def load_old(name):
    try:
        with open(os.path.join(DATA, name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def time_fields(old, any_fresh):
    """Split the two times GPT caught being conflated: fetched_at is when
    fresh data last landed (it must NOT move on a failed run, or old data
    looks new); checked_at is when this run last tried. On a first run with
    no old file, both are now."""
    if isinstance(old, dict) and old.get("fetched_at"):
        last_ok, last_ok_cst = old["fetched_at"], old.get("fetched_at_cst", "")
    else:
        last_ok, last_ok_cst = FETCHED_AT, FETCHED_CST
    return {"fetched_at": FETCHED_AT if any_fresh else last_ok,
            "fetched_at_cst": FETCHED_CST if any_fresh else last_ok_cst,
            "checked_at": FETCHED_AT, "checked_at_cst": FETCHED_CST}


def save(name, obj):
    os.makedirs(DATA, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".snapshot-", dir=DATA)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2, allow_nan=False)
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(DATA, name))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    print(f"wrote {name} ok={obj.get('ok')}")


def prune_history(hist, days=30):
    """hist: {YYYY-MM-DD: {...}} — keep last `days` entries."""
    if not isinstance(hist, dict):
        return {}
    cutoff = (NOW_UTC.astimezone(CST) - timedelta(days=days)).strftime("%Y-%m-%d")
    return {k: v for k, v in sorted(hist.items()) if k >= cutoff}


DELTA_7D_TOLERANCE = timedelta(hours=36)


def _obs_points(hist, name):
    """Normalise history into [(datetime|None, label, value)] points.

    Preferred shape (new): a list of timestamped observations
    [{"at": "2026-12-18T11:07:00Z", "stars": {name: value}}, ...]
    (a flat {name: value} observation is also accepted).
    Legacy shape: {YYYY-MM-DD: {name: value}} — date only, no time of
    day was recorded, so the point carries label=date and dt=None and
    is matched by calendar distance, never presented as an exact time.
    """
    points = []
    if isinstance(hist, dict) and isinstance(hist.get("observations"), list):
        hist = hist["observations"]
    if isinstance(hist, list):
        for obs in hist:
            if not isinstance(obs, dict):
                continue
            at = obs.get("at") or obs.get("fetched_at") or ""
            dt = _parse_ts(at) if isinstance(at, str) else None
            if dt is None and isinstance(at, str):
                try:
                    dt = datetime.fromisoformat(at.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                except ValueError:
                    dt = None
            values = obs.get("stars") or obs.get("values") or obs
            if dt is not None and isinstance(values, dict) and name in values:
                points.append((dt, at, values[name]))
    elif isinstance(hist, dict):
        for date_str in sorted(hist):
            base = hist[date_str]
            if isinstance(base, dict) and name in base:
                try:
                    datetime.strptime(date_str, "%Y-%m-%d")
                except ValueError:
                    continue
                points.append((None, date_str, base[name]))
    return points


def delta_7d_info(hist, name, current, now=None):
    """True 7-day delta: baseline = observation closest to now-7d.

    The old code took the EARLIEST entry >=6 days old, so as history
    accumulated the 'weekly' delta silently stretched to 2-4 weeks.
    Now: pick the point nearest to exactly 7 days ago; if the nearest
    point is more than +/-36h from that target there is no honest
    weekly baseline and we return None instead of a pseudo-weekly
    number. Returns {delta, baseline_at, interval_hours} where
    interval_hours is the real elapsed interval (None for legacy
    date-only baselines, whose time of day was never recorded)."""
    now = now or NOW_UTC
    target = now - timedelta(days=7)
    best = None  # (distance, dt, label, value)
    for dt, label, value in _obs_points(hist, name):
        if dt is not None:
            dist = abs(dt - target)
        else:
            # Legacy date-only: distance from target's CST calendar date.
            d = datetime.strptime(label, "%Y-%m-%d").date()
            dist = timedelta(days=abs((target.astimezone(CST).date() - d).days))
        if best is None or dist < best[0]:
            best = (dist, dt, label, value)
    if best is None or best[0] > DELTA_7D_TOLERANCE:
        return None
    _, dt, label, value = best
    return {"delta": current - value,
            "baseline_at": label,
            "interval_hours": round((now - dt).total_seconds() / 3600, 1) if dt else None}


def delta_7d(hist, name, current, now=None):
    """7-day delta as a plain number (existing callers/Space field), or
    None when no baseline exists within +/-36h of 7 days ago.
    See delta_7d_info for the baseline time and real interval."""
    info = delta_7d_info(hist, name, current, now=now)
    return info["delta"] if info else None


def prune_observations(obs, days=35):
    """Keep timestamped observations from the last `days` days."""
    if not isinstance(obs, list):
        return []
    cutoff = NOW_UTC - timedelta(days=days)
    kept = []
    for o in obs:
        if not isinstance(o, dict):
            continue
        dt = _parse_ts(o.get("at") or "")
        if dt is not None and dt >= cutoff:
            kept.append(o)
    return kept[-24 * (days + 1):]


# ---------------------------------------------------------------- hot.json
BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"}

# --- circuit breaker: per-platform consecutive-failure counter --------------
# State lives in monitors/data/<platform>.state.json, read/written by this
# script only. The workflow commits monitors/data/*.json, so the counter
# survives across runs. Three states: normal (request every run), cooling
# (3+ consecutive failures -> skip until next_probe_at), probe (when the
# probe time is due, allow exactly one attempt; success clears the counter,
# failure re-cools with a growing backoff, capped at 8h). The old code
# returned early on every round once tripped, with no probe time at all, so
# a tripped source was skipped forever unless something reset the file.
# State is written only when it changes, so a healthy run that changes
# nothing does not create an empty snapshot commit.
CB_THRESHOLD = 3
CB_PROBE_HOURS = (1, 2, 4, 8)  # backoff after the trip, capped at 8h


def _cb_path(name):
    return os.path.join(DATA, name + ".state.json")


def _parse_ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def cb_state(name):
    try:
        with open(_cb_path(name), encoding="utf-8") as f:
            s = json.load(f)
            return {"failures": int(s.get("failures", 0) or 0),
                    "next_probe_at": s.get("next_probe_at")}
    except Exception:
        return {"failures": 0, "next_probe_at": None}


def cb_write(name, failures, next_probe_at=None):
    old = cb_state(name)
    if old["failures"] == failures and old.get("next_probe_at") == next_probe_at:
        return  # unchanged: no write, no empty commit
    try:
        os.makedirs(DATA, exist_ok=True)
        with open(_cb_path(name), "w", encoding="utf-8") as f:
            json.dump({"platform": name, "failures": failures,
                       "next_probe_at": next_probe_at,
                       "updated_at": FETCHED_AT}, f, ensure_ascii=False)
    except Exception:
        pass


def cb_record(name, ok):
    st = cb_state(name)
    if ok:
        cb_write(name, 0, None)
        return
    n = st["failures"] + 1
    if n >= CB_THRESHOLD:
        backoff = CB_PROBE_HOURS[min(n - CB_THRESHOLD, len(CB_PROBE_HOURS) - 1)]
        nxt = (NOW_UTC + timedelta(hours=backoff)).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        nxt = None
    cb_write(name, n, nxt)


def cb_tripped(name):
    return cb_state(name)["failures"] >= CB_THRESHOLD


def cb_probe_due(name):
    """True when a request may go out: not tripped, or tripped but the probe
    time has arrived. Old-format state files have no next_probe_at; treat
    them as due once so a legacy trip can recover."""
    st = cb_state(name)
    if st["failures"] < CB_THRESHOLD:
        return True
    nxt = _parse_ts(st.get("next_probe_at") or "")
    if nxt is None:
        return True
    return NOW_UTC >= nxt


def cb_skipped(old_entry, name):
    st = cb_state(name)
    return dict(old_entry or {"ok": False, "items": []}, ok=False, http=0,
                error=f"熔断冷却中，连续失败 {st['failures']} 次，下次试探 "
                      f"{st.get('next_probe_at') or '待定'}")


def audit_collapse(items, old_items):
    """None if fine; error string if items collapsed >80% vs old (old >= 10)."""
    if old_items and len(old_items) >= 10 and len(items) < len(old_items) * 0.2:
        return "条目暴跌疑似异常，已保留旧数据"
    return None


def hot_platform(name, old_entry, url, parse, headers=None):
    """One hot.json platform: breaker -> fetch -> parse -> audit -> record.
    Returns the platform entry (ok True on success, else old content ok False).
    A successful entry carries updated_at (last success time); a failed one
    keeps the old entry's updated_at, so pages can show old data with its
    real age instead of calling it 未获取 or pretending it is fresh."""
    if cb_tripped(name) and not cb_probe_due(name):
        return cb_skipped(old_entry, name)
    st, body = fetch(url, headers=headers)
    if st != 200:
        cb_record(name, False)
        return dict(old_entry or {"ok": False, "items": []}, ok=False, http=st or 0,
                    error=f"HTTP {st}" if st else "network failure")
    try:
        items = parse(body)
        if not items:
            raise ValueError("empty list")
        err = audit_collapse(items, (old_entry or {}).get("items", []))
        if err:
            raise ValueError("collapse")
        cb_record(name, True)
        return {"ok": True, "http": 200, "source": url, "items": items,
                "updated_at": FETCHED_AT, "updated_at_cst": FETCHED_CST}
    except Exception as e:
        cb_record(name, False)
        return dict(old_entry or {"ok": False, "items": []}, ok=False, http=st or 0,
                    error="空响应（列表为空）" if "empty" in str(e) else
                    ("条目暴跌疑似异常，已保留旧数据" if "collapse" in str(e)
                     else (str(e) or "parse failed")))


def _parse_weibo(body):
    data = json.loads(body).get("data", [])
    return [{"title": x["title"], "heat": x.get("number")} for x in data[:10]]


def _parse_douyin(body):
    data = json.loads(body).get("word_list", [])
    return [{"title": x["word"], "heat": x.get("hot_value")} for x in data[:10]]


def _parse_bili(body):
    data = json.loads(body).get("data", {}).get("list", [])
    return [{"title": x["title"], "category": x.get("tname")} for x in data[:10]]


def _parse_baidu(body):
    cards = json.loads(body).get("data", {}).get("cards", [])
    for c in cards:
        if c.get("component") == "hotList":
            return [{"title": x.get("word"), "heat": x.get("hotScore")}
                    for x in c.get("content", []) if x.get("word")][:10]
    return []


def _parse_toutiao(body):
    data = json.loads(body).get("data", [])
    return [{"title": x.get("Title"), "link": x.get("Url")} for x in data if x.get("Title")][:10]


X_US_NAV = {"Home", "United States", "Trends", "About", "Feedback", "Contact",
            "Terms", "Privacy", "X (Twitter)", "YouTube Trending Videos"}


def _parse_trends24(body):
    s = body.decode("utf-8", errors="ignore")
    pat = re.compile(r'<a[^>]*href="https://twitter\.com/search\?q=([^"]+)"[^>]*>(.*?)</a>', re.S)
    seen, out = set(), []
    for q, raw in pat.findall(s):
        term = html.unescape(re.sub(r"<[^>]+>", "", raw)).strip()
        if not term or term in X_US_NAV or len(term) < 2 or term in seen:
            continue
        seen.add(term)
        out.append({"title": term, "link": "https://twitter.com/search?q=" + q})
    return out[:15]


def build_hot():
    old = load_old("hot.json") or {}
    old_plats = old.get("platforms", {}) if isinstance(old, dict) else {}
    plats = {}
    plats["weibo"] = hot_platform("weibo", old_plats.get("weibo"),
        "https://weibointl.api.weibo.cn/portal.php?ct=feed&a=search_topic", _parse_weibo)
    plats["douyin"] = hot_platform("douyin", old_plats.get("douyin"),
        "https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/", _parse_douyin)
    # Zhihu — expected 401; record it, never invent items. No breaker here:
    # the 401 is a known permanent state, not a transient failure to rest from.
    # 2026-11-16: UA + Referer headers re-tested (curl), still 401 — throttle
    # the attempt to once every 6h (00/06/12/18 UTC) instead of every hour.
    zhihu_url = "https://www.zhihu.com/api/v3/feed/topstory/hot-lists/total?limit=10"
    if NOW_UTC.hour % 6 == 0:
        st, _ = fetch(zhihu_url, headers={**BROWSER_UA, "Referer": "https://www.zhihu.com/hot"})
        plats["zhihu"] = {"ok": False, "http": st or 0,
            "source": zhihu_url,
            "error": "401 身份未验证" if st == 401 else (f"HTTP {st}" if st else "network failure"), "items": []}
    else:
        prev = old_plats.get("zhihu") or {}
        plats["zhihu"] = dict(prev, ok=False, items=[],
            source=zhihu_url,
            error="本次未尝试（401 已知，每 6 小时试一次）", skipped=True)
    plats["bili"] = hot_platform("bili", old_plats.get("bili"),
        "https://api.bilibili.com/x/web-interface/ranking/v2?rid=0&type=all", _parse_bili,
        headers={"Referer": "https://www.bilibili.com/", **BROWSER_UA})  # 机器人 UA 会被 B 站返回 code -352
    plats["baidu"] = hot_platform("baidu", old_plats.get("baidu"),
        "https://top.baidu.com/api/board?platform=pc&tab=realtime", _parse_baidu,
        headers=BROWSER_UA)
    plats["toutiao"] = hot_platform("toutiao", old_plats.get("toutiao"),
        "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc", _parse_toutiao,
        headers=BROWSER_UA)
    plats["x_us"] = hot_platform("x_us", old_plats.get("x_us"),
        "https://trends24.in/united-states/", _parse_trends24,
        headers=BROWSER_UA)
    t = time_fields(old, any(p.get("ok") for p in plats.values()))
    save("hot.json", {
        "fetched_at": t["fetched_at"], "fetched_at_cst": t["fetched_at_cst"],
        "checked_at": t["checked_at"], "checked_at_cst": t["checked_at_cst"],
        "ok": bool(plats["weibo"]["ok"] and plats["douyin"]["ok"]),
        "source": "GitHub Actions snapshot (curl, server-side) — see .github/workflows/snapshot.yml; browser direct fetch is CORS-blocked",
        "platforms": plats,
        "browser": {"note": "浏览器直连：微博/抖音/B站/百度/头条均无 CORS 头，直连失败是预期；本文件为服务端 curl 快照，页面只读同域 JSON。知乎 curl 亦 401；X 美国趋势来自 trends24.in HTML 解析。"},
    })


# ---------------------------------------------------------------- ph.json
def build_ph():
    old = load_old("ph.json") or {}
    items, fresh, err = old.get("items", []), False, None
    st, body = fetch("https://www.producthunt.com/feed")
    if st == 200:
        try:
            ns = {"a": "http://www.w3.org/2005/Atom"}
            root = ET.fromstring(body)
            parsed = []
            for e in root.findall("a:entry", ns)[:15]:
                link = [l.get("href") for l in e.findall("a:link", ns) if l.get("rel") == "alternate"]
                content = e.find("a:content", ns)
                txt = re.sub(r"<[^>]+>", " ", html.unescape(content.text or "")) if content is not None else ""
                parsed.append({"title": (e.findtext("a:title", namespaces=ns) or "").strip(),
                               "link": link[0] if link else "",
                               "published": e.findtext("a:published", namespaces=ns),
                               "votes": None, "votes_note": "票数未获取（Product Hunt RSS 不含票数）",
                               "summary": re.sub(r"\s+", " ", txt).strip()[:200]})
            if not parsed:
                raise ValueError("empty feed")
            items, fresh = parsed, True
        except Exception:
            err = "parse failed"
    else:
        err = f"HTTP {st}" if st else "network failure"
    # failure: keep last successful items, mark ok:false; fetched_at stays at
    # the last success (see time_fields), it must not move on a failed run.
    t = time_fields(old, fresh)
    save("ph.json", {"fetched_at": t["fetched_at"], "fetched_at_cst": t["fetched_at_cst"],
                     "checked_at": t["checked_at"], "checked_at_cst": t["checked_at_cst"],
                     "ok": fresh,
                     "source": "https://www.producthunt.com/feed",
                     "note": "RSS 无 CORS，浏览器必失败；本文件为服务端 curl 快照。票数 RSS 不提供，一律未获取，不编造。"
                             if fresh else "本次抓取失败，保留上次成功内容；票数 RSS 不提供，一律未获取。",
                     "error": err,
                     "items": items})


# ---------------------------------------------------------------- trends.json
def parse_trends_rss(body):
    root = ET.fromstring(body)
    out = []
    for it in root.findall(".//item")[:10]:
        traffic = None
        for ch in it:
            if ch.tag.endswith("approx_traffic"):
                traffic = ch.text
        from current_sources import related_news
        out.append({"title": it.findtext("title"), "traffic": traffic, "link": it.findtext("link"),
                    "related_news": related_news(it)})
    return out


def build_trends():
    old = load_old("trends.json") or {}
    old_geos = old.get("geos", {}) if isinstance(old, dict) else {}
    geos = {}
    all_ok = True
    for geo in ("US", "HK", "TW"):  # NEVER geo=CN (400)
        st, body = fetch(f"https://trends.google.com/trending/rss?geo={geo}")
        if st == 200:
            try:
                _items = parse_trends_rss(body)
                if not _items:
                    raise ValueError("empty feed")
                geos[geo] = {"ok": True, "http": 200, "items": _items}
                continue
            except Exception:
                pass
        all_ok = False
        geos[geo] = dict(old_geos.get(geo, {"ok": False, "items": []}), ok=False, http=st or 0,
                         error=f"HTTP {st}" if st else "network failure")
    geos["CN"] = {"ok": False, "http": 400, "error": "geo=CN 返回 400 Bad Request，永不使用", "items": []}
    t = time_fields(old, all_ok or any(g.get("ok") for g in geos.values()))
    save("trends.json", {"fetched_at": t["fetched_at"], "fetched_at_cst": t["fetched_at_cst"],
                         "checked_at": t["checked_at"], "checked_at_cst": t["checked_at_cst"],
                         "ok": all_ok,
                         "source": "https://trends.google.com/trending/rss (new endpoint; old daily RSS 404)",
                         "note": "geo=CN 返回 400，永不使用。RSS 无 CORS，浏览器拉不到；本文件为服务端 curl 快照。",
                         "geos": geos})


# ---------------------------------------------------------------- prices.json
FLAGSHIPS = ['openai/gpt-6.1-terra', 'openai/gpt-6.1-sol', 'anthropic/claude-opus-5.5',
             'google/gemini-4-argon', 'x-ai/grok-4.7', 'deepseek/deepseek-v4-pro',
             'qwen/qwen3.8-max-prime', 'moonshotai/kimi-k3.1-pro', 'z-ai/glm-5.3-prime',
             'bytedance-seed/seed-2-1-turbo']
EXTRA_PREFIXES = ('openai/gpt-', 'anthropic/claude-', 'google/gemini-', 'x-ai/grok-',
                  'deepseek/', 'qwen/', 'moonshotai/kimi-', 'z-ai/glm-', 'meta-llama/llama-')
MD_KEEP = ("opus-5", "opus-4-5", "gpt-6.1", "gemini-4", "grok-4.7", "deepseek-v4",
           "kimi-k3", "glm-5.3", "seed-2-1", "claude-opus-5-5")
MD_PROVIDERS = {"anthropic", "openai", "google", "x-ai", "deepseek", "qwen",
                "moonshotai", "z-ai", "bytedance-seed"}


def build_prices():
    old = load_old("prices.json") or {}
    or_ok, md_ok = False, False
    models, md_models = old.get("openrouter_models", []), old.get("models_dev_models", {})
    st, body = fetch("https://openrouter.ai/api/v1/models")
    if st == 200:
        try:
            data = json.loads(body)["data"]

            def price(m):
                p = m.get("pricing") or {}

                def conv(k):
                    try:
                        return round(float(p[k]) * 1e6, 4) if p.get(k) is not None else None
                    except Exception:
                        return None
                return {"id": m["id"], "name": m.get("name"),
                        "prompt_per_m": conv("prompt"), "completion_per_m": conv("completion"),
                        "context_length": m.get("context_length")}
            seen, uniq = set(), []
            for m in data:
                if m["id"] in FLAGSHIPS or m["id"].startswith(EXTRA_PREFIXES):
                    if m["id"] not in seen:
                        seen.add(m["id"])
                        uniq.append(price(m))
            models, or_ok = uniq, True
            total = len(data)
        except Exception:
            total = old.get("sources", {}).get("openrouter", {}).get("total_models")
    else:
        total = old.get("sources", {}).get("openrouter", {}).get("total_models")
    st2, body2 = fetch("https://models.dev/api.json")
    if st2 == 200:
        try:
            md = json.loads(body2)
            md_models = {}
            for prov, pdata in md.items():
                for mid, m in (pdata.get("models") or {}).items():
                    c = m.get("cost") or {}
                    if (c.get("input") is not None or c.get("output") is not None) \
                            and prov in MD_PROVIDERS and any(s in mid for s in MD_KEEP):
                        md_models[f"{prov}/{mid}"] = {"provider": prov, "id": mid, "name": m.get("name"),
                                                      "input_per_m": c.get("input"), "output_per_m": c.get("output")}
            md_ok = True
        except Exception:
            pass
    hist = prune_history(old.get("history", {}))
    # History is a baseline for the 7-day delta: only record today when the
    # prices are actually fresh. Recording stale (kept) models as today's
    # prices would corrupt every later delta.
    if or_ok:
        hist[TODAY] = {m["id"]: {"prompt_per_m": m["prompt_per_m"], "completion_per_m": m["completion_per_m"]} for m in models}
    t = time_fields(old, bool(or_ok or md_ok))
    save("prices.json", {"fetched_at": t["fetched_at"], "fetched_at_cst": t["fetched_at_cst"],
                         "checked_at": t["checked_at"], "checked_at_cst": t["checked_at_cst"],
                         "ok": bool(or_ok and md_ok),
                         "sources": {
                             "openrouter": {"ok": or_ok, "http": st or 0, "source": "https://openrouter.ai/api/v1/models",
                                            "total_models": total, "flagship_ids": FLAGSHIPS},
                             "models_dev": {"ok": md_ok, "http": st2 or 0, "source": "https://models.dev/api.json",
                                            "note": "models.dev api.json 活；/api/v1/models 已死（302）。Anthropic id 用连字符 claude-opus-5-5。"},
                         },
                         "openrouter_models": models, "models_dev_models": md_models, "history": hist})


# ---------------------------------------------------------------- oss.json
WHITELIST = [
    ('ollama/ollama', 'LLM'), ('huggingface/transformers', 'LLM'), ('ggml-org/llama.cpp', 'LLM'),
    ('vllm-project/vllm', 'LLM'), ('mlc-ai/mlc-llm', 'LLM'), ('oobabooga/textgen', 'LLM'),
    ('langchain-ai/langchain', 'Agent'), ('langchain-ai/langgraph', 'Agent'), ('microsoft/autogen', 'Agent'),
    ('crewAIInc/crewAI', 'Agent'), ('Significant-Gravitas/AutoGPT', 'Agent'),
    ('modelcontextprotocol/servers', 'MCP'), ('modelcontextprotocol/typescript-sdk', 'MCP'),
    ('openai/codex', '编码'), ('continuedev/continue', '编码'), ('Aider-AI/aider', '编码'), ('opencode-ai/opencode', '编码'),
    ('Comfy-Org/ComfyUI', '视觉'), ('AUTOMATIC1111/stable-diffusion-webui', '视觉'), ('huggingface/diffusers', '视觉'),
    ('openai/whisper', '音频'), ('SYSTRAN/faster-whisper', '音频'), ('coqui-ai/TTS', '音频'), ('RVC-Boss/GPT-SoVITS', '音频'),
]


def build_oss():
    old = load_old("oss.json") or {}
    old_repos = {r["name"]: r for r in old.get("repos", []) if isinstance(r, dict)}
    headers = {"Accept": "application/vnd.github+json"}
    if GH_TOKEN:
        headers["Authorization"] = f"Bearer {GH_TOKEN}"  # rate limits only; never written to files
    repos, failed, failed_http = [], [], {}
    fetched_ok = 0
    for name, cat in WHITELIST:
        st, body = fetch(f"https://api.github.com/repos/{name}", headers=headers)
        if st == 200:
            try:
                d = json.loads(body)
                fetched_ok += 1
                repos.append({"name": d["full_name"], "cat": cat, "stars": d["stargazers_count"],
                              "forks": d["forks_count"], "language": d.get("language"),
                              "pushed_at": d.get("pushed_at"), "delta_7d": None})
                continue
            except Exception:
                pass
        failed.append(name)
        failed_http[name] = st or 0  # 记录失败码，方便日后排查（本地实测出现过偶发失败）
        print("oss fetch failed", name, st)
        if name in old_repos:  # keep last successful repo row on failure
            repos.append(old_repos[name])
    hist = prune_history(old.get("history", {}))
    # Timestamped observations (with time of day) are the primary
    # baseline source for the weekly delta: delta_7d compares against
    # the observation closest to now-7d (+/-36h), not the earliest old
    # row. The legacy date-keyed history is kept for compatibility and
    # only used as a fallback while observations accumulate.
    observations = prune_observations(old.get("observations", []))
    # Same rule as prices.json: only record now when every repo row is
    # fresh. Kept (old) rows must not become a baseline.
    if repos and not failed:
        hist[TODAY] = {r["name"]: r["stars"] for r in repos}
        point = {"at": FETCHED_AT, "stars": {r["name"]: r["stars"] for r in repos}}
        last_dt = _parse_ts(observations[-1].get("at") or "") if observations else None
        if last_dt is not None and (NOW_UTC - last_dt) < timedelta(minutes=30):
            observations[-1] = point  # rerun within the half hour: replace, don't pile up
        else:
            observations.append(point)
    for r in repos:
        info = delta_7d_info(observations, r["name"], r["stars"])
        if info is None:
            info = delta_7d_info(hist, r["name"], r["stars"])  # legacy date-only fallback
        r["delta_7d"] = info["delta"] if info else None
        r["delta_7d_baseline_at"] = info["baseline_at"] if info else None
        r["delta_7d_interval_hours"] = info["interval_hours"] if info else None
    t = time_fields(old, fetched_ok > 0)
    save("oss.json", {"fetched_at": t["fetched_at"], "fetched_at_cst": t["fetched_at_cst"],
                      "checked_at": t["checked_at"], "checked_at_cst": t["checked_at_cst"],
                      "ok": len(failed) == 0, "ok_count": fetched_ok,
                      "count": len(WHITELIST), "failed": failed, "failed_http": failed_http,
                      "source": "GitHub Core API https://api.github.com/repos/{full} (24 whitelist repos, GITHUB_TOKEN in Actions)",
                      "note": "周增 Δ Star：delta_7d 对比 observations 中最接近 7 天前同一时刻的观测（容差 ±36h，超出为 null，不拿更早的数据冒充周增）；delta_7d_baseline_at/interval_hours 给出真实基线与区间。history 为旧的按日记录，仅作过渡回退。",
                      "repos": repos, "history": hist, "observations": observations})


# ------------------------------------------------------- yiwu-hotwords.json
YIWU_TOP = "https://www.yiwugo.com/top.html"


def _yiwu_map(s, key):
    m = re.search(r'"%s":\{([^{}]*)\}' % key, s)
    if not m:
        return []
    pairs = json.loads("{" + m.group(1) + "}")
    return [{"word": k, "market": "义乌购站内", "searches": int(v)}
            for k, v in sorted(pairs.items(), key=lambda kv: -int(kv[1]))]


def build_yiwu():
    """义乌购排行榜「热门关键词（30天）」是服务端渲染在 top.html 里的
    keywords30Map / keywords7Map。抓不到就保留旧文件（ok:false），绝不编数。"""
    old = load_old("yiwu-hotwords.json") or {}
    if cb_tripped("yiwu") and not cb_probe_due("yiwu"):
        old.update(ok=False, error="熔断中，跳过", checked_at=FETCHED_AT, checked_at_cst=FETCHED_CST)
        save("yiwu-hotwords.json", old)
        return
    st, body = fetch(YIWU_TOP, headers=BROWSER_UA)
    words, words7 = [], []
    if st == 200:
        s = body.decode("utf-8", errors="ignore")
        try:
            words, words7 = _yiwu_map(s, "keywords30Map"), _yiwu_map(s, "keywords7Map")
        except Exception:
            words = []
    ok = len(words) >= 5
    cb_record("yiwu", ok)
    t = time_fields(old if isinstance(old.get("fetched_at"), str) and "T" in old.get("fetched_at", "") else None, ok)
    if ok:
        out = {"ok": True, "http": 200, "hotwords": words, "hotwords_7d": words7}
    else:
        out = dict(old, ok=False, http=st or 0, error=f"HTTP {st}" if st != 200 else "页面里没找到 keywords30Map")
    out.update(t)
    out["source"] = YIWU_TOP + "（「热门关键词（30天）」服务端渲染数据 keywords30Map；义乌购没有公开的海外热词榜）"
    save("yiwu-hotwords.json", out)


# ------------------------------------------------------- x-trends.json
# Cross-platform trending for the X-posting Space (kua-ping-tai-re-bang):
# 7 lanes x 20 items, each item links to the original. Server-side snapshot
# (same pipeline as hot.json); the Space only reads monitors/data/x-trends.json.
# Lane sources, all verified 2026-12-09 from a plain server (no login):
#   X         trends24.in/united-states/ (HTML: trend name + data-count)
#   YouTube   youtube.trends24.in/ (JSON-LD VideoObject: name + views)
#   TikTok    Tikwm /api/feed/list?region=US (video caption + play_count)
#   Douyin    douyin.com hot search API (Referer required; word + hot_value)
#   Xiaohongshu solarhell.github.io/hot-search-crawler/latest.json
#             (third-party mirror; XHS rate-limited it on 2026-12-09, 0 items)
#   Instagram / Facebook: no public trending endpoint exists (login walls);
#             lanes stay ok:false with a one-line reason, never invented items.
# English titles get a Chinese gloss via the no-key Google translate
# endpoint with client=dict-chrome-ex (client=gtx is Sorry-blocked from
# datacenter IPs; MyMemory's anonymous quota is exhausted). Any translate
# failure -> gloss None (original title only). Overview clustering is
# deterministic and data-only: terms shared across lanes, ranked by lanes
# then items. No content is ever invented.
import urllib.parse

XT_GT_URL = "https://translate.googleapis.com/translate_a/single"
STOP_EN = set("""the a an and or of to in on for with by at from is are was were be been
this that it its you your we our they their he she his her as but not have has had
will would can could about after before over under new official video live watch now
today top best full part episode season trailer teaser hd 4k vs amp lyrics prime letra
audio remix slowed sped edit shorts short reverb how why what when where which who
whom whose just get gets got make makes made take takes say says said one two first
put puts putting behind around into out up down back still even also than then there
here really very year years day days man woman people""".split())
STOP_ZH = set("""今日 最新 视频 直播 官方 独家 现场 曝光 回应 宣布 发布 中国 我们 他们 什么
怎么 这个 一个 就是 可以 因为 所以 但是 如果 时候 现在 已经 还是 没有 不是 进行
成为 发现 出现 引发 关注 热议 网友 大家 首次 正式 全网 突发 刚刚 昨晚 今天 明天
今年 去年 刚刚 正在 将于 前瞻 盘点 合集 教程 攻略 回顾 速看 必看 持续 更新 官宣
现场 完整 高清 生活""".split())


def _xt_clean_title(t):
    t = re.sub(r"https?://\S+", " ", t or "")
    t = re.sub(r"[@#][\w\u4e00-\u9fff]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _xt_gloss_one(text):
    """One Chinese gloss via the no-key Google endpoint. None on any failure."""
    text = _xt_clean_title(text)
    if not text or len(text) < 2 or re.search(r"[\u4e00-\u9fff]", text):
        return None
    params = [("client", "dict-chrome-ex"), ("sl", "en"), ("tl", "zh-CN"), ("dt", "t"),
              ("q", text[:200])]
    url = XT_GT_URL + "?" + urllib.parse.urlencode(params)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.load(r)
        parts = []
        for sent in d[0]:
            if isinstance(sent, list) and sent and isinstance(sent[0], str):
                parts.append(sent[0])
        g = "".join(parts).strip()
        return g or None
    except Exception:
        return None


def _xt_gloss_items(items):
    """Add gloss to English-titled items, in place. Gentle pacing; failures
    leave gloss None (original title only)."""
    for it in items:
        title = it.get("title") or ""
        if re.search(r"[\u4e00-\u9fff]", title):
            it["gloss"] = None
            continue
        it["gloss"] = _xt_gloss_one(title)
        time.sleep(0.12)


def _parse_xt_x(body):
    s = body.decode("utf-8", errors="ignore")
    # NOTE: some trends carry an empty data-count; the anchor text must not
    # span tags (([^<]*)), or empty-count items merge into the next match.
    pat = re.compile(r'<a[^>]*href="https://twitter\.com/search\?q=([^"]+)"[^>]*>([^<]*)</a>'
                     r'\s*<span[^>]*class=tweet-count[^>]*data-count="(\d*)"', re.S)
    seen, out = set(), []
    for q, raw, cnt in pat.findall(s):
        term = html.unescape(raw).strip()
        if not term or term in X_US_NAV or len(term) < 2 or term in seen:
            continue
        seen.add(term)
        out.append({"title": term,
                    "heat": int(cnt) if cnt else None,
                    "link": "https://x.com/search?q=" + urllib.parse.quote(term)})
    return out[:20]


def _parse_xt_yt(body):
    s = body.decode("utf-8", errors="ignore")
    pat = re.compile(r'"name":"((?:[^"\\]|\\.)*)","description":.*?"url":'
                     r'"https://youtube\.com/watch\?v=([A-Za-z0-9_-]{11})".*?"userInteractionCount":(\d+)',
                     re.S)
    seen, out = set(), []
    for name, vid, views in pat.findall(s):
        if vid in seen:
            continue
        seen.add(vid)
        title = name
        try:
            title = json.loads('"' + name + '"')
        except Exception:
            pass
        out.append({"title": title, "heat": int(views),
                    "link": "https://www.youtube.com/watch?v=" + vid})
    return out[:20]


def _parse_xt_tiktok(body):
    d = json.loads(body)
    if d.get("code") not in (0, "0", None):
        # Tikwm free tier reports its own limit, e.g. "Free Api Limit:
        # 10000 request/ 1 day." — surface it instead of "empty list".
        raise ValueError("Tikwm：" + str(d.get("msg") or "接口返回异常"))
    out = []
    for v in (d.get("data") or [])[:20]:
        title = (v.get("title") or "").strip()
        tags = re.findall(r"#([\w\u4e00-\u9fff]+)", title)
        if not title:
            title = ("#" + " #".join(tags)) if tags else "无标题视频"
        author = v.get("author") or {}
        uid = author.get("unique_id") or ""
        vid = v.get("video_id") or ""
        link = (f"https://www.tiktok.com/@{uid}/video/{vid}" if uid and vid
                else "https://www.tiktok.com/")
        out.append({"title": title, "heat": v.get("play_count"),
                    "author": author.get("nickname") or uid, "link": link})
    return out


def _parse_xt_douyin(body):
    data = json.loads(body).get("data", {}).get("word_list", [])
    out = []
    for x in data[:20]:
        w = x.get("word")
        if not w:
            continue
        out.append({"title": w, "heat": x.get("hot_value"),
                    "link": "https://www.douyin.com/search/" + urllib.parse.quote(w)})
    return out


def _parse_xt_xhs(body):
    d = json.loads(body)
    for b in d.get("boards", []):
        if b.get("platform") == "xiaohongshu":
            if not b.get("ok") or not b.get("items"):
                raise ValueError(b.get("error") or "第三方镜像暂无数据")
            out = []
            for it in b["items"][:20]:
                out.append({"title": it.get("title"),
                            "heat": it.get("hot"),
                            "link": it.get("url") or
                            "https://www.xiaohongshu.com/search_result?keyword=" +
                            urllib.parse.quote(it.get("title") or "")})
            return out
    raise ValueError("第三方镜像无小红书榜单")


def _cjk_lcs(a, b):
    """Longest common CJK substring (len>=2) between two titles."""
    best = ""
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > len(best):
                    best = a[i - cur[j]:i]
        prev = cur
    return best if len(best) >= 2 else ""


def _xt_terms(title):
    """Candidate terms from one title: hashtags, English words + bigrams.
    CJK terms come from cross-title LCS (see _xt_collect_terms)."""
    terms = set()
    for h in re.findall(r"#([\w\u4e00-\u9fff]+)", title or ""):
        if len(h) >= 2:
            terms.add("#" + h)
    low = (title or "").lower()
    raw_words = re.findall(r"[a-z][a-z\-']{2,}", low)
    # Bigrams only for words adjacent in the original title: joining across
    # removed stopwords ("Mars - It Will Rain" -> "mars rain") is an artifact.
    terms.update(w for w in raw_words if w not in STOP_EN)
    for a, b in zip(raw_words, raw_words[1:]):
        if a not in STOP_EN and b not in STOP_EN:
            terms.add(a + " " + b)
    return terms


def _xt_collect_terms(lane_items):
    """term -> {'lanes': set, 'items': [(lane, rank, title)], 'count': n}.
    lane_items: {lane: [items]}. English/hashtag terms via index; CJK terms
    via pairwise longest-common-substring between titles of different items."""
    idx = {}
    for lane, items in lane_items.items():
        for rank, it in enumerate(items):
            heat = it.get("heat") if isinstance(it.get("heat"), (int, float)) else 0
            for t in _xt_terms(it.get("title")):
                e = idx.setdefault(t, {"lanes": set(), "items": [], "heat": 0})
                e["lanes"].add(lane)
                e["items"].append((lane, rank, it.get("title") or ""))
                e["heat"] = max(e["heat"], heat)
    # CJK: shared substrings between any two items (any lanes)
    flat = [(lane, it.get("title") or "",
             it.get("heat") if isinstance(it.get("heat"), (int, float)) else 0)
            for lane, items in lane_items.items() for it in items]
    for i in range(len(flat)):
        for j in range(i + 1, len(flat)):
            a = "".join(re.findall(r"[\u4e00-\u9fff]", flat[i][1]))
            b = "".join(re.findall(r"[\u4e00-\u9fff]", flat[j][1]))
            if len(a) < 2 or len(b) < 2:
                continue
            term = _cjk_lcs(a, b)
            if not term or term in STOP_ZH or term.isdigit():
                continue
            e = idx.setdefault(term, {"lanes": set(), "items": [], "heat": 0})
            e["lanes"].add(flat[i][0])
            e["lanes"].add(flat[j][0])
            e["items"].append((flat[i][0], i, flat[i][1]))
            e["items"].append((flat[j][0], j, flat[j][1]))
            e["heat"] = max(e["heat"], flat[i][2], flat[j][2])
    for t, e in idx.items():
        seen = set()
        uniq = []
        for lane, rank, title in e["items"]:
            if (lane, title) not in seen:
                seen.add((lane, title))
                uniq.append((lane, rank, title))
        e["items"] = uniq
        e["count"] = len(uniq)
    return idx


def _xt_rank_terms(idx, min_lanes=1):
    """Rank terms: lanes desc, item count desc, avg rank asc. Drop a term
    that is a substring of a stronger kept term with equal-or-better lanes."""
    cands = [(t, e) for t, e in idx.items()
             if len(e["lanes"]) >= min_lanes and e["count"] >= 2]
    def key(kv):
        t, e = kv
        avg = sum(r for _, r, _ in e["items"]) / max(1, len(e["items"]))
        return (len(e["lanes"]), e["count"], e.get("heat", 0), -avg, len(t))
    cands.sort(key=key, reverse=True)
    kept = []
    for t, e in cands:
        if any(t != u and t in u and len(e["lanes"]) <= len(f["lanes"])
               for u, f in kept):
            continue
        kept.append((t, e))
    return kept


def _xt_lane_summary(lane, items, idx):
    """One-line summary from the lane's own top terms, else its top titles.
    Reuses the ranked-term helper (substring dedupe + length tiebreak) so
    'mars' never beats 'bruno mars'."""
    own = {t: e for t, e in idx.items()
           if e["count"] >= 2 and all(l == lane for l, _, _ in e["items"])}
    ranked = _xt_rank_terms(own, min_lanes=1)[:3]
    if ranked:
        return "热议：" + "、".join(f"{t}（{e['count']} 条）" for t, e in ranked), \
            [{"term": t, "count": e["count"]} for t, e in ranked]
    if items:
        tops = [(it.get("title") or "")[:18] for it in items[:2] if it.get("title")]
        return "最热：" + "、".join(tops), []
    return "", []


# ---------------------------------------------------------------- x-trends: weird news + human stories
def _parse_xt_oddity(body):
    """Oddity Central homepage: latest story links are
    https://www.odditycentral.com/<category>/<slug>.html anchors.
    The site's /feed/ redirects to the homepage, so parse the page.
    No heat on the page — rank only, never fabricated."""
    s = body.decode("utf-8", errors="ignore")
    pat = re.compile(r'<a[^>]*href="(https://www\.odditycentral\.com/[a-z0-9-]+/[^"]+\.html)"[^>]*>(.*?)</a>', re.S)
    seen, out = set(), []
    for href, raw in pat.findall(s):
        if "/category/" in href or "/tag/" in href or "/author/" in href or "/page/" in href:
            continue
        title = html.unescape(re.sub(r"<[^>]+>", "", raw)).strip()
        if not title or len(title) < 10 or href in seen:
            continue
        seen.add(href)
        out.append({"title": title, "link": href, "src": "oddity"})
    return out[:20]


def _parse_xt_reddit(body):
    d = json.loads(body)
    out = []
    for c in (d.get("data") or {}).get("children", []):
        x = c.get("data") or {}
        title = (x.get("title") or "").strip()
        perm = x.get("permalink") or ""
        if not title or not perm:
            continue
        out.append({"title": title, "heat": x.get("score"),
                    "link": "https://www.reddit.com" + perm, "src": "reddit"})
    return out


def _xt_reddit_sub(name, sub, limit):
    """One subreddit top-of-day fetch, breaker-guarded. Reddit blocks
    unauthenticated fetches from many datacenter IPs (403/429 seen from
    this VM 2026-12-09); a failure here is recorded, never invented."""
    if cb_tripped(name) and not cb_probe_due(name):
        return False, [], "熔断冷却中"
    st, body = fetch(f"https://www.reddit.com/r/{sub}/top.json?t=day&limit={limit}",
                     headers=BROWSER_UA)
    if st != 200:
        cb_record(name, False)
        return False, [], f"HTTP {st}" if st else "network failure"
    try:
        items = _parse_xt_reddit(body)
        if not items:
            raise ValueError("empty list")
        cb_record(name, True)
        return True, items, ""
    except Exception as e:
        cb_record(name, False)
        return False, [], str(e) or "parse failed"


def _parse_xt_weibo20(body):
    """Same Weibo intl endpoint as hot.json (monitor 13's method), 20 items."""
    data = json.loads(body).get("data", [])
    out = []
    for x in data[:20]:
        t = x.get("title")
        if not t:
            continue
        out.append({"title": t, "heat": x.get("number"),
                    "link": "https://s.weibo.com/weibo?q=" + urllib.parse.quote(t),
                    "src": "weibo"})
    return out


def _parse_xt_gnews(body):
    """Google News RSS: <item><title>Headline - Publisher</title><link>…"""
    root = ET.fromstring(body)
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        if not title or not link:
            continue
        source = it.find("source")
        out.append({"title": title, "link": link,
                    "publisher_url": (source.get("url") or "") if source is not None else "",
                    "publisher": (source.text or "")[:90] if source is not None else ""})
        if len(out) >= 20:
            break
    return out


def _parse_xt_bili(body):
    d = json.loads(body)
    if d.get("code") != 0:
        raise ValueError("B站：" + str(d.get("message") or "接口返回异常"))
    out = []
    for v in (d.get("data") or {}).get("list", [])[:20]:
        title = (v.get("title") or "").strip()
        bvid = v.get("bvid") or ""
        if not title or not bvid:
            continue
        out.append({"title": title, "heat": (v.get("stat") or {}).get("view"),
                    "link": "https://www.bilibili.com/video/" + bvid})
    return out


def _parse_xt_baidu(body):
    """Baidu board: hot words live at
    data.cards[].content[0].content[].word (each carries its own url).
    The main agent's cards[0].content[].word parse came back empty because
    content[0] is a wrapper with a single 'content' key. No numeric heat
    in this structure — rank only."""
    d = json.loads(body)
    if not d.get("success"):
        raise ValueError("百度：" + str(d.get("error") or "接口返回异常"))
    out = []
    for c in (d.get("data") or {}).get("cards", []):
        if c.get("component") != "tabTextList":
            continue
        for group in c.get("content", []):
            items = group.get("content", []) if isinstance(group, dict) else []
            for x in items:
                w = x.get("word")
                if not w:
                    continue
                out.append({"title": w, "link": x.get("url") or
                            "https://www.baidu.com/s?wd=" + urllib.parse.quote(w)})
        break
    return out[:20]


def _parse_xt_hn(body):
    """HN Algolia front_page: hits[] with title / points / url / objectID."""
    d = json.loads(body)
    out = []
    for h in (d.get("hits") or [])[:20]:
        title = (h.get("title") or "").strip()
        if not title:
            continue
        url = h.get("url") or ""
        oid = h.get("objectID") or ""
        link = url if url else (
            f"https://news.ycombinator.com/item?id={oid}" if oid else "")
        if not link:
            continue
        from current_sources import discussion
        out.append({"title": title, "heat": h.get("points"), "link": link, "discussion": discussion(h)})
    return out


# Gossip lane helpers (2026-12-18, Mao's call): heavy topics stay in the
# lane — they are the eyeball material — but items touching sexual
# assault/abuse, minors, death or suicide get caution=True （慎发） so the
# posting risk is visible at a glance. Mao decides what to post.
_CAUTION_EN = re.compile(
    r"\b(sexual(ly)?\s+(assault|abuse|abused|misconduct)|rape|raped|"
    r"molest\w*|child\s+(abuse|porn)|underage|suicide|died|death|dead|"
    r"killed|murder\w*|overdose)\b", re.I)
_CAUTION_ZH = ["性侵", "猥亵", "未成年", "自杀", "去世", "逝世", "身亡",
               "死亡", "死因", "被杀", "吸毒", "嫖娼", "强奸", "偷拍",
               "泄露", "家暴"]


def _xt_tag_caution(items):
    for it in items:
        t = it.get("title") or ""
        if _CAUTION_EN.search(t) or any(k in t for k in _CAUTION_ZH):
            it["caution"] = True
    return items


def _xt_cap_same_person(items, cap=3):
    """One celebrity may hold at most `cap` gossip slots across all
    sources; a cluster is a heat signal, but it must not crowd out
    everything else. Counts every name mentioned in a title, not just
    the first — TMZ/Page Six/Us Weekly covering one news cycle put
    Timberlake in 7 of 20 slots on 2026-12-18."""
    # Count adjacent capitalised bigrams, not whole capitalised runs:
    # title-case headlines ("Justin Timberlake Claims He Told Britney
    # Spears...") made each run a unique "name", so the cap never
    # fired and Timberlake still held 8 slots at 19:47 on 2026-12-18.
    stop = {"he", "she", "her", "his", "when", "with", "after",
            "before", "over", "under", "this", "that", "their",
            "they", "them", "what", "where", "while", "about"}
    counts, out = {}, []
    for it in items:
        names = set()
        for run in re.findall(r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+",
                              it.get("title") or ""):
            words = run.split()
            names |= {f"{a.lower()} {b.lower()}"
                      for a, b in zip(words, words[1:])
                      if a.lower() not in stop and b.lower() not in stop}
        if any(counts.get(n, 0) >= cap for n in names):
            continue
        for n in names:
            counts[n] = counts.get(n, 0) + 1
        out.append(it)
    return out


# Chinese entertainment headlines, filtered from lanes already fetched
# (weibo/douyin/baidu/bili). Headline-level awareness of what is
# circulating — scandals surface on hot search within hours — without
# sourcing the 黑料 leak sites themselves.
_ENT_ZH = ["明星", "演员", "歌手", "综艺", "绯闻", "出轨", "离婚", "塌房",
           "网红", "演唱会", "跨年", "春晚", "恋情", "分手", "结婚", "婚礼",
           "代言", "偶像", "选秀", "官宣", "阵容", "定档", "票房", "收视",
           "新剧", "电视剧", "电影", "粉丝", "直播带货", "翻车", "爆料",
           "道歉", "热恋", "怀孕", "生子", "复出", "解约", "签约",
           # Scandal / eyeball vocabulary (2026-12-18, Mao: heavy topics
           # are the exposure material; do not filter them out). A police
           # or court notice naming an entertainer is exactly the item
           # he wants to see, so 通报/警方/法院 are NOT block words.
           "劈腿", "小三", "撕逼", "骂战", "互撕", "封杀", "劣迹", "私生",
           "饭圈", "应援", "被抓", "拘留", "酒驾", "吸毒", "嫖娼", "偷拍",
           "泄露", "造谣", "维权", "打人", "家暴", "婚变", "隐婚", "吃瓜",
           "爆瓜", "主播", "博主", "顶流", "男星", "女星", "艺人", "影帝",
           "影后", "抚养权", "财产分割"]
_ENT_BLOCK_ZH = ["会议", "政策", "外交", "我国", "全国", "政府",
                 "国务院", "人大", "政协", "事故", "中方", "日方",
                 "安保", "国防", "军事",
                 "地震", "火灾", "洪水", "台风", "疫情", "疫苗", "股市",
                 "房价", "油价", "天气", "高考", "考研", "公务员"]


def _xt_cn_entertainment(lanes, cap=6):
    """Rank-interleaved entertainment picks from the CN lanes."""
    srcs = (("weibo", "微博"), ("douyin", "抖音"),
            ("baidu", "百度"), ("bili", "B站"))
    lists = [(label, (lanes.get(key) or {}).get("items", []))
             for key, label in srcs]
    out, seen = [], set()
    for rank in range(20):
        for label, items in lists:
            if rank >= len(items):
                continue
            it = items[rank]
            t = it.get("title") or ""
            if not t or t in seen:
                continue
            if any(b in t for b in _ENT_BLOCK_ZH):
                continue
            if any(k in t for k in _ENT_ZH):
                seen.add(t)
                out.append({"title": t, "heat": it.get("heat"),
                            "link": it.get("link"), "src": label,
                            "section": "cn"})
                if len(out) >= cap:
                    return out
    return out


def _xt_combine_lane(old_lane, parts, cap=20):
    """parts: (display_name, ok, items, error) or
    (display_name, ok, items, error, keep, status).
    keep: old items to retain when a part is *skipped* (not failed) — used
    by selective runs that deliberately don't touch a sub-source (Reddit,
    to protect quotas). status: 'ok' | 'failed' | 'skipped' (default from
    ok). Fresh = ok parts' items + skipped parts' kept items, capped. If
    nothing is fresh, keep the old items with ok False. Per-part status
    travels in `sources` so the page can show which sub-source failed or
    was skipped instead of inventing a reason."""
    old_items = (old_lane or {}).get("items", []) if isinstance(old_lane, dict) else []
    fresh, sources = [], []
    for part in parts:
        name, ok, items, err = part[:4]
        keep = part[4] if len(part) > 4 else []
        status = part[5] if len(part) > 5 else ("ok" if ok else "failed")
        entry = {"name": name, "ok": bool(ok), "status": status,
                 "count": len(items) if ok else len(keep)}
        if status == "skipped":
            entry["error"] = err or "本轮跳过"
        elif not ok:
            entry["error"] = err or "未获取"
        sources.append(entry)
        if ok:
            fresh.extend(items)
        elif keep:
            # This lane can contain a mix of new and carried-over rows.
            for it in keep:
                fresh.append(dict(it, carried_at=it.get("carried_at") or
                                  (old_lane or {}).get("updated_at")))
    fresh = fresh[:cap]
    if fresh:
        err = audit_collapse(fresh, old_items)
        if err:
            return dict(old_lane or {"ok": False, "items": []}, ok=False,
                        error=err, sources=sources)
        return {"ok": True, "http": 200, "items": fresh, "sources": sources,
                "updated_at": FETCHED_AT, "updated_at_cst": FETCHED_CST}
    errs = "; ".join(f"{s['name']}：{s.get('error', '未获取')}"
                     for s in sources if not s["ok"] and s.get("status") != "skipped")
    return dict(old_lane or {"ok": False, "items": []}, ok=False, http=0,
                error=errs or "本轮没有拿到数据", sources=sources)


# ---------------------------------------------------------------- recommendation layer
# Deterministic scoring for Mao's X posts (no LLM, no invented data).
# Discovery only. Prefer AI and technology, then use heat and shared terms.
# Similar terms across lanes never imply multiple independent confirmations.
# Keyword buckets are explicit lists (ZH substring, EN word-boundary
# regex) so they can be tuned without touching the scoring code.
FIT_BOOST_ZH = {
    "ai": ["ChatGPT", "Grok", "Claude", "OpenAI", "Anthropic", "Gemini",
           "DeepSeek", "大模型", "AI模型", "模型发布", "人工智能",
           "纳米香蕉", "即梦", "可灵", "海螺AI", "智能体", "推理模型", "千问", "混元", "智谱", "通义"],
    "tech": ["芯片", "英伟达", "半导体", "开源", "机器人", "算力", "显卡", "量子计算"],
    "human": ["妈妈", "父亲", "母亲", "儿子", "女儿", "家庭", "夫妻", "离婚",
              "借钱", "救人", "道歉", "道德", "善良", "感动", "眼泪", "婆婆",
              "彩礼", "分手", "出轨", "原谅", "救命", "陌生人", "邻居", "老板",
              "同事", "孩子", "兄弟", "姐妹", "闺蜜", "婚礼", "葬礼"],
    "weird": ["奇葩", "离谱", "震惊", "不可思议", "怪事", "奇闻", "荒唐",
              "乌龙", "反转", "意想不到"],
    "science": ["科学", "发现", "研究", "实验", "宇宙", "黑洞", "恐龙",
                "机器人", "发明", "诺贝尔", "考古", "化石", "火星", "月球",
                "量子", "大脑", "基因"],
    "emotion": ["生活", "人生", "选择", "后悔", "梦想", "坚持", "放弃",
                "爱情", "友情", "青春", "回忆", "遗憾", "孤独", "治愈", "温暖"],
}
FIT_BOOST_EN = {
    "ai": [r"\bchatgpt\b", r"\bgrok\b", r"\bclaude\b", r"\bopenai\b",
           r"\banthropic\b", r"\bgemini\b", r"\bdeepseek\b", r"\bllama\b",
           r"\bmistral\b", r"\bgpt\b", r"\bai\b", r"\bllm\b",
           r"\bnano banana\b", r"\bveo\b", r"\bsora\b", r"\bmidjourney\b",
           r"\bstable diffusion\b", r"\bflux\b", r"\brunway\b",
           r"\bkling\b", r"(?<![a-z0-9])(?:ai|gpt|llms?|qwen|chatgpt|codex|deepmind|comfyui)(?![a-z0-9])"],
    "tech": [r"\b(?:nvidia|semiconductor|gpu|gpus|robotics|freenet|open source|github|cuda)\b"],
    "human": [r"\bmother\b", r"\bfather\b", r"\bfamily\b", r"\bwife\b",
              r"\bhusband\b", r"\bdivorce\b", r"\bbaby\b", r"\bwedding\b",
              r"\bfuneral\b", r"\bteacher\b", r"\bstranger\b",
              r"\bneighbou?r\b", r"\bkindness\b", r"\bcheating\b",
              r"\baffair\b", r"\bmoral\b"],
    "weird": [r"\bbizarre\b", r"\bweird\b", r"\bstrange\b",
              r"\bunbelievable\b", r"\bodd\b", r"\bflorida man\b"],
    "science": [r"\bscientist\b", r"\bdiscovered\b", r"\bstudy\b",
                r"\bresearch\b", r"\bspace\b", r"\bnasa\b", r"\bdinosaur\b",
                r"\bexperiment\b", r"\bphysics\b", r"\bbrain\b", r"\bgene\b",
                r"\bquantum\b", r"\bmars\b", r"\bmoon\b", r"\bfossil\b",
                r"\brobot\b"],
    "emotion": [r"\blife\b", r"\blove\b", r"\bdream\b", r"\bchoice\b",
                r"\bregret\b", r"\bfriendship\b", r"\byouth\b",
                r"\bmemory\b", r"\blonely\b", r"\bhealing\b"],
}
FIT_PENALTY_ZH = {
    "politics": ["特朗普", "拜登", "共和党", "民主党", "大选", "国会", "党争",
                 "文化战争", "堕胎", "枪支", "参议院", "众议院", "白宫",
                 "普京", "泽连斯基"],
    "finance": ["股票", "股市", "基金", "比特币", "以太坊", "股价", "A股",
                "港股", "美联储", "利率", "黄金", "币圈"],
    "pets": ["宠物", "猫咪", "狗狗", "猫狗", "流浪猫", "流浪狗", "铲屎官",
             "汪星人", "喵星人"],
}
FIT_PENALTY_EN = {
    "politics": [r"\btrump\b", r"\bbiden\b", r"\brepublican\b",
                 r"\bdemocrat\b", r"\belection\b", r"\bcongress\b",
                 r"\bsenate\b", r"\bwhite house\b", r"\bputin\b",
                 r"\bzelensky\b", r"\bculture war\b", r"\bwoke\b",
                 r"\babortion\b", r"\bgun control\b"],
    "finance": [r"\bbitcoin\b", r"\bethereum\b", r"\bstock\b", r"\bstocks\b",
                r"\bshares\b", r"\bfed\b", r"\bfederal reserve\b",
                r"\binterest rate\b", r"\bgold price\b", r"\bcrypto\b"],
    "pets": [r"\bcat\b", r"\bdog\b", r"\bpuppy\b", r"\bkitten\b", r"\bpet\b"],
}
FIT_PENALTY_WEIGHT = {"politics": 0.35, "finance": 0.25, "pets": 0.30}
FIT_PENALTY_LABEL = {"politics": "美国党争",
                     "finance": "纯财经", "pets": "宠物话题"}
FIT_CATEGORY_PHRASE = {"ai": "AI", "tech": "科技", "science": "科学",
                       "human": "人物", "weird": "趣闻", "emotion": "生活", "general": "综合"}
FIT_CATEGORY_ORDER = ("ai", "tech", "science", "human", "weird", "emotion")


def _xt_fit_buckets(title):
    """(boost buckets hit, penalty buckets hit) for one title."""
    t = title or ""
    low = t.lower()
    boost, penalty = [], []
    for key, words in FIT_BOOST_ZH.items():
        if any(w in t for w in words):
            boost.append(key)
    for key, pats in FIT_BOOST_EN.items():
        if any(re.search(p, low) for p in pats):
            boost.append(key)
    for key, words in FIT_PENALTY_ZH.items():
        if any(w in t for w in words):
            penalty.append(key)
    for key, pats in FIT_PENALTY_EN.items():
        if any(re.search(p, low) for p in pats):
            penalty.append(key)
    return list(dict.fromkeys(boost)), list(dict.fromkeys(penalty))


def _xt_fit(title, lane):
    """(fit 0..1, category, boost, penalty). The lane itself is a fit
    signal: weird/human-lane items count as a hit in that bucket."""
    boost, penalty = _xt_fit_buckets(title)
    if lane == "weird" and "weird" not in boost:
        boost.append("weird")
    if lane == "human" and "human" not in boost:
        boost.append("human")
    fit = (1.0 if "ai" in boost else 0.90 if "tech" in boost else
           0.5 + 0.10 * min(len(boost), 2))
    for p in penalty:
        fit -= FIT_PENALTY_WEIGHT[p]
    fit = max(0.0, min(1.0, fit))
    category = "general"
    for c in FIT_CATEGORY_ORDER:
        if c in boost:
            category = c
            break
    return fit, category, boost, penalty


def _xt_item_cross(title, idx):
    """Most lanes sharing any of this title's terms (1 = no cross-lane)."""
    best = 1
    for t in _xt_terms(title):
        e = idx.get(t)
        if e and len(e["lanes"]) > best:
            best = len(e["lanes"])
    cjk = "".join(re.findall(r"[\u4e00-\u9fff]", title or ""))
    if len(cjk) >= 2:
        for t, e in idx.items():
            if (len(e["lanes"]) >= 2 and len(t) >= 2 and t in cjk
                    and re.search(r"[\u4e00-\u9fff]", t)
                    and len(e["lanes"]) > best):
                best = len(e["lanes"])
    return best


def _xt_recommendations(lanes, idx, meta):
    """(top-10 recommendations, avoid list). Every reason cites real
    signals: cross-lane count, lane rank, category. Scores are 0..1."""
    cands = []
    for key, entry in lanes.items():
        if not entry.get("ok") or key in ("gossip", "adult"):
            continue
        checked = _parse_ts(entry.get("updated_at"))
        if checked and not timedelta(0) <= (_parse_ts(FETCHED_AT) or NOW_UTC) - checked <= timedelta(hours=2):
            continue
        items = entry.get("items", [])
        heats = [it.get("heat") for it in items
                 if isinstance(it.get("heat"), (int, float))]
        max_heat = max(heats) if heats else 0
        for rank, it in enumerate(items):
            title = it.get("title") or ""
            link = it.get("link") or ""
            if (not title or not link or "carried_at" in it or it.get("caution")
                    or _ef_is_search_link(link)):
                continue
            rank_score = max(0, 20 - rank) / 20.0
            h = it.get("heat")
            heat_norm = (h / max_heat) if isinstance(h, (int, float)) and max_heat else 0.5
            heat_score = 0.7 * rank_score + 0.3 * heat_norm
            cross_lanes = _xt_item_cross(title, idx)
            cross_score = 1.0 if cross_lanes >= 2 else 0.0
            fit, category, boost, penalty = _xt_fit(title, key)
            total = 0.30 * heat_score + 0.10 * cross_score + 0.60 * fit
            cands.append({"title": title, "gloss": it.get("gloss"),
                          "link": link, "lane": key,
                          "lane_name": meta.get(key, (key, ""))[0],
                          "rank": rank, "heat_score": round(heat_score, 3),
                          "cross_lanes": cross_lanes,
                          "fit": round(fit, 3), "category": category,
                          "penalty": penalty, "score": round(total, 3)})
    # Dedupe by normalized title, keep the best score.
    seen = {}
    for c in cands:
        k = re.sub(r"\W+", "", c["title"].lower())
        if k not in seen or c["score"] > seen[k]["score"]:
            seen[k] = c
    uniq = list(seen.values())
    recs = []
    for c in sorted((c for c in uniq if not c["penalty"] and c["category"] in ("ai", "tech", "science")),
                    key=lambda c: (-c["score"], c["lane"], c["rank"]))[:10]:
        parts = []
        if c["cross_lanes"] >= 2:
            parts.append(f"关键词出现在 {c['cross_lanes']} 个栏目")
        parts.append(f"{c['lane_name']}第 {c['rank'] + 1} 名")
        parts.append(FIT_CATEGORY_PHRASE[c["category"]])
        recs.append({"title": c["title"], "gloss": c["gloss"], "link": c["link"],
                     "lane": c["lane"], "lane_name": c["lane_name"],
                     "score": c["score"], "reason": " · ".join(parts),
                     "category": c["category"],
                     "question": ""})
    avoid = []
    for c in sorted((c for c in uniq if c["fit"] <= 0.30 and c["rank"] < 10),
                    key=lambda c: (-c["heat_score"], c["lane"], c["rank"]))[:5]:
        worst = sorted(c["penalty"],
                       key=lambda p: -FIT_PENALTY_WEIGHT[p])[0]
        avoid.append({"title": c["title"], "gloss": c["gloss"],
                      "link": c["link"], "lane": c["lane"],
                      "lane_name": c["lane_name"], "score": c["score"],
                      "reason": FIT_PENALTY_LABEL[worst]})
    return recs, avoid


# Selective refresh: ONLY is a set of lane keys to refresh, or None for a
# full run. Set by `snapshot.py --only x,youtube,...`. Non-selected lanes
# are carried forward unchanged from the existing JSON (same preservation
# pattern as the facebook lane). Reddit sub-fetches are always skipped in
# a selective run (their old items are kept) to protect daily quotas and
# rate limits; the fragile lanes (TikTok, 小红书） are simply not listed.
ONLY = None
_XT_LANE_KEYS = ("x", "youtube", "tiktok", "douyin", "xiaohongshu",
                 "instagram", "facebook", "weird", "human", "gnews_us",
                 "gnews_cn", "bili", "baidu", "weibo", "hn", "gossip",
                 "adult")


def _xt_lane(key, breaker, old_entry, url, parse, headers=None):
    """hot_platform, unless selective mode skips this lane: then the old
    entry is carried forward unchanged (no fetch, no breaker changes)."""
    if ONLY is not None and key not in ONLY:
        return dict(old_entry or {"ok": False, "items": []})
    return hot_platform(breaker, old_entry, url, parse, headers=headers)


def build_x_trends(only=None):
    global ONLY
    ONLY = set(only) if only else None
    if ONLY is not None:
        unknown = sorted(ONLY - set(_XT_LANE_KEYS))
        if unknown:
            raise ValueError(f"unknown x-trends lanes: {', '.join(unknown)}")
    old = load_old("x-trends.json") or {}
    old_lanes = old.get("lanes", {}) if isinstance(old, dict) else {}
    lanes = {}
    lanes["x"] = _xt_lane("x", "xt-x", old_lanes.get("x"),
        "https://trends24.in/united-states/", _parse_xt_x, headers=BROWSER_UA)
    lanes["youtube"] = _xt_lane("youtube", "xt-yt", old_lanes.get("youtube"),
        "https://youtube.trends24.in/", _parse_xt_yt, headers=BROWSER_UA)
    lanes["tiktok"] = _xt_lane("tiktok", "xt-tt", old_lanes.get("tiktok"),
        "https://www.tikwm.com/api/feed/list?region=US&count=30", _parse_xt_tiktok,
        headers=BROWSER_UA)
    lanes["douyin"] = _xt_lane("douyin", "xt-dy", old_lanes.get("douyin"),
        "https://www.douyin.com/aweme/v1/web/hot/search/list/"
        "?device_platform=webapp&aid=6383&channel=channel_pc_web&count=20",
        _parse_xt_douyin,
        headers={**BROWSER_UA, "Referer": "https://www.douyin.com/"})
    # Xiaohongshu: third-party mirror JSON; its own ok flag + error travel
    # through. No breaker: the mirror fetch itself usually succeeds (200)
    # while its XHS board is empty/rate-limited — that is data state, not
    # a fetch failure to rest from.
    if ONLY is not None and "xiaohongshu" not in ONLY:
        lanes["xiaohongshu"] = dict(old_lanes.get("xiaohongshu")
                                    or {"ok": False, "items": []})
    elif cb_tripped("xt-xhs") and not cb_probe_due("xt-xhs"):
        lanes["xiaohongshu"] = cb_skipped(old_lanes.get("xiaohongshu"), "xt-xhs")
    else:
        st, body = fetch("https://solarhell.github.io/hot-search-crawler/latest.json",
                         headers=BROWSER_UA)
        if st == 200:
            try:
                items = _parse_xt_xhs(body)
                cb_record("xt-xhs", True)
                lanes["xiaohongshu"] = {"ok": True, "http": 200,
                    "source": "https://solarhell.github.io/hot-search-crawler/latest.json"
                              "（第三方镜像；小红书不开放官方热榜接口）",
                    "items": items, "updated_at": FETCHED_AT, "updated_at_cst": FETCHED_CST}
            except Exception as e:
                cb_record("xt-xhs", False)
                lanes["xiaohongshu"] = dict(
                    old_lanes.get("xiaohongshu") or {"ok": False, "items": []},
                    ok=False, http=st or 0,
                    source="https://solarhell.github.io/hot-search-crawler/latest.json",
                    error=str(e) or "第三方镜像暂无数据")
        else:
            cb_record("xt-xhs", False)
            lanes["xiaohongshu"] = dict(
                old_lanes.get("xiaohongshu") or {"ok": False, "items": []},
                ok=False, http=st or 0,
                source="https://solarhell.github.io/hot-search-crawler/latest.json",
                error=f"HTTP {st}" if st else "network failure")
    # Instagram / Facebook: no public trending endpoint (login walls).
    # Recorded every run; never invented items.
    for key, name, reason in (
            ("instagram", "Instagram", "无公开热榜接口（需登录）"),
            ("facebook", "Facebook", "无公开热榜接口")):
        lanes[key] = dict(old_lanes.get(key) or {"ok": False, "items": []},
                          ok=False, http=0,
                          source="无公开来源", error=reason)
    # Weird news: Oddity Central homepage (directly fetchable) + r/nottheonion.
    # Human stories: three Reddit subs; Weibo hot search only if all Reddit
    # subs fail this run (monitor 13's endpoint, no second fetcher).
    if ONLY is not None and "weird" not in ONLY:
        lanes["weird"] = dict(old_lanes.get("weird") or {"ok": False, "items": []})
    else:
        odd = hot_platform("xt-oddity", None, "https://www.odditycentral.com/",
                           _parse_xt_oddity, headers=BROWSER_UA)
        if ONLY is not None:
            # Selective run: skip Reddit (quota protection), keep its old
            # items so the lane doesn't lose that half every hour.
            old_rn = [it for it in (old_lanes.get("weird") or {}).get("items", [])
                      if it.get("src") == "reddit"][:8]
            rn_part = ("r/nottheonion", False, [], "本轮跳过（保护额度）",
                       old_rn, "skipped")
        else:
            rn_ok, rn_items, rn_err = _xt_reddit_sub("xt-nottheonion", "nottheonion", 8)
            rn_part = ("r/nottheonion", rn_ok, rn_items, rn_err)
        # Oddity Central is sliced to 12 only when the Reddit half actually
        # has items (fresh or kept) — otherwise it fills all 20, since
        # slicing unconditionally would shrink the lane whenever Reddit is
        # blocked (403/429 from datacenter IPs).
        rn_items = rn_part[2]
        rn_keep = rn_part[4] if len(rn_part) > 4 else []
        oc_cap = 12 if (rn_items or rn_keep) else 20
        lanes["weird"] = _xt_combine_lane(old_lanes.get("weird"), [
            ("Oddity Central", odd.get("ok"), odd.get("items", [])[:oc_cap],
             odd.get("error", "")),
            rn_part])
        lanes["weird"]["source"] = "https://www.odditycentral.com/"
    # Weibo hot search: fetched once, shared by the dedicated lane and the
    # human-stories fallback (monitor 13's endpoint, no second fetcher).
    # In a selective run it is fetched whenever the weibo lane or its
    # human-lane fallback is being refreshed; otherwise carried forward.
    wb_fetched = ONLY is None or "weibo" in ONLY or "human" in ONLY
    if wb_fetched:
        wb = hot_platform("xt-weibo", old_lanes.get("weibo"),
            "https://weibointl.api.weibo.cn/portal.php?ct=feed&a=search_topic",
            _parse_xt_weibo20)
    else:
        wb = dict(old_lanes.get("weibo") or {"ok": False, "items": []})
    lanes["weibo"] = wb if (ONLY is None or "weibo" in ONLY) else \
        dict(old_lanes.get("weibo") or {"ok": False, "items": []})
    if ONLY is not None and "human" not in ONLY:
        lanes["human"] = dict(old_lanes.get("human") or {"ok": False, "items": []})
    else:
        human_parts = []
        for sub, n, keep_n in (("AmItheAsshole", 7, 3), ("TrueOffMyChest", 7, 3),
                               ("HumansBeingBros", 6, 4)):
            if ONLY is not None:
                # Selective run: skip Reddit (quota protection). Keep a
                # small slice of each sub's old items (10 total) so the
                # fresh Weibo fallback still has room in the 20-item cap.
                old_sub = [it for it in (old_lanes.get("human") or {}).get("items", [])
                           if it.get("src") == "reddit" and
                           f"/r/{sub}/" in (it.get("link") or "")][:keep_n]
                human_parts.append((f"r/{sub}", False, [],
                                    "本轮跳过（保护额度）", old_sub, "skipped"))
            else:
                ok, items, err = _xt_reddit_sub("xt-" + sub.lower(), sub, n)
                human_parts.append((f"r/{sub}", ok, items, err))
        if not any(p[1] for p in human_parts):
            # All Reddit subs failed (or were skipped): Weibo fallback, but
            # only with data actually fetched this run — never present a
            # carried-forward Weibo list as fresh.
            if wb_fetched:
                human_parts.append(("微博热搜", wb.get("ok"), wb.get("items", []),
                                    wb.get("error", "")))
            else:
                human_parts.append(("微博热搜", False, [], "本轮未刷新"))
            lanes["human"] = _xt_combine_lane(old_lanes.get("human"), human_parts)
            lanes["human"]["source"] = "https://s.weibo.com/top/summary"
        else:
            lanes["human"] = _xt_combine_lane(old_lanes.get("human"), human_parts)
            lanes["human"]["source"] = "https://www.reddit.com/r/AmItheAsshole/top/?t=day"
    # News lanes.
    lanes["gnews_us"] = _xt_lane("gnews_us", "xt-gnews-us", old_lanes.get("gnews_us"),
        "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en",
        _parse_xt_gnews, headers=BROWSER_UA)
    lanes["gnews_cn"] = _xt_lane("gnews_cn", "xt-gnews-cn", old_lanes.get("gnews_cn"),
        "https://news.google.com/rss?hl=zh-CN&gl=CN&ceid=CN:zh",
        _parse_xt_gnews, headers=BROWSER_UA)
    lanes["bili"] = _xt_lane("bili", "xt-bili", old_lanes.get("bili"),
        "https://api.bilibili.com/x/web-interface/popular?ps=20",
        _parse_xt_bili, headers=BROWSER_UA)
    lanes["baidu"] = _xt_lane("baidu", "xt-baidu", old_lanes.get("baidu"),
        "https://top.baidu.com/api/board?platform=wise&tab=realtime",
        _parse_xt_baidu, headers=BROWSER_UA)
    lanes["hn"] = _xt_lane("hn", "xt-hn", old_lanes.get("hn"),
        "https://hn.algolia.com/api/v1/search?tags=front_page",
        _parse_xt_hn, headers=BROWSER_UA)
    # Gossip (2026-12-18 rework, Mao's call): Chinese entertainment
    # headlines filtered from the CN lanes + TMZ / Page Six / Us
    # Weekly RSS; Dexerto is backup
    # only. Heavy topics stay, tagged caution （慎发）. Adult: AVN industry
    # news RSS only. The 黑料 leak sites are deliberately NOT sources:
    # they distribute non-consensual leaked private material, and
    # linking them risks Mao's X account and blue check.
    if ONLY is not None and "gossip" not in ONLY:
        lanes["gossip"] = dict(old_lanes.get("gossip") or {"ok": False, "items": []})
    else:
        tmz = hot_platform("xt-tmz", None, "https://www.tmz.com/rss.xml",
                           _parse_xt_gnews, headers=BROWSER_UA)
        psx = hot_platform("xt-pagesix", None, "https://pagesix.com/feed/",
                           _parse_xt_gnews, headers=BROWSER_UA)
        usw = hot_platform("xt-usweekly", None,
                           "https://www.usmagazine.com/feed/",
                           _parse_xt_gnews, headers=BROWSER_UA)
        # Take extra candidates per source so the same-person cap
        # frees slots for other stories instead of shrinking the lane;
        # slice back to 8/6/6 after capping.
        en_items = []
        for name, res, n in (("TMZ", tmz, 14), ("Page Six", psx, 10),
                             ("Us Weekly", usw, 10)):
            for it in (res.get("items") or [])[:n]:
                en_items.append(dict(it, src=name, section="en"))
        en_items = _xt_cap_same_person(en_items, cap=3)
        capped = []
        for name, n in (("TMZ", 8), ("Page Six", 6), ("Us Weekly", 6)):
            capped += [i for i in en_items if i["src"] == name][:n]
        en_items = capped
        dex = None
        if len(en_items) < 12:  # Dexerto fills only on shortfall
            dex = hot_platform("xt-dexerto", None,
                               "https://www.dexerto.com/feed/",
                               _parse_xt_gnews, headers=BROWSER_UA)
            for it in (dex.get("items") or [])[:12 - len(en_items)]:
                en_items.append(dict(it, src="Dexerto", section="en"))
        cn_items = _xt_cn_entertainment(lanes, cap=8)
        parts = []
        if cn_items:
            parts.append(("中文娱乐", True, cn_items, ""))
        for name, res in (("TMZ", tmz), ("Page Six", psx),
                          ("Us Weekly", usw)):
            parts.append((name, res.get("ok"),
                          [i for i in en_items if i["src"] == name],
                          res.get("error", "")))
        if dex is not None:
            parts.append(("Dexerto（备源）", dex.get("ok"),
                          [i for i in en_items if i["src"] == "Dexerto"],
                          dex.get("error", "")))
        lanes["gossip"] = _xt_combine_lane(old_lanes.get("gossip"), parts,
                                           cap=30)
        if lanes["gossip"].get("items"):
            _xt_tag_caution(lanes["gossip"]["items"])
        lanes["gossip"]["source"] = "https://www.tmz.com/"
    lanes["adult"] = _xt_lane("adult", "xt-avn", old_lanes.get("adult"),
        "https://avn.com/feed/articles.rss",
        _parse_xt_gnews, headers=BROWSER_UA)
    # Chinese glosses for English-titled items (graceful fallback: None).
    # CJK titles return None without a request; only English lanes hit the
    # translate endpoint.
    for key, entry in lanes.items():
        if entry.get("ok") and entry.get("items"):
            if ONLY is None or key in ONLY:
                _xt_gloss_items(entry["items"])
    # Cross-platform overview themes + per-lane summaries (data only).
    lane_items = {k: v.get("items", []) for k, v in lanes.items() if v.get("ok")}
    idx = _xt_collect_terms(lane_items) if lane_items else {}
    overview = []
    ranked = _xt_rank_terms(idx, min_lanes=2)
    if len(ranked) < 8:
        # No (or few) cross-lane themes today: fill with the strongest
        # single-lane themes so the overview still answers "what is hot".
        # The lanes list on each theme keeps the distinction visible.
        seen_terms = {t for t, _ in ranked}
        ranked += [(t, e) for t, e in _xt_rank_terms(idx, min_lanes=1)
                   if t not in seen_terms][:8 - len(ranked)]
    for t, e in ranked[:8]:
        gloss = None if re.search(r"[\u4e00-\u9fff]", t) else _xt_gloss_one(t.lstrip("#"))
        examples = []
        for _, _, title in e["items"][:3]:
            if title not in examples:
                examples.append(title)
        overview.append({"theme": t, "gloss": gloss,
                         "lanes": sorted(e["lanes"]), "items": e["count"],
                         "examples": examples})
    meta = {"x": ("X", "美国"), "youtube": ("YouTube", "美国"),
            "tiktok": ("TikTok", "美国"), "instagram": ("Instagram", "—"),
            "facebook": ("Facebook", "—"), "douyin": ("抖音", "中国"),
            "xiaohongshu": ("小红书", "中国"),
            "weird": ("奇葩新闻", "全球"), "human": ("人性故事", "全球"),
            "gnews_us": ("Google 新闻·美国", "美国"),
            "gnews_cn": ("Google 新闻·中国", "中国"),
            "bili": ("B站热门", "中国"), "baidu": ("百度热搜", "中国"),
            "weibo": ("微博热搜", "中国"), "hn": ("Hacker News", "美国"),
            "gossip": ("八卦", "全球"), "adult": ("成人", "全球")}
    out_lanes = {}
    for key, entry in lanes.items():
        summary, sthemes = _xt_lane_summary(key, entry.get("items", []), idx) \
            if entry.get("ok") else ("", [])
        out_lanes[key] = dict(entry, name=meta[key][0], region=meta[key][1],
                              summary=summary, summary_themes=sthemes)
    # Recommendation layer: deterministic scoring (heat 0.30 / cross 0.30 /
    # fit 0.40); see _xt_recommendations. Lanes for the overview use the
    # raw entries; recommendations reuse the same idx clustering.
    recommendations, avoid = _xt_recommendations(lanes, idx, meta)
    t = time_fields(old, any(v.get("ok") for v in lanes.values()))
    save("x-trends.json", {
        "fetched_at": t["fetched_at"], "fetched_at_cst": t["fetched_at_cst"],
        "checked_at": t["checked_at"], "checked_at_cst": t["checked_at_cst"],
        "ok": any(v.get("ok") for v in lanes.values()),
        "source": "GitHub Actions snapshot (server-side) — see .github/workflows/snapshot.yml; "
                  "scheduled hourly at minute 17 (actual start varies). Browser direct fetch is "
                  "CORS-blocked for most of these sources.",
        "note": "Instagram / Facebook 无公开热榜接口（需登录），本栏不编造内容；小红书走第三方镜像，"
                "镜像被限流时该栏为空。英文标题附机器翻译中文对照（Google 免费接口），翻译失败时只显示原文。"
                "奇葩新闻：Oddity Central 首页 + r/nottheonion；人性故事：Reddit 三栏，Reddit 不可用时用微博热搜顶替。"
                "Reddit 常对服务器 IP 限流（403/429），失败时只显示能拿到的一边，各子来源状态见 lane.sources。"
                "新闻栏：Google 新闻 RSS（美/中）、B站热门、百度热搜、微博热搜、Hacker News（Algolia 前页）。"
                "八卦栏：中文娱乐（微博/抖音/百度/B站热搜筛出）"
                "+ TMZ / Page Six / Us Weekly RSS，Dexerto 仅作备源；重话题保留，"
                "涉性侵/未成年/死亡等标“慎发”。成人栏：AVN 行业新闻 RSS。"
                "黑料泄露站不接——那类站以真人隐私泄露、偷拍为主，挂链接危及账号。"
                "今日推荐优先 AI、科技与科学，热度占三成、栏目关键词重合占一成、主题匹配占六成。"
                "搜索页和旧条目不参加推荐。关键词重合不代表同一事件。",
        "overview": overview,
        "recommendations": recommendations,
        "avoid": avoid,
        "lanes": out_lanes})

# ------------------------------------------------------- quote-sources.json
# Mao 2026-12-25: new X account @qingye9db3 quote+interpretation lane.
# Roster = accounts Mao follows (49 from screenshots) + Beacon additions.
# Only public RSS/Atom feeds are fetched; X-only accounts are link cards
# (status link_only) and NEVER get fabricated latest posts. Media/politics
# group is marked caution in the Space, not removed or demoted.
QUOTE_GROUPS = {
    "ai_first": "AI 一手源",
    "ai_creators": "AI 博主 / 工具 / 视频",
    "industry_data_cn": "产业 / 数据 / 中文源",
    "media_caution": "媒体时政 · 慎引",
}
# (group, name, handle or "", feed url or "", note)
QUOTE_SOURCES = [
    # --- AI first-hand: Mao's list ---
    ("ai_first", "Greg Brockman", "gdb", "", "OpenAI 总裁"),
    ("ai_first", "Google DeepMind", "GoogleDeepMind", "https://deepmind.google/blog/rss.xml", "官方博客"),
    ("ai_first", "Google Antigravity", "antigravity", "", "Agent 开发平台"),
    ("ai_first", "Anthropic", "AnthropicAI", "", "官网新闻页"),
    ("ai_first", "Dario Amodei", "DarioAmodei", "", "Anthropic CEO"),
    ("ai_first", "Sam Altman", "sama", "", "OpenAI CEO"),
    ("ai_first", "OpenAI", "OpenAI", "https://openai.com/news/rss.xml", "官方新闻"),
    ("ai_first", "Yann LeCun", "ylecun", "", "质疑派 / AMI Labs"),
    ("ai_first", "Ethan Mollick", "emollick", "https://www.oneusefulthing.org/feed", "Wharton 教授 / Substack"),
    ("ai_first", "Sebastian Raschka", "rasbt", "https://magazine.sebastianraschka.com/feed", "ML 研究 / 杂志"),
    ("ai_first", "Simon Willison", "simonw", "https://simonwillison.net/atom/everything/", "Django 联合创始人 / 博客"),
    # --- AI first-hand: Beacon additions ---
    ("ai_first", "Andrej Karpathy", "karpathy", "https://karpathy.github.io/feed.xml", "长帖讲原理 / 博客"),
    ("ai_first", "Demis Hassabis", "demishassabis", "", "DeepMind CEO"),
    ("ai_first", "Jim Fan", "DrJimFan", "", "NVIDIA 机器人"),
    ("ai_first", "François Chollet", "fchollet", "", "Keras / ARC-AGI 质疑派"),
    ("ai_first", "Andrew Ng", "AndrewYNg", "", "AI 教育 / 落地"),
    ("ai_first", "Fei-Fei Li", "drfeifei", "", "空间智能"),
    ("ai_first", "Jeff Dean", "JeffDean", "", "Google 首席科学家"),
    ("ai_first", "AK", "_akhaliq", "", "新论文快讯"),
    ("ai_first", "Gary Marcus", "GaryMarcus", "", "AI 质疑派 / 对撞"),
    ("ai_first", "Hugging Face", "huggingface", "https://huggingface.co/blog/feed.xml", "开源模型官方博客"),
    # --- AI creators/tools/video: Mao's list ---
    ("ai_creators", "AI News | TestingCatalog", "testingcatalog", "", "AI 爆料 / 泄漏"),
    ("ai_creators", "Artificial Analysis", "ArtificialAnlys", "", "模型评测数据 / 官网"),
    ("ai_creators", "Rowan Cheung", "rowancheung", "https://www.therundown.ai/feed", "The Rundown AI 通讯"),
    ("ai_creators", "meng shao", "shao__meng", "", "AI 前沿解读 / Agent"),
    ("ai_creators", "ahhhhfs", "abskoop", "", "AI 工具 / TG 频道 t.me/abskoop"),
    ("ai_creators", "向阳乔木", "vista8", "", "PM / AI 产品"),
    ("ai_creators", "Min Choi", "minchoi", "", "AI 工具演示"),
    ("ai_creators", "Riley Brown", "rileybrown", "", "YouTuber / AI 应用"),
    ("ai_creators", "歸藏 guizang.ai", "op7418", "", "AIGC 周刊 / 设计"),
    ("ai_creators", "karminski-牙医", "karminski3", "", "KCORES / 硬件服务器"),
    ("ai_creators", "小互", "xiaohu", "", "xiaohu.ai / 前沿科技"),
    ("ai_creators", "Heather Cooper", "HBCoop_", "", "生成式 AI 影视"),
    ("ai_creators", "Umesh", "umesh_ai", "", "AI 影视创作"),
    ("ai_creators", "TechHalla", "techhalla", "", "科技工作流教程"),
    ("ai_creators", "INK", "0xInk_", "", "AI 设计策展"),
    ("ai_creators", "el.cine", "EHuanglu", "", "AI 影视导演"),
    ("ai_creators", "宝玉", "dotey", "", "海外 AI 信息翻译"),
    ("ai_creators", "Binkg", "dummerspast39", "", "反 AI 视角 / 对撞"),
    ("ai_creators", "Polymarket", "Polymarket", "", "预测市场 / 政治盘慎引"),
    # --- AI creators/video: Beacon additions ---
    ("ai_creators", "Runway", "runwayml", "", "AI 视频官方"),
    ("ai_creators", "Pika", "pika_labs", "", "AI 视频官方"),
    ("ai_creators", "Luma AI", "LumaLabsAI", "", "AI 视频官方"),
    ("ai_creators", "Midjourney", "midjourney", "", "AI 图像官方"),
    ("ai_creators", "Civitai", "Civitai", "", "开源模型社区"),
    # --- Industry / data / Chinese sources ---
    ("industry_data_cn", "Benedict Evans", "benedictevans", "https://www.ben-evans.com/benedictevans?format=rss", "年度科技报告 / 数据"),
    ("industry_data_cn", "Casey Newton", "CaseyNewton", "https://www.platformer.news/feed", "Platformer / 平台政策"),
    ("industry_data_cn", "Lenny Rachitsky", "lennysan", "https://www.lennysnewsletter.com/feed", "产品 / 增长"),
    ("industry_data_cn", "Ben Thompson", "benthompson", "", "Stratechery / 产业分析"),
    ("industry_data_cn", "Mark Gurman", "MarkGurman", "", "Apple 爆料一手"),
    ("industry_data_cn", "Paul Graham", "paulg", "", "创业观点 / 短句对撞"),
    ("industry_data_cn", "Our World in Data", "OurWorldInData", "https://ourworldindata.org/atom.xml", "数据图表"),
    ("industry_data_cn", "Pew Research", "pewresearch", "https://www.pewresearch.org/feed/", "民调数据"),
    ("industry_data_cn", "NASA", "NASA", "https://www.nasa.gov/rss/dyn/breaking_news.rss", "航天官方"),
    ("industry_data_cn", "SpaceX", "SpaceX", "", "航天官方"),
    ("industry_data_cn", "量子位", "", "https://www.qbitai.com/feed", "中文 AI 媒体 / 速度叙事"),
    ("industry_data_cn", "新智元", "", "https://aiera.com.cn/feed", "中文 AI 媒体 / 巨头动态"),
    ("industry_data_cn", "InfoQ 中文", "", "https://www.infoq.cn/feed", "工程 / 架构"),
    ("industry_data_cn", "机器之心", "", "", "jiqizhixin.com / 论文技术"),
    ("industry_data_cn", "晚点 LatePost", "", "", "latepost.com / 深度独家"),
    ("industry_data_cn", "36氪", "", "", "36kr.com / 融资快讯"),
    ("industry_data_cn", "虎嗅", "", "", "huxiu.com / 商业锋利"),
    ("industry_data_cn", "极客公园", "", "", "geekpark.net / 科技创新"),
    # --- Media / politics: monitor only, caution quoting ---
    ("media_caution", "Andrew Torba", "BasedTorba", "", "Gab CEO / 强政治立场"),
    ("media_caution", "New York Post", "nypost", "https://nypost.com/feed/", "纽约邮报"),
    ("media_caution", "The Kyiv Independent", "KyivIndependent", "", "乌克兰英文媒体"),
    ("media_caution", "South China Morning Post", "SCMPNews", "https://www.scmp.com/rss/91/feed", "南华早报"),
    ("media_caution", "Hu Xijin 胡锡进", "HuXijin_GT", "", "媒体人"),
    ("media_caution", "多伦多方脸", "torontobigface", "", "YouTube 评论"),
    ("media_caution", "王局志安", "wangzhian8848", "", "调查记者 / YouTube"),
    ("media_caution", "美国之音中文网", "VOAChinese", "", "VOA 中文"),
    ("media_caution", "RFI 华语", "RFI_Cn", "", "法国国际广播电台"),
    ("media_caution", "BBC News 中文", "bbcchinese", "https://feeds.bbci.co.uk/zhongwen/simp/rss.xml", "BBC 中文"),
    ("media_caution", "The Spectator Index", "spectatorindex", "", "数据快讯"),
    ("media_caution", "AFP", "AFP", "", "法新社"),
    ("media_caution", "Bloomberg", "business", "https://feeds.bloomberg.com/markets/news.rss", "彭博市场"),
    ("media_caution", "Financial Times", "FT", "https://www.ft.com/rss/home", "金融时报"),
    ("media_caution", "Al Jazeera English", "AJEnglish", "https://www.aljazeera.com/xml/rss/all.xml", "半岛电视台"),
    ("media_caution", "BBC News (World)", "BBCWorld", "https://feeds.bbci.co.uk/news/world/rss.xml", "BBC 世界"),
    ("media_caution", "The Associated Press", "AP", "", "美联社"),
    ("media_caution", "Reuters", "Reuters", "", "路透社"),
    ("media_caution", "李老师不是你老师", "whyyoutouzhele", "", "Telegram 投稿源"),
    ("media_caution", "WSJ", "WSJ", "https://feeds.a.dj.com/rss/RSSWorldNews.xml", "华尔街日报世界"),
    ("media_caution", "NYT", "nytimes", "https://rss.nytimes.com/services/xml/rss/nyt/HomePage.xml", "纽约时报"),
    ("media_caution", "The Guardian", "guardian", "https://www.theguardian.com/world/rss", "卫报世界"),
    ("media_caution", "Nikkei Asia", "NikkeiAsia", "https://asia.nikkei.com/rss/feed/nar", "日经亚洲"),
    ("media_caution", "DW 中文", "dw_chinese", "https://rss.dw.com/rdf/rss-chi-all", "德国之声中文"),
    ("media_caution", "MIT Technology Review", "techreview", "https://www.technologyreview.com/feed/", "科技评论"),
    ("media_caution", "WIRED", "WIRED", "https://www.wired.com/feed/rss", "连线"),
    ("media_caution", "The Verge", "verge", "https://www.theverge.com/rss/index.xml", "科技媒体"),
    ("media_caution", "Ars Technica", "arstechnica", "https://feeds.arstechnica.com/arstechnica/index", "硬核科技"),
    ("media_caution", "Rest of World", "restofworld", "https://restofworld.org/feed/latest/", "全球科技"),
    ("media_caution", "Axios", "axios", "https://api.axios.com/feed/", "快讯体新闻"),
    ("media_caution", "Semafor", "semafor", "https://www.semafor.com/rss.xml", "全球新闻"),
    ("media_caution", "The Economist", "TheEconomist", "", "经济学人"),
]


_QS_TRACKING_PARAMS = {"fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid",
                       "igshid", "spm", "ref_src", "ref_url", "_hsenc", "_hsmi"}


def _qs_normalize_url(url):
    """Canonical form for dedupe: lowercase scheme/host, drop tracking
    params (utm_* etc.) and fragment, strip a trailing slash. The
    item's stored url is left untouched; this is only the dedupe key."""
    import urllib.parse
    try:
        p = urllib.parse.urlsplit((url or "").strip())
    except Exception:
        return (url or "").strip()
    if not p.netloc:
        return (url or "").strip()
    query = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in _QS_TRACKING_PARAMS]
    path = p.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit(
        (p.scheme.lower(), p.netloc.lower(), path,
         urllib.parse.urlencode(query), ""))


def _qs_parse_published(s):
    """Best-effort parse of RSS/Atom date strings -> aware datetime|None."""
    if not s or not isinstance(s, str):
        return None
    s = s.strip()
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(s)
        if dt is not None:
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _qs_merge_items(new_items, old_items, fetched_at, limit=5, legacy_seen_at=None):
    """Merge a fresh feed pull with the previous snapshot's items.

    - dedupe by normalised URL (tracking params ignored), feed order kept
    - an item already in the old snapshot keeps its first_seen_at;
      a genuinely new item gets first_seen_at = this fetch
    - last_seen_at moves only for items present in this pull; old items
      filling the remaining slots (up to `limit`) keep their old stamps
    - published > first observation + 1h is flagged time_anomaly (kept, not
      dropped: some feeds mislabel timezones, e.g. InfoQ)
    Legacy items without stamps get legacy_seen_at (the old snapshot's
    fetched_at) as both stamps rather than pretending they are new."""
    fetch_dt = _parse_ts(fetched_at) or NOW_UTC
    old_by_key = {}
    for it in old_items or []:
        if isinstance(it, dict) and it.get("url"):
            old_by_key.setdefault(_qs_normalize_url(it["url"]), it)

    def stamp(item, first_seen, last_seen):
        out = dict(item)
        out["first_seen_at"] = first_seen
        out["last_seen_at"] = last_seen
        pub = _qs_parse_published(out.get("published"))
        first_dt = _parse_ts(first_seen) or fetch_dt
        out["time_anomaly"] = bool(pub and pub > min(first_dt, fetch_dt) + timedelta(hours=1))
        return out

    merged, seen = [], set()
    for it in new_items or []:
        if not isinstance(it, dict) or not it.get("url"):
            continue
        key = _qs_normalize_url(it["url"])
        if key in seen:
            continue
        seen.add(key)
        prev = old_by_key.get(key)
        if prev is None:
            first = fetched_at  # genuinely new this pull
        else:
            first = prev.get("first_seen_at") or legacy_seen_at or fetched_at
        merged.append(stamp(it, first, fetched_at))
        if len(merged) >= limit:
            return merged
    for it in old_items or []:
        if len(merged) >= limit:
            break
        if not isinstance(it, dict) or not it.get("url"):
            continue
        key = _qs_normalize_url(it["url"])
        if key in seen:
            continue
        seen.add(key)
        first = it.get("first_seen_at") or legacy_seen_at or fetched_at
        last = it.get("last_seen_at") or legacy_seen_at or first
        merged.append(stamp(it, first, last))
    return merged


def _qs_stats(sources):
    """Top-level summary so partial failure is visible at a glance."""
    status_counts = {}
    total_items = sources_with_items = x_direct = 0
    for s in sources:
        status_counts[s.get("status", "unknown")] = status_counts.get(s.get("status", "unknown"), 0) + 1
        items = s.get("items") or []
        total_items += len(items)
        if items:
            sources_with_items += 1
        for it in items:
            if _ef_x_status(it.get("url")):
                x_direct += 1
    return {"total_sources": len(sources),
            "status_counts": status_counts,
            "sources_with_items": sources_with_items,
            "total_items": total_items,
            "x_direct_link_count": x_direct}


def _qs_parse_feed(body, limit=5):
    """Parse RSS 2.0 or Atom into [{title,url,published}]."""
    try:
        root = ET.fromstring(body)
    except Exception:
        # Some feeds (e.g. aiera.com.cn) ship malformed XML; regex fallback.
        text = body.decode("utf-8", "ignore")
        out = []
        for block in re.findall(r"<item[ >].*?</item>", text, re.S)[:limit]:
            tm = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", block, re.S)
            lm = re.search(r"<link>(.*?)</link>", block, re.S)
            pm = re.search(r"<pubDate>(.*?)</pubDate>", block, re.S)
            if tm and lm:
                out.append({"title": html.unescape(tm.group(1)).strip()[:220],
                            "url": html.unescape(lm.group(1)).strip(),
                            "published": pm.group(1).strip() if pm else ""})
        return out
    def local(tag):
        return tag.rsplit("}", 1)[-1]
    items = []
    for node in root.iter():
        if local(node.tag) not in ("item", "entry"):
            continue
        title = url = published = updated = fragment = ""
        for child in node:
            t = local(child.tag)
            if t == "title" and child.text:
                title = html.unescape(child.text).strip()
            elif t == "link" and child.get("rel", "alternate") == "alternate":
                url = (child.get("href") or (child.text or "")).strip()
            elif t in ("pubDate", "published", "date") and child.text and not published:
                published = child.text.strip()
            elif t == "updated" and child.text:
                updated = child.text.strip()
            elif t in ("content", "encoded", "description", "summary") and child.text:
                if len(child.text) > len(fragment):
                    fragment = child.text
        if title and url:
            item = {"title": title[:220], "url": url, "published": published}
            if updated:
                item["updated"] = updated
            if fragment:
                from page_signals import extract
                signals = extract(fragment, url)
                if signals:
                    item["rss_signals"] = signals
            items.append(item)
        if len(items) >= limit:
            break
    return items


def build_quote_sources():
    import concurrent.futures
    old = load_old("quote-sources.json") or {}
    old_by_key = {(s.get("group"), s.get("name")): s for s in old.get("sources", [])}

    legacy_seen_at = old.get("fetched_at")  # stamp for pre-first_seen items

    def prev_success(prev):
        if prev.get("last_success_at"):
            return prev["last_success_at"]
        # Legacy snapshot: an ok source was fresh at the old fetched_at.
        return legacy_seen_at if prev.get("status") == "ok" else None

    def one(entry):
        group, name, handle, feed, note = entry
        base = {"group": group, "name": name, "handle": handle,
                "x_url": f"https://x.com/{handle}" if handle else "",
                "feed": feed, "note": note}
        prev = old_by_key.get((group, name)) or {}
        if not feed:
            return dict(base, status="link_only", items=[],
                        last_success_at=prev_success(prev), item_count=0)
        st, body = fetch(feed, timeout=15)
        items = _qs_parse_feed(body, limit=5) if st == 200 and body else []
        if items:
            merged = _qs_merge_items(items, prev.get("items"), FETCHED_AT,
                                     limit=5, legacy_seen_at=legacy_seen_at)
            return dict(base, status="ok", items=merged,
                        last_success_at=FETCHED_AT, item_count=len(merged))
        if prev.get("items"):
            kept = _qs_merge_items([], prev["items"], FETCHED_AT,
                                   limit=5, legacy_seen_at=legacy_seen_at)
            return dict(base, status="stale", items=kept,
                        last_success_at=prev_success(prev), item_count=len(kept))
        return dict(base, status="unavailable", items=[],
                    last_success_at=prev_success(prev), item_count=0)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        sources = list(ex.map(one, QUOTE_SOURCES))
    from extra_sources import extend
    sources = extend(sources, FETCHED_AT, lambda url, timeout: _fetch_once(url, timeout, UA),
                     _qs_parse_feed, old, _qs_merge_items)
    any_fresh = any(s["status"] == "ok" for s in sources)
    stats = _qs_stats(sources)
    print("quote-sources stats:", json.dumps(stats, ensure_ascii=False))
    t = time_fields(old, any_fresh)
    save("quote-sources.json", {
        "fetched_at": t["fetched_at"], "fetched_at_cst": t["fetched_at_cst"],
        "checked_at": t["checked_at"], "checked_at_cst": t["checked_at_cst"],
        "ok": any_fresh,
        "groups": QUOTE_GROUPS,
        "stats": stats,
        "note": "引用源栏：Mao 新号关注名单 + Beacon 补充。采集公开 RSS/Atom、发布记录与核对过的官网文章，每源最多 5 条"
                "（规范化 URL 去重，保留 first_seen_at）；"
                "X-only 账号为 link_only 跳转卡，不编造最新帖；抓取失败保留旧条目并标 stale，"
                "无旧条目标 unavailable。媒体时政组只监测、引用慎引，不删不降权。",
        "sources": sources})

# ------------------------------------------------------- editorial-feed.json
# 2026-12-25: unified public material feed for the new X account's editors
# (Beacon + Dot read the same file at the top of the hour). Public-source
# facts only: no angles, no unpublished drafts, no preferences. Selection
# is independent of the old hot-list logic -- it reads raw lanes/items
# directly and NEVER consults recommendations/avoid or _xt_fit, so an AI
# topic is neither auto-included nor penalised here.
_EF_INPUTS = ("x-trends.json", "hot.json", "trends.json", "quote-sources.json",
              "ph.json", "oss.json", "prices.json")
_EF_SKIP_LANES = {"adult", "gossip"}  # new account carries no gossip/adult
_EF_TRAFFIC_LANES = {"weibo", "douyin", "baidu", "bili", "youtube", "tiktok",
                     "human", "weird", "gnews_us", "gnews_cn", "xiaohongshu",
                     "instagram", "facebook", "x", "toutiao", "zhihu"}
_EF_PLATFORM = {"weibo": "微博", "douyin": "抖音", "bili": "Bilibili",
                "baidu": "百度", "toutiao": "今日头条", "zhihu": "知乎",
                "x": "X", "x_us": "X", "youtube": "YouTube", "tiktok": "TikTok",
                "xiaohongshu": "小红书", "instagram": "Instagram",
                "facebook": "Facebook", "hn": "Hacker News",
                "gnews_us": "Google News", "gnews_cn": "Google News",
                "human": "微博", "weird": "Oddity Central"}
# ai_first grade split: official orgs = vendor, individual researchers =
# independent, anything unlisted = unknown (never dressed up as first-hand).
_EF_VENDOR_NAMES = {"Google DeepMind", "Google Antigravity", "Anthropic",
                    "OpenAI", "Hugging Face"}
_EF_INDEPENDENT_NAMES = {"Greg Brockman", "Dario Amodei", "Sam Altman",
                         "Yann LeCun", "Ethan Mollick", "Sebastian Raschka",
                         "Simon Willison", "Andrej Karpathy", "Demis Hassabis",
                         "Jim Fan", "François Chollet", "Andrew Ng",
                         "Fei-Fei Li", "Jeff Dean", "AK", "Gary Marcus"}


def _ef_load(name):
    """(obj|None, status) -- a missing/corrupt input is reported, not fatal."""
    try:
        with open(os.path.join(DATA, name), encoding="utf-8") as f:
            obj = json.load(f)
    except Exception as e:
        return None, {"fetched_at_cst": None, "ok": False,
                      "error": f"{type(e).__name__}: {e}"[:160]}
    if not isinstance(obj, dict):
        return None, {"fetched_at_cst": None, "ok": False,
                      "error": "top level is not an object"}
    if LIVE_ENRICHMENT and obj.get("checked_at") and obj["checked_at"] != FETCHED_AT:
        obj = dict(obj, ok=False, _old_run=True)
    return obj, {"fetched_at": obj.get("fetched_at"),
                 "checked_at": obj.get("checked_at"),
                 "fetched_at_cst": obj.get("fetched_at_cst"),
                 "ok": bool(obj.get("ok", True))}


def _ef_norm_title(t):
    # Exact-ish normalisation only: case/space/punctuation. No fuzzy match,
    # so two different stories about the same person never merge.
    return re.sub(r"[\s\W_]+", "", (t or "").lower(), flags=re.UNICODE)


# Supplemental editorial evidence. No user history, screenshots or drafts in public data.
from urllib.parse import urlsplit as _split


def _ef_x_id(url):
    match = re.fullmatch(
        r"https?://(?:www\.|mobile\.)?(?:twitter|x)\.com/(?:[A-Za-z0-9_]{1,15}|i/web)/status/([1-9][0-9]{0,19})/?(?:[?#][^\s]*)?",
        str(url or "").strip(), re.I | re.ASCII)
    return match.group(1) if match else None


def _ef_x_status(url):
    return bool(_ef_x_id(url))


def _ef_discovery_url(url):
    """Only HTTP(S) leads. A lead is never treated as verified evidence."""
    if not isinstance(url, str) or len(url) > 4096 or re.search(r"[\s\\\x00-\x1f]", url):
        return None
    try:
        u = _split(url)
        if (u.scheme in ("https", "http") and u.hostname and u.username is None
                and u.password is None and u.port in (None, 80, 443)):
            return url
    except ValueError:
        pass
    return None


def _ef_is_search_link(url):
    if not _ef_discovery_url(url):
        return True
    u = _split(url)
    host = u.hostname.lower().rstrip(".")
    path = u.path.lower().rstrip("/")
    if not path:
        return True
    def under(site):
        return host == site or host.endswith("." + site)
    if under("x.com") or under("twitter.com"):
        return not _ef_x_status(url)
    if host in ("news.google.com", "trends.google.com", "s.weibo.com", "search.bilibili.com",
                "t.co", "bit.ly", "tinyurl.com", "t.cn", "lnkd.in", "xhslink.com"):
        return True
    if under("baidu.com") and path in ("/s", "/from", "/baidu", "/link"):
        return True
    if under("google.com") and path == "/url":
        return True
    return bool(re.search(r"/(?:search|search_result|search-results|results|trending)(?:/|$)", path))


def _ef_key(platform, title, link):
    # Collapse the same X ID even across www/mobile, tracking parameters and aliases.
    if not link or _ef_is_search_link(link):
        return f"{platform}|{_ef_norm_title(title)}"
    sid = _ef_x_id(link)
    return "x-status:" + sid if sid else _qs_normalize_url(link)


# These links were checked against the cited articles. A new article from
# the same author does NOT inherit them just because its title is similar.
_EF_EARLIER = {
    "https://www.oneusefulthing.org/p/machines-i-built-in-my-sleep": (
        "2023-09-16", "Centaurs and Cyborgs on the Jagged Frontier",
        "https://www.oneusefulthing.org/p/centaurs-and-cyborgs-on-the-jagged"),
    "https://openai.com/index/surprising-agent-behavior-in-eim1": (
        "2026-12-20", "EIM-1 初报（12 月 23 日追加了复查结果）",
        "https://openai.com/safety-alignment/misalignment-reports/"
        "unexpected-goal-drift-during-use-of-an-internal-model-outside-its-approved-safety-case/"),
    "https://huggingface.co/blog/LiquidAI/lfm3-dflash2": (
        "2026-02-05", "DFlash: Block Diffusion for Flash Speculative Decoding",
        "https://huggingface.co/papers/2602.06036"),
    "https://simonwillison.net/2026/Dec/23/boris-cherny": (
        "2026-12-21", "We are entering the software singularity",
        "https://borischerny.com/ai/2026/12/21/software-singularity.html"),
}


def _ef_refs(row, old):
    refs = []
    url = row["evidence"].get("url")
    if not url:
        return refs
    entry = _EF_EARLIER.get(_qs_normalize_url(url))
    if (entry and not (set(row.get("time_flags", [])) - {"older_than_7d"}) and row.get("published_at")
            and row["published_at"][:10] > entry[0]):
        refs.append(dict(kind="prior_source", date=entry[0], title=entry[1], url=entry[2]))
    prev = (old.get("observation") or {}).get("current") or {}
    previous = old.get("evidence") or {}
    # Save at most two earlier newspaper headline versions, never claim
    # a change in wording proves a change in the underlying facts.
    if (any(k.startswith("quote:") for k in row.get("lanes", [])) and previous.get("url")
            and _qs_normalize_url(url) == _qs_normalize_url(previous["url"])):
        if (old.get("title") and old["title"] != row["title"] and prev.get("valid") and
                row["observation"].get("previous") == prev and not row["time_flags"]
                and not old.get("time_flags")):
            refs.append(dict(kind="earlier_title", date=prev["at"], title=old["title"], url=url))
        for item in old.get("history_refs") or []:
            if isinstance(item, dict) and item.get("kind") == "earlier_title" and item.get("url") == url:
                refs.append({k: item.get(k) for k in ("kind","date","title","url")})
    return [r for r in refs if r["kind"] == "prior_source"] + [
        r for r in refs if r["kind"] == "earlier_title"][:2]


def _ef_group_reprints(rows):
    """Merge long exact headlines only across different publishers on the
    same rolling 24-hour window. Preserve every link. One headline is not independent
    confirmation. Rank, timestamp and heat remain tied to one source."""
    seen, out = {}, []
    # Where one publisher has a bad clock, keep the trusted primary and
    # group on first discovery only if *both* discovery stamps are available.
    for row in sorted(rows, key=lambda v: bool(v["time_flags"])):
        e = row["evidence"]
        stamp = row.get("published_at")
        clock_bad = row["time_flags"] == ["clock_conflict"]
        if (e["type"] != "web_original" or not stamp or (row["time_flags"] and not clock_bad)
                or not any(k.startswith("quote:") for k in row["lanes"])):
            out.append(row)
            continue
        title = " ".join(row["title"].split())
        if len(title) < 24:
            out.append(row)
            continue
        dt = _parse_ts(stamp)
        if not dt:
            out.append(row)
            continue
        # Each group spans less than 24 hours, even if a reprint crosses
        # local midnight. Never chain a third day onto an intermediate copy.
        host = _split(e["url"]).hostname
        groups = seen.setdefault(title, [])
        seen_at = _parse_ts(row.get("source_first_seen_at"))
        group = next((g for g in groups
                      if host not in g["hosts"]
                      and (not clock_bad or (seen_at and g["seen_at"] and
                           abs(g["seen_at"] - seen_at) < timedelta(hours=24)))
                      and not set(row["platforms"]).intersection(g["row"]["platforms"])
                      and max(g["last"],dt)-min(g["first"],dt) < timedelta(hours=24)), None)
        if group is None:
            if not clock_bad:
                groups.append(dict(row=row, hosts={host}, first=dt, last=dt, seen_at=seen_at))
            out.append(row)
            continue
        other = group["row"]
        group["hosts"].add(host)
        group["first"] = min(group["first"],dt)
        group["last"] = max(group["last"],dt)
        for name in ("platforms","paths","lanes"):
            other[name] = list(dict.fromkeys(other[name]+row[name]))
        other["platform_count"] = len(other["platforms"])
        other["independent_sources"] = 1
        other.setdefault("related_reports", []).append({
            "url": e["url"],"platforms": row["platforms"],"published_at": stamp,
            "time_flags": row["time_flags"], "event_id": row.get("event_id"),
            "relation": "exact_headline_clock_conflict" if clock_bad else "exact_headline_within_24h"})
        other["evidence"]["repost_url"] = other["evidence"].get("repost_url") or e["url"]
    return out


def _ef_heat(v):
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        m = re.match(r"\s*([\d,]+)", v)
        if m:
            return int(m.group(1).replace(",", ""))
    return None


def _ef_clue(kind, title, extra=""):
    t = (title or "").lower()
    if kind == "prices":
        base = "查厂商官网价与适用档位，渠道价与官价分开，算同一用量差多少"
    elif kind == "oss":
        base = "查周增基线日期与最近推送时间，star 不证明使用人数或迁移"
    elif kind == "ph":
        base = "查谁今天实际能用、是否候补，演示与开放分开"
    elif any(k in t for k in ("faster", "speed", "提速", "加速", "tokens/s",
                              "latency", "延迟", "benchmark", "跑分")):
        base = "查测试口径（硬件/版本/对照组）与普通人实际等待时间的变化"
    elif any(k in t for k in ("launch", "release", "发布", "上线", "开放",
                              "introducing", "announce", "推出")):
        base = "查谁今天实际能用、可用地区与平台，官宣与开放分开"
    elif kind == "quote":
        base = "打开原文读上下文与脚注，找能改变判断的条件或反例"
    else:
        base = "查原发帖/原文与发布时间，转载与原发分开计"
    return base + (f"；{extra}" if extra else "")


def _ef_sample(obj, segment=None, *, observed=None, failed=False):
    """The source owns the clock. Building the feed never advances it."""
    segment = segment or {}
    stamp = observed or (None if failed else segment.get("updated_at"))
    failed = failed or bool(obj.get("_old_run")) or not segment.get("ok", obj.get("ok", True))
    if not stamp and not failed:
        stamp = obj.get("fetched_at")
    return stamp, failed or not _parse_ts(stamp)


def _ef_observe(ev, old):
    """Only compare strictly increasing measurements on the SAME scale.

    Older editions used generation time and mixed lanes. Do not turn that
    data into a baseline. A stale row may display its last successful value
    but can't introduce a new point or become a false fresh baseline.
    """
    prev = (old.get("observation") or {}).get("current") or {}
    current = {"at": ev["_sample_at"], "source": ev["_sample_source"],
               "rank": ev["rank"], "heat": ev["heat"], "valid": not ev["_stale"]}
    a, b = _parse_ts(prev.get("at")), _parse_ts(current["at"])
    same = prev.get("source") == current["source"]
    if same and a and prev.get("valid") and (ev["_stale"] or not b or b < a):
        ev["_stale"] = True
        ev["rank"], ev["heat"] = prev.get("rank"), prev.get("heat")
        return {"current": prev, "previous": None, "change": None}
    change = baseline = None
    if same and prev.get("valid") and current["valid"] and a and b and b > a:
        baseline = prev
        delta = {}
        for field in ("rank", "heat"):
            x, y = prev.get(field), current[field]
            delta[field + "_delta"] = y - x if x is not None and y is not None else None
        if any(v is not None for v in delta.values()):
            change = dict(delta, from_at=prev["at"], to_at=current["at"])
    return {"current": current, "previous": baseline, "change": change}


def build_current_sources():
    from current_sources import collect
    obj = collect(FETCHED_AT, lambda url: _fetch_once(url, 7, UA))
    save("current-sources.json", obj)


def build_public_posts(fast=False):
    from public_posts import collect, valid
    quotes = load_old("quote-sources.json") or {}
    leads = []
    for name in ("current-sources.json", "x-trends.json"):
        obj = load_old(name) or {}
        groups = [obj] if name == "current-sources.json" else [
            v for k, v in obj.get("lanes", {}).items() if k not in _EF_SKIP_LANES and v.get("ok")]
        for group in groups:
            leads.extend(r.get("url") or r.get("link") for r in group.get("items", []))
    for src in quotes.get("sources", []):
        if src.get("group") == "media_caution" or src.get("status") != "ok":
            continue
        for article in src.get("items", []):
            leads.extend((article.get("rss_signals") or {}).get("x_leads", []))
    for item in (load_old("source-evidence.json") or {}).get("items", {}).values():
        if item.get("status") == "ok":
            leads.extend(item.get("x_leads", []))
    links = list(dict.fromkeys(v for v in leads if _ef_x_status(v)))
    from concurrent.futures import ThreadPoolExecutor
    import author_feeds
    previous = load_old("post-index.json") or {}
    now = int(_parse_ts(FETCHED_AT).timestamp())
    sources = quotes.get("sources", [])
    roster = {str(s["handle"]).lower() for s in sources if s.get("handle")
              and s.get("group") in ("ai_first","ai_creators","industry_data_cn")}
    roster -= {str(s.get("handle")).lower() for s in sources if s.get("group")=="media_caution"}
    covered = {r["handle"] for r in previous.get("items",[]) if valid(r,now)}
    with ThreadPoolExecutor(max_workers=1) as bg:
        prior_feeds = dict(previous.get("authors") or {})
        # Older snapshots already recorded the missing handles in coverage.
        if "waiting" not in prior_feeds and previous.get("hour_requests",0) >= 24:
            prior_feeds["waiting"] = (previous.get("coverage") or {}).get("roster_unverified",[])
        job = bg.submit(author_feeds.collect,roster,covered,prior_feeds,now,paced=True)
        data = collect(sources,previous,FETCHED_AT,leads=links,live=True,fast=fast,
                       supplements=True,author_result=job.result)
    print("post-index stats:", data["stats"])
    save("post-index.json", data)
    # RSS/article status and X coverage are independent dimensions.
    if not fast and quotes.get("checked_at") == FETCHED_AT:
        active = [r for r in data.get("items", []) if valid(r, int(_parse_ts(FETCHED_AT).timestamp()))]
        n = linked = 0
        for src in quotes.get("sources", []):
            src.pop("verified_posts", None)
            handle = str(src.get("handle") or "").lower()
            if not handle or src.get("group") == "media_caution":
                continue
            urls = [{key: r[key] for key in ("url", "published_at", "verified_at")}
                    for r in active if r["handle"].lower() == handle]
            if urls:
                src["verified_posts"] = urls
                n += len(urls)
                linked += int(src.get("status") == "link_only")
        quotes.setdefault("stats", {}).update(verified_x_posts=n, link_only_with_verified_posts=linked)
        save("quote-sources.json", quotes)
    return data


def x_updates(index, now_iso):
    """Latest verified links on their own clock. No new editorial numbering."""
    from public_posts import valid, _epoch
    now = _epoch(now_iso)
    current = index.get("checked_at") == now_iso
    rows = [p for p in index.get("items", []) if current and valid(p, now)
            and now - _epoch(p["published_at"]) <= 10800]
    rows.sort(key=lambda r: int(r["id"]), reverse=True)
    recent = [p for p in rows if now - _epoch(p["published_at"]) <= 3600]
    live = index.get("live") or {}
    return dict(checked_at=index.get("checked_at"), live_checked_at=live.get("checked_at"),
                live_reused=bool(live.get("reused")), live=live.get("state"),
                latest_live_candidate_at=(index.get("stats") or {}).get("latest_live_candidate_at",live.get("latest_at")),
                author_feed_state=(index.get("authors") or {}).get("state"),
                author_feed_checked_at=(index.get("authors") or {}).get("checked_at"),
                ok=bool(current and index.get("ok")), partial=bool(not current or index.get("partial")),
                within_15m=sum(now - _epoch(p["published_at"]) <= 900 for p in recent),
                within_1h=len(recent), authors_within_1h=len({r["handle"].lower() for r in recent}),
                latest_post_at=rows[0]["published_at"] if rows else None,
                items=[{k:p[k] for k in ("id","handle","published_at","verified_at","url",
                                         "excerpt","verification","prefix_chars","media","discovery") if k in p}
                       for p in rows],
                note="近3小时的X原帖，按帖号与主列表去重。核对作者、帖号和正文前缀，不代表事实核实。按发布时间判断时效。")


def refresh_x_only():
    # Never advance the hourly edition, observations, trend history or source clocks.
    files = {name:load_old(name) for name in ("editorial-feed.json","editorial-brief.json")}
    editions = {(doc or {}).get("generated_at") for doc in files.values()}
    if len(editions) != 1 or None in editions:
        raise RuntimeError("No matching hourly feed and brief")
    from public_posts import _epoch, LIVE_INTERVAL
    last = load_old("post-index.json") or {}
    if 0 <= _epoch(FETCHED_AT) - _epoch((last.get("live") or {}).get("checked_at")) < LIVE_INTERVAL:
        print("Recent X check already present")
        return
    data = build_public_posts(fast=True)
    updates = x_updates(data, FETCHED_AT)
    for name, doc in files.items():
        doc["x_updates"] = updates
        save(name, doc)
    if not updates["ok"] or updates["partial"] or updates["live"] not in ("ok","empty"):
        print("::warning::X update is incomplete, inspect post-index.json")
    print("X update", FETCHED_AT, "posts within 1h", updates["within_1h"],
          "authors", updates["authors_within_1h"])


def _calendar_flag(display_date, now):
    # Month or day on the source page. Never turn it into a fictitious hour.
    import calendar
    try:
        fields = [int(x) for x in display_date.split("-")]
        if len(fields) not in (2, 3):
            return None
        first = datetime(*fields[:2], fields[2] if len(fields) == 3 else 1).date()
        last = first if len(fields) == 3 else first.replace(day=calendar.monthrange(*fields)[1])
        today = now.astimezone(CST).date()
        if first > today + timedelta(days=1):
            return "future"
        if last < today - timedelta(days=7):
            return "older_than_7d"
    except (AttributeError, ValueError, OverflowError):
        pass
    return None


def enrich_materials(rows, prev, gen_at, rss, prices, posts):
    from page_signals import enrich
    from story_history import update
    old_pages = load_old("source-evidence.json") or {}
    for row in rows:
        url = row["evidence"].get("url")
        if url in rss:
            row["rss_signals"], row["rss_fetched_at"] = rss[url]
        if url in prices:
            row["price_per_m"] = prices[url]
    items = enrich(rows, old_pages.get("items", {}), gen_at, online=LIVE_ENRICHMENT)
    for row in rows:
        row.pop("rss_signals", None)
        row.pop("rss_fetched_at", None)
        e = row["evidence"]
        item = items.get(row["event_id"]) or {}
        if item:
            e["source_status"] = item["status"]
        if item.get("status") == "ok":
            if item.get("excerpt"):
                e.update(read_status="excerpt_only", source_excerpt=item["excerpt"],
                         excerpt_origin=item.get("excerpt_origin"), excerpt_at=item.get("fetched_at"))
            if item.get("media"):
                e["media"] = item["media"][:2]
        post = posts.get(_ef_x_id(e.get("url")))
        if post:
            if post.get("media"):
                e["media"] = post["media"]
            e.update(url=post["url"], read_status="excerpt_only",
                     source_excerpt=post["excerpt"], excerpt_origin="x_oembed",
                     verification=post["verification"], verified_at=post["verified_at"],
                     prefix_chars=post.get("prefix_chars", 24))
    save("source-evidence.json", dict(schema_version=1, generated_at=gen_at,
         note="按 event_id 查原文片段、章节、数字与媒体。x_leads 仅为待核链接。stale 仅供查旧。",
         stats=dict(indexed=len(items), with_excerpt=sum(bool(i.get("excerpt")) for i in items.values()),
                    with_media=sum(bool(i.get("media")) for i in items.values()),
                    page_ok=sum(i.get("page_status") == "ok" for i in items.values()),
                    x_leads=sum(len(i.get("x_leads", [])) for i in items.values())), items=items))
    prior = load_old("story-history.json") or {}
    if not prior and prev.get("generated_at"):
        prior = update(prev.get("events", []), {}, prev["generated_at"])
    archive = update(rows, prior, gen_at)
    from material_context import annotate as attach_context
    attach_context(rows, archive, items, gen_at)
    save("story-history.json", archive)


def build_reading_index(rows, gen_at):
    """Bounded public pointers. Keep unknown dates and measured changes separate."""
    sections = {"recent": [], "new_discussions": [], "trending_tech": [], "changes": [], "undated": []}
    now = _parse_ts(gen_at) or NOW_UTC
    items = {}
    by_author = {}
    def index_order(row):
        # Use real publication time before the rank assigned by a feed.
        when = _parse_ts(row.get("published_at"))
        return (not bool(when), -when.timestamp() if when else 0,
                not bool(row.get("trend_signals")), row.get("rank") or 999)
    for row in sorted(rows, key=index_order):
        if row["use"] != "read_source":
            continue
        ev, eid = row["evidence"], row["event_id"]
        if not ev.get("url") or (ev["type"] == "x_status" and not ev.get("verification")):
            continue
        obs = row["observation"]["current"]
        at = _parse_ts(obs.get("at"))
        if not obs.get("valid") or not at or not timedelta(0) <= now - at <= timedelta(hours=6):
            continue
        vertical = "vertical" in row["paths"]
        tech = bool({"ai", "tech", "science"} & set(_xt_fit_buckets(row["title"])[0]))
        if (row["publication_age"] in ("within_1h", "within_24h") and (vertical or tech)
                and (tech or ev.get("verification") or ev.get("grade") == "vendor"
                     or not set(row["platforms"]) & {"NASA", "NASA Science", "Our World in Data"})):
            group = "recent"
        elif (row.get("listed_at") and _parse_ts(row["listed_at"]) and
              timedelta(0) <= now - _parse_ts(row["listed_at"]) <= timedelta(hours=8)):
            group = "new_discussions"
        elif ("traffic" in row["paths"] and tech and
              (row.get("trend_signals") or 0 < (row["rank"] or 0) <= 10)):
            group = "trending_tech"
        elif "original" in row["paths"] and row.get("metric_history") and (
                row["metric_history"]["changes"][-1]["at"] == obs["at"]):
            group = "changes"
        elif vertical and row["publication_age"] == "undated" and (
                tech or ev.get("source_excerpt") or ev.get("grade") == "vendor"):
            group = "undated"
        else:
            continue
        key = (group, obs["source"])
        if len(sections[group]) >= (12 if group == "recent" else 5) or by_author.get(key, 0) >= 2:
            continue
        by_author[key] = by_author.get(key, 0) + 1
        sections[group].append(eid)
        items[eid] = dict(title=row["title"], url=ev["url"], grade=ev["grade"],
                          platforms=row["platforms"], published_at=row.get("published_at"),
                          observed_at=obs["at"], has_media=bool(ev.get("media")),
                          has_context=any(row.get(k) for k in ("history_refs", "source_refs", "topic_hints")))
        context = row.get("context") or {}
        if context.get("related") or context.get("price_move"):
            items[eid]["has_context"] = True
        if context.get("related"):
            items[eid]["related"] = context["related"][0]
        if context.get("price_move", {}).get("opposite_directions"):
            items[eid]["price_move"] = context["price_move"]
        if row.get("discussion"):
            items[eid]["discussion_url"] = row["discussion"]["url"]
        for key in ("listed_at", "display_date", "incident"):
            if row.get(key):
                items[eid][key] = row[key]
        if ev.get("source_excerpt") and ev["source_excerpt"] not in row["title"]:
            items[eid]["excerpt"] = ev["source_excerpt"]
        if ev.get("verification"):
            items[eid]["verified_at"] = ev["verified_at"]
        if group == "changes":
            items[eid]["metrics"] = row["metric_history"]
        if group == "trending_tech":
            items[eid].update(rank=row.get("rank"), heat=row.get("heat"))
    return dict(schema_version=1, generated_at=gen_at, sections=sections, items=items,
                note="按 event_id 回查同版本 editorial-feed.json。new_discussions 是最近进入索引或发起讨论，listed_at 不代表原文发布。取用前核对时效和原文。")


def build_editorial_feed():
    import hashlib
    gen_at, gen_cst = FETCHED_AT, FETCHED_CST
    gen_dt = _parse_ts(gen_at) or NOW_UTC
    prev = load_old("editorial-feed.json") or {}
    prev_by_id = {e.get("event_id"): e for e in prev.get("events", [])
                  if isinstance(e, dict) and e.get("event_id")}
    # Preserve identity when a former "original" becomes a discovery URL.
    # If two historical rows collapse, keep the oldest ID and record aliases.
    prior_keys = {}
    for prior in sorted(prev_by_id.values(), key=lambda v: v.get("first_seen_at") or gen_at):
        evd = prior.get("evidence") or {}
        for platform in prior.get("platforms", []):
            key = _ef_key(platform, prior.get("title"), evd.get("url") or evd.get("discovery_url"))
            prior_keys.setdefault(key, []).append(prior["event_id"])
            prior_keys[key].extend(prior.get("previous_ids") or [])
    source_status, events, merged = {}, {}, 0
    rss, prices, posts, details = {}, {}, {}, {}
    from current_sources import match_reports
    report_map = match_reports(load_old("quote-sources.json") or {},
                               load_old("current-sources.json") or {}, gen_at)

    def add(title, lane_path, platform, paths, link=None, gloss=None,
            rank=None, heat=None, published=None, grade="unknown",
            clue_kind="hot", clue_extra="", *, sample, discovered=None):
        nonlocal merged
        title = (title or "").strip()
        if not title:
            return
        link = (link or "").strip() or None
        stamp, stale = sample
        stamp_dt = _parse_ts(stamp)
        if stamp_dt is None or stamp_dt > gen_dt:
            stale, stamp = True, None
        source_key = lane_path + "|" + platform
        search_link = bool(link and _ef_is_search_link(link))
        key = _ef_key(platform, title, link)
        ev = events.get(key)
        if ev is None:
            ev = events[key] = {
                "event_id": (prior_keys.get(key) or [hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]])[0],
                "_previous_ids": list(dict.fromkeys(prior_keys.get(key, [])))[1:9],
                "_discovered": discovered,
                "title": title, "gloss": gloss or None,
                "_paths": set(), "_lanes": [], "_platforms": set(),
                "_links": set(), "rank": rank, "heat": _ef_heat(heat),
                "published_at": None, "_stale": stale,
                "_sample_at": stamp, "_sample_source": source_key,
                "_evidence": None, "_clue_kind": clue_kind,
                "_clue_extra": clue_extra}
        else:
            merged += 1
        ev["_paths"].update(paths)
        if lane_path not in ev["_lanes"]:
            ev["_lanes"].append(lane_path)
        if platform:
            ev["_platforms"].add(platform)
        if link and not search_link:
            ev["_links"].add(key)
        # Choose one intact measurement; never mix two platforms' rank & heat.
        if (ev["_stale"] and not stale) or (
                ev["_stale"] == stale and (stamp or "") > (ev["_sample_at"] or "")):
            ev.update(_sample_at=stamp, _sample_source=source_key,
                      _stale=stale, rank=rank, heat=_ef_heat(heat))
        if gloss and not ev["gloss"]:
            ev["gloss"] = gloss
        pub_dt = _qs_parse_published(published) if published else None
        if pub_dt and ev["published_at"] is None:
            ev["_discovered"] = discovered
            ev["published_at"] = pub_dt.astimezone(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ")
        # Evidence: keep the strongest seen (x_status > web_original >
        # missing_original); a search page never counts as an original.
        if link and not search_link and _ef_x_status(link):
            cand = {"type": "x_status", "url": link, "repost_url": None,
                    "grade": grade, "read_status": "title_only"}
        elif link and not search_link:
            cand = {"type": "web_original", "url": link, "repost_url": None,
                    "grade": grade, "read_status": "title_only"}
        else:
            cand = {"type": "missing_original", "url": None,
                    "discovery_url": _ef_discovery_url(link),
                    "repost_url": None, "grade": grade,
                    "read_status": "title_only"}
        strength = {"x_status": 3, "web_original": 2, "screenshot": 1,
                    "missing_original": 0}
        cur = ev["_evidence"]
        if (cur and cur["type"] == cand["type"] == "missing_original"
                and not cur.get("discovery_url") and cand.get("discovery_url")):
            cur["discovery_url"] = cand["discovery_url"]
        if cur is None or strength[cand["type"]] > strength[cur["type"]]:
            if cur and cur.get("url") and cand["type"] != "missing_original" \
                    and cur["url"] != cand["url"]:
                cand["repost_url"] = cur["url"]
            ev["_evidence"] = cand
        elif cand["type"] != "x_status" and cand.get("url") and cur.get("url") != cand["url"] \
                and not cur.get("repost_url"):
            cur["repost_url"] = cand["url"]

    # ---- x-trends lanes (raw items only; recommendations/avoid unread) ----
    obj, st = _ef_load("x-trends.json")
    count = 0
    if obj:
        for lane_key, lane in (obj.get("lanes") or {}).items():
            if lane_key in _EF_SKIP_LANES or not isinstance(lane, dict):
                continue
            paths = ["vertical"] if lane_key == "hn" else ["traffic"]
            for i, it in enumerate(lane.get("items") or []):
                if not isinstance(it, dict):
                    continue
                count += 1
                src = it.get("src")
                platform = _EF_PLATFORM.get(src) or _EF_PLATFORM.get(
                    lane_key, lane_key)
                link = it.get("link")
                metadata = {}
                if lane_key == "hn" and it.get("discussion"):
                    metadata["discussion"] = it["discussion"]
                    if _ef_is_search_link(link):
                        link = it["discussion"]["url"]
                    if it["discussion"].get("submitted_at"):
                        metadata["listed_at"] = it["discussion"]["submitted_at"]
                if lane_key.startswith("gnews") and (ref := report_map(it)):
                    metadata["matched_report"] = ref
                    link = ref["url"]
                if metadata:
                    details.setdefault(_ef_key(platform, it.get("title"), link), {}).update(metadata)
                add(it.get("title"), f"x-trends:{lane_key}", platform, paths,
                    link=link, gloss=it.get("gloss"), rank=i + 1,
                    heat=it.get("heat"),
                    grade="repost" if lane_key.startswith("gnews") or lane_key == "hn" else "unknown",
                    sample=_ef_sample(obj, lane, observed=it.get("carried_at"),
                                      failed="carried_at" in it))
    source_status["x-trends.json"] = dict(st, item_count=count) if obj else st

    # ---- hot.json platforms ----
    obj, st = _ef_load("hot.json")
    count = 0
    if obj:
        for plat_key, plat in (obj.get("platforms") or {}).items():
            if not isinstance(plat, dict):
                continue
            for i, it in enumerate(plat.get("items") or []):
                if not isinstance(it, dict):
                    continue
                count += 1
                add(it.get("title"), f"hot:{plat_key}",
                    _EF_PLATFORM.get(plat_key, plat_key), ["traffic"],
                    link=it.get("link"), rank=i + 1, heat=it.get("heat"),
                    sample=_ef_sample(obj, plat))
    source_status["hot.json"] = dict(st, item_count=count) if obj else st

    # ---- trends.json geos (RSS link is the feed itself, not an original) ----
    obj, st = _ef_load("trends.json")
    count = 0
    if obj:
        for geo, g in (obj.get("geos") or {}).items():
            if not isinstance(g, dict):
                continue
            for i, it in enumerate(g.get("items") or []):
                if not isinstance(it, dict):
                    continue
                count += 1
                if it.get("related_news") and g.get("ok"):
                    refs = [r for r in it["related_news"] if not _ef_is_search_link(r.get("url"))]
                    if refs:
                        details.setdefault(_ef_key("Google Trends", it.get("title"), it.get("link")), {})["coverage_refs"] = refs
                add(it.get("title"), f"trends:{geo}", "Google Trends",
                    ["traffic"], link=it.get("link"), rank=i + 1,
                    heat=it.get("traffic"), sample=_ef_sample(obj, g))
    source_status["trends.json"] = dict(st, item_count=count) if obj else st

    # ---- quote-sources (media_caution counted, never fed) ----
    obj, st = _ef_load("quote-sources.json")
    count = media_items = pending_indexes = 0
    if obj:
        for src in obj.get("sources", []):
            if not isinstance(src, dict):
                continue
            items = src.get("items") or []
            if src.get("group") == "media_caution":
                media_items += len(items)
                continue
            if src.get("status") == "link_only" or not items:
                continue
            name = src.get("name") or "unknown"
            if src.get("group") == "ai_first":
                grade = ("vendor" if name in _EF_VENDOR_NAMES else
                         "independent" if name in _EF_INDEPENDENT_NAMES
                         else "unknown")
            elif src.get("group") == "ai_creators":
                grade = "repost"
            else:
                grade = "unknown"
            if src.get("grade") in ("vendor", "independent", "repost"):
                grade = src["grade"]
            for i, it in enumerate(items):
                if not isinstance(it, dict):
                    continue
                # Unverified index links must remain outside the editorial feed.
                # They never qualify as evidence or take a slot in the feed.
                if it.get("article_verified") is False or it.get("discovery") == "publisher_index":
                    pending_indexes += 1
                    continue
                if it.get("url") and it.get("display_date"):
                    details.setdefault(_ef_key(name, it.get("title"), it["url"]), {})["display_date"] = it["display_date"]
                if it.get("url") and it.get("rss_signals"):
                    rss[it["url"]] = (it["rss_signals"], it.get("last_seen_at") or src.get("last_success_at"))
                count += 1
                add(it.get("title"), f"quote:{src.get('group')}", name,
                    ["vertical"], link=it.get("url"), rank=i + 1,
                    published=it.get("published"), grade=grade, discovered=it.get("first_seen_at"),
                    clue_kind="quote", sample=_ef_sample(
                        obj, observed=it.get("last_seen_at") or src.get("last_success_at"),
                        failed=(src.get("status") != "ok" or bool(
                            it.get("last_seen_at") and src.get("last_success_at")
                            and it["last_seen_at"] != src["last_success_at"]))))
    if obj:
        st = dict(st, item_count=count,
                  excluded_media_caution_items=media_items,
                  unverified_index_links=pending_indexes,
                  x_handles_only=sum(bool(s.get("handle")) and s.get("status")=="link_only"
                                     for s in obj.get("sources", []) if isinstance(s, dict)))
    source_status["quote-sources.json"] = st

    # New discussions are dated separately from publication.
    obj, st = _ef_load("current-sources.json")
    count = 0
    if obj and obj.get("ok") and obj.get("checked_at") == gen_at:
        for entry in obj.get("items", []):
            url, platform = entry.get("url"), entry.get("publisher")
            if _ef_is_search_link(url) or _ef_x_status(url) or not platform:
                continue
            k = _ef_key(platform, entry.get("title"), url)
            meta = details.setdefault(k, {})
            for key in ("listed_at", "index_url", "discussion", "incident"):
                if entry.get(key):
                    meta[key] = entry[key]
            if entry.get("rss_signals"):
                rss[url] = (entry["rss_signals"], gen_at)
            count += 1
            add(entry.get("title"), "current:" + entry["kind"], platform, ["vertical"],
                link=url, published=entry.get("published"), grade=entry.get("grade", "unknown"),
                clue_kind="quote", sample=_ef_sample(obj))
    source_status["current-sources.json"] = dict(st, item_count=count)

    # Confirmed permalinks only. Never read probe outputs or unconfirmed leads.
    obj, st = _ef_load("post-index.json")
    updates = x_updates(obj or {}, gen_at)
    if obj:
        live = obj.get("live") or {}
        st.update(partial=bool(obj.get("partial") or obj.get("_old_run")), backoff=bool(obj.get("retry_after")),
                  live="stale" if obj.get("_old_run") else live.get("state"),
                  live_checked_at=live.get("checked_at"), live_reused=bool(live.get("reused")))
        from public_posts import valid, _epoch
        for post in obj.get("items", []):
            if obj.get("_old_run") or not valid(post, int(gen_dt.timestamp())):
                continue
            posts[post["id"]] = post
            author = "@" + post["handle"]
            add(author + " " + post["excerpt"], "x:public_link", author, ["vertical"],
                link=post["url"], published=post["published_at"], clue_kind="quote",
                sample=_ef_sample(obj, observed=post["verified_at"],
                                  failed=bool(post.get("stale")) or obj.get("checked_at") != gen_at))
        # Compute freshness from admitted rows, never from a previous run's counters.
        recent = [p for p in posts.values() if gen_dt.timestamp() - _epoch(p["published_at"]) <= 3600]
        newest = max(posts.values(), key=lambda p: _epoch(p["published_at"]), default={})
        st.update(latest_post_at=newest.get("published_at"), within_1h=len(recent),
                  authors_within_1h=len({p["handle"].lower() for p in recent}),
                  verified_this_run=sum(p["verified_at"] == gen_at for p in posts.values()))
    source_status["post-index.json"] = dict(st, item_count=len(posts))

    # ---- ph.json ----
    obj, st = _ef_load("ph.json")
    count = 0
    if obj:
        for i, it in enumerate(obj.get("items") or []):
            if not isinstance(it, dict):
                continue
            count += 1
            votes = it.get("votes")
            add(it.get("title"), "ph", "Product Hunt",
                ["vertical", "original"], link=it.get("link"), rank=i + 1,
                heat=votes, published=it.get("published"), grade="repost",
                clue_kind="ph", sample=_ef_sample(obj),
                clue_extra="" if votes is not None else "票数未获取（RSS 不含票数）")
    source_status["ph.json"] = dict(st, item_count=count) if obj else st

    # ---- oss.json: top 15 by |delta_7d|, rank by stars ----
    obj, st = _ef_load("oss.json")
    count = 0
    if obj:
        repos = [r for r in obj.get("repos", []) if isinstance(r, dict)]
        by_stars = sorted(repos, key=lambda r: -(r.get("stars") or 0))
        star_rank = {r.get("name"): i + 1 for i, r in enumerate(by_stars)}
        top = sorted(repos, key=lambda r: -abs(r.get("delta_7d") or 0))[:15]
        for r in top:
            count += 1
            base = r.get("delta_7d_baseline_at")
            extra = (f"周增 {r.get('delta_7d')}，基线 {base}" if base
                     else f"周增 {r.get('delta_7d')}，基线日期未获取")
            if r.get("pushed_at"):
                extra += f"，最近推送 {str(r['pushed_at'])[:10]}"
            add(r.get("name"), "oss", "GitHub", ["original"],
                link=f"https://github.com/{r.get('name')}",
                rank=star_rank.get(r.get("name")), heat=r.get("stars"),
                grade="independent",
                clue_kind="oss", clue_extra=extra,
                sample=_ef_sample(obj, {"ok": r.get("name") not in (obj.get("failed") or [])}
                                  if "failed" in obj else None))
    source_status["oss.json"] = dict(st, item_count=count) if obj else st

    # ---- prices.json: only models with a real history price move, <=10 ----
    obj, st = _ef_load("prices.json")
    count = 0
    if obj:
        hist = obj.get("history") or {}
        dates = sorted(hist)
        moves = []
        for m in obj.get("openrouter_models", []):
            if not isinstance(m, dict) or ":" in (m.get("id") or ""):
                continue  # skip :batch/:tee variants, they double-count
            seen = [(d, hist[d][m["id"]]) for d in dates
                    if isinstance(hist.get(d), dict) and m.get("id") in hist[d]]
            if len(seen) < 2:
                continue
            (d0, p0), (d1, p1) = seen[0], seen[-1]
            a = (p0.get("prompt_per_m"), p0.get("completion_per_m"))
            b = (p1.get("prompt_per_m"), p1.get("completion_per_m"))
            if a == b or not a[0] or not b[0]:
                continue
            pct = (b[0] - a[0]) / a[0] * 100
            moves.append((abs(pct), pct, m, d0, a, d1, b))
        for _, pct, m, d0, a, d1, b in sorted(moves, key=lambda x: -x[0])[:10]:
            count += 1
            prices[f"https://openrouter.ai/{m.get('id')}"] = dict(input=b[0], output=b[1])
            add(f"{m.get('name') or m.get('id')} OpenRouter 渠道输入价 {pct:+.0f}%"
                f"（输入 ${a[0]}→${b[0]}/M，{d0}→{d1}）",
                "prices", "OpenRouter", ["original"],
                link=f"https://openrouter.ai/{m.get('id')}",
                heat=round(pct, 1), grade="channel", clue_kind="prices",
                sample=_ef_sample(obj, (obj.get("sources") or {}).get("openrouter")),
                clue_extra=f"输出 ${a[1]}→${b[1]}/M，渠道价口径")
    source_status["prices.json"] = dict(st, item_count=count) if obj else st

    # ---- finalise: flags, observation vs previous edition, sort, cap ----
    out = []
    for key, ev in events.items():
        more = details.get(key, {})
        pub_dt = _parse_ts(ev["published_at"]) if ev["published_at"] else None
        flags = []
        discovered = _parse_ts(ev["_discovered"])
        if pub_dt and pub_dt > gen_dt:
            flags.append("future")
        if pub_dt and discovered and pub_dt > discovered + timedelta(hours=1):
            flags.append("clock_conflict")
        if pub_dt and gen_dt - pub_dt > timedelta(days=7):
            flags.append("older_than_7d")
        if not ev["published_at"]:
            flags.append("missing_time")
            if more.get("display_date") and (flag := _calendar_flag(more["display_date"], gen_dt)):
                flags.append(flag)
        old = prev_by_id.get(ev["event_id"]) or {}
        observation = _ef_observe(ev, old)
        if ev["_stale"]:
            flags.append("stale")
        # An undated observation expires even if a partial rebuild did not
        # mark its source as failed. Never give an old measurement a new clock.
        observed = _parse_ts(observation["current"].get("at"))
        if not pub_dt and observed and gen_dt - observed > timedelta(hours=2):
            flags.append("observation_expired")
        # When the primary reprint drops out for a cycle, keep the first
        # source observation on re-entry. Do not manufacture a new discovery.
        first_seen = old.get("first_seen_at") or (
            ev["_discovered"] if discovered and discovered <= gen_dt else gen_at)
        changed = (old.get("title") != ev["title"]
                   or old.get("heat") != ev["heat"]
                   or old.get("rank") != ev["rank"])
        last_changed = old.get("last_changed_at") or first_seen
        if changed and old and not ev["_stale"] and observation["previous"]:
            last_changed = observation["current"]["at"]
        out.append({
            "event_id": ev["event_id"], "title": ev["title"],
            "gloss": ev["gloss"],
            "paths": [p for p in ("traffic", "vertical", "original")
                      if p in ev["_paths"]],
            "lanes": ev["_lanes"], "platforms": sorted(ev["_platforms"]),
            "platform_count": len(ev["_platforms"]),
            "independent_sources": len(ev["_links"]),
            "rank": ev["rank"], "heat": ev["heat"],
            "published_at": ev["published_at"],
            "first_seen_at": first_seen, "last_checked_at": gen_at,
            "last_changed_at": last_changed, "time_flags": flags,
            "evidence": ev["_evidence"],
            "observation": observation,
            "clue": _ef_clue(ev["_clue_kind"], ev["title"], ev["_clue_extra"]),
            "history_refs": []})
        out[-1].update(more)
        if discovered:
            out[-1]["source_first_seen_at"] = ev["_discovered"]
        if ev["_previous_ids"]:
            out[-1]["previous_ids"] = ev["_previous_ids"]
        out[-1]["history_refs"] = _ef_refs(out[-1], old)

    grouped = _ef_group_reprints(out)
    merged += len(out) - len(grouped)
    out = grouped
    from editorial_context import annotate
    annotate(out, gen_dt)

    def sort_key(e):
        level = {"read_source": 0, "find_original": 1, "reference_only": 2}[e["use"]]
        age = {"within_1h": 0, "within_24h": 1, "undated": 2, "within_7d": 3}
        # Count platforms only for separately observed, timely trend signals.
        # A second print of a press release adds no ranking weight.
        return (level, -len(e.get("trend_signals", [])), age.get(e["publication_age"], 4),
                e["rank"] if e["rank"] is not None else 10 ** 6,
                -(e["heat"] or 0))
    out.sort(key=sort_key)
    total_before_cap = len(out)
    if total_before_cap > 300:
        # Cap without silently deleting whole classes: keep every
        # vertical/original event, fill with traffic, and reserve room
        # for demoted (future/missing_original) events at the tail.
        demoted = [e for e in out if sort_key(e)[0] > 0]
        normal = [e for e in out if sort_key(e)[0] == 0]
        keep = [e for e in normal
                if "vertical" in e["paths"] or "original" in e["paths"]]
        keep_ids = {e["event_id"] for e in keep}
        for e in normal:
            if len(keep) >= 240:
                break
            if e["event_id"] not in keep_ids:
                keep.append(e); keep_ids.add(e["event_id"])
        # Keep notable leads visible even when many newly added feeds carry
        # old articles. Keep a small background sample in the main file.
        def lead_key(row):
            topical = set(_xt_fit_buckets(row["title"])[0]) & {"ai", "tech", "science"}
            return (not bool(row.get("trend_signals")), not bool(topical), not bool(row.get("coverage_refs")),
                    "vertical" not in row["paths"], sort_key(row))
        leads = sorted((e for e in demoted if e["use"] == "find_original"), key=lead_key)
        refs = sorted((e for e in demoted if e["use"] == "reference_only"), key=lead_key)
        slots = max(0, 300 - len(keep))
        cut = max(0, slots - min(len(refs), 15))
        demoted = leads[:cut] + refs[:15] + leads[cut:] + refs[15:]
        for e in demoted:
            if len(keep) >= 300:
                break
            keep.append(e); keep_ids.add(e["event_id"])
        for e in normal:
            if len(keep) >= 300:
                break
            if e["event_id"] not in keep_ids:
                keep.append(e); keep_ids.add(e["event_id"])
        out = sorted(keep, key=sort_key)[:300]
    if not out and prev.get("events") and LIVE_ENRICHMENT:
        raise RuntimeError("empty feed, preserving last good version")
    enrich_materials(out, prev, gen_at, rss, prices, posts)
    stats = {
        "events": len(out),
        "with_excerpt": sum(e["evidence"]["read_status"] == "excerpt_only" for e in out),
        "with_discussion": sum(bool(r.get("discussion")) for r in out),
        "with_coverage_refs": sum(bool(r.get("coverage_refs")) for r in out),
        "with_matched_report": sum(bool(r.get("matched_report")) for r in out),
        "with_related": sum(bool(r.get("context", {}).get("related")) for r in out),
        "with_price_move": sum(bool(r.get("context", {}).get("price_move")) for r in out),
        "with_locator": sum(bool(r.get("context", {}).get("locator")) for r in out),
        "with_media": sum(bool(e["evidence"].get("media")) for e in out),
        "x_embed_checked": sum(bool(e["evidence"].get("verification")) for e in out),
        "with_metric_history": sum(bool(e.get("metric_history")) for e in out),
        "by_age": {age: sum(e["publication_age"] == age for e in out)
                   for age in ("within_1h", "within_24h", "within_7d", "undated", "old", "unreliable")},
        "x_status_links": sum(1 for e in out
                              if e["evidence"]["type"] == "x_status"),
        "web_originals": sum(1 for e in out
                             if e["evidence"]["type"] == "web_original"),
        "missing_original": sum(1 for e in out
                                if e["evidence"]["type"] == "missing_original"),
        "duplicates_merged": merged,
        "with_history": sum(bool(e.get("history_refs")) for e in out),
        "cross_platform": sum(e["platform_count"] > 1 for e in out),
        "shared_trends": len({e["trend_group"] for e in out if e.get("trend_group")}),
        "with_source_refs": sum(bool(e.get("source_refs")) for e in out),
        "with_topic_hints": sum(bool(e.get("topic_hints")) for e in out),
        "by_use": {use: sum(e["use"] == use for e in out)
                   for use in ("read_source", "find_original", "reference_only")},
        "truncated": total_before_cap - len(out)}
    # Short first pass for clients with small context limits. It uses event IDs
    # shared with the full material file and does not assign editorial numbers.
    brief = build_reading_index(out, gen_at)
    brief["x_updates"] = updates
    brief["x_status"] = {k: source_status["post-index.json"].get(k)
                         for k in ("latest_post_at", "within_1h", "authors_within_1h", "live",
                                   "live_checked_at", "live_reused", "verified_this_run", "item_count", "partial")}
    save("editorial-brief.json", brief)
    print("editorial-feed stats:", json.dumps(stats, ensure_ascii=False))
    save("editorial-feed.json", {
        "schema_version": 1, "generated_at": gen_at,
        "generated_at_cst": gen_cst,
        "note": "公开来源事实的统一素材文件。channel 是渠道报价，不能等同厂商价。"
                "observation 仅比较同一来源两次成功采样。重复生成不产生变化。"
                "整点出题读最近完成版；evidence.read_status=title_only "
                "表示只有标题，excerpt_only 只有原文片段。出稿前打开原文核实。搜索页链接不算原帖，"
                "标 missing_original。use=reference_only 供查背景，find_original 待找原文，"
                "read_source 需读原文。跨榜热度、同题线索不代表独立核实。"
                "coverage_refs 是关联报道。listed_at 是收录或讨论时间。配图线索需与原文核对。"
                "媒体时政组与 gossip/adult 栏不进本文件。",
        "source_status": source_status, "stats": stats, "x_updates": updates,
        "reading_index": brief["sections"], "events": out})


def build_fx_probe():
    # Separate, one-shot receipt. No X items are supplied to any builder.
    if os.environ.get("GITHUB_ACTIONS") == "true":
        from fx_probe import run_once
        run_once(DATA)


def build_source_comparison():
    # Independent status report. The feed has already been built.
    if os.environ.get("GITHUB_ACTIONS") == "true":
        from x_compare import run
        run(DATA)


def build_reverse_check():
    # One independent archive replay. No X post data flows back to any builder.
    if os.environ.get("GITHUB_ACTIONS") == "true":
        from x_reverse import run
        run(DATA)


if __name__ == "__main__":
    import sys
    LIVE_ENRICHMENT = True
    ALL_BUILDERS = (build_hot, build_ph, build_trends, build_prices, build_oss,
                    build_yiwu, build_x_trends, build_quote_sources,
                    build_current_sources, build_public_posts, build_editorial_feed,
                    build_fx_probe, build_source_comparison,
                    build_reverse_check)
    if "--x-only" in sys.argv:
        refresh_x_only()
    elif "--only" in sys.argv:
        # Selective x-trends refresh only: snapshot.py --only x,youtube,...
        # (used by the hourly on-the-hour VM cron; fragile lanes are left
        # to the hourly GitHub Actions run).
        # IMPORTANT: this path refreshes ONLY x-trends lanes. Every other
        # builder — including build_quote_sources — is skipped, so
        # quote-sources.json keeps its previous checked_at/stats until
        # the next full run. Log that explicitly so a stale quote file
        # is never mistaken for a fresh one.
        i = sys.argv.index("--only")
        only = sys.argv[i + 1].split(",") if i + 1 < len(sys.argv) else []
        only = [x.strip() for x in only if x.strip()]
        skipped = [j.__name__ for j in ALL_BUILDERS if j is not build_x_trends]
        print(f"[selective] running build_x_trends only={only}; "
              f"SKIPPED builders: {', '.join(skipped)} "
              f"(quote-sources.json/editorial-feed.json NOT refreshed this run)")
        try:
            build_x_trends(only=only)
            print("[selective] build_x_trends OK; skipped:", ", ".join(skipped))
        except Exception:
            print("[selective] build_x_trends FAILED; skipped:", ", ".join(skipped))
            raise
    else:
        # 每个文件单独 try：一个源抛异常不能让后面几个文件都不更新。
        # 每个 builder 的成功/失败逐行打印并在末尾汇总，局部失败可见
        # （build_quote_sources 成功时还会打印 quote-sources stats 摘要）。
        import traceback
        results = {}
        for job in ALL_BUILDERS:
            try:
                job()
                results[job.__name__] = "ok"
                print("builder OK", job.__name__)
            except Exception:
                results[job.__name__] = "FAILED"
                print("FAILED", job.__name__)
                traceback.print_exc()
        errors = sum(1 for v in results.values() if v == "FAILED")
        print("builder summary:", json.dumps(results, ensure_ascii=False))
        print("snapshot done", FETCHED_AT, FETCHED_CST, "errors:", errors)
        from pipeline_health import report
        health = report(DATA, FETCHED_AT, results)
        save("pipeline-health.json", health)
        for level, codes in (("warning", health["warnings"]), ("error", health["errors"])):
            for code in codes:
                print(f"::{level}::snapshot {code}")
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                summary.write("### Snapshot " + health["status"] + "\n\n")
                for key, value in health["counts"].items():
                    summary.write(f"- {key} {value}\n")
        if health["errors"]:
            sys.exit(1)
