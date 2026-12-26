"""Bounded, status-only comparison. Never an editorial-feed input.

Public HTML: standalone XProfilesPage from shcheglovnd/FreshRSS-xExtension-XProfiles
commit 9e30ce1a1ec37a7c18c94e91ee176337720dadf0, MIT, see xprofiles/LICENSE.
No XProfilesApi, cookies, account tokens, mirrors, redirects or network retries. Only same-host HTTPS feed canonicalization allowed.
The RSSHub public demo can cache data. Repeated IDs do not prove freshness.
"""
import html
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from xml.etree import ElementTree as ET

ACCOUNTS = ("OpenAI", "AnthropicAI")
FILE = "x-source-check.json"
BASE = Path(__file__).resolve().parent
ARCHIVE = "https://raw.githubusercontent.com/kekekeainie-pixel/ai-news-relay/main/data/latest.json"
AGENT = "SixMonitors/1.0 (+https://github.com/xumao5393/six-monitors-)"
MAX_ROUNDS = 3
MIN_GAP = 240
WINDOW = 3 * 3600
SUNSET = int(datetime(2026,12,26,4,tzinfo=timezone.utc).timestamp())
POST = re.compile(r"https://(?:www\.)?(?:x|twitter)\.com/([a-z0-9_]{1,15})/status/([1-9][0-9]{14,19})/?(?:\?[^# ]*)?", re.I | re.ASCII)
PROFILE = re.compile(r"https://(?:www\.)?(?:x|twitter)\.com/([a-z0-9_]{1,15})/?", re.I | re.ASCII)


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def allowed_redirect(original, new):
    return (original in {"https://rsshub.app/twitter/user/"+h for h in ACCOUNTS}
            and new == original+"/")


class Direct(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if allowed_redirect(req.full_url, newurl):
            return super().redirect_request(req,fp,code,msg,headers,newurl)
        return None


def request(url, *, timeout=7):
    """Discard error bodies, no persistence or forwarding of headers."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": AGENT, "Accept-Encoding": "identity"})
        with urllib.request.build_opener(Direct()).open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return resp.status, b""
            data = resp.read(4_000_001)
            return (200, data) if len(data) <= 4_000_000 else (200, b"")
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            try:
                loc = urllib.parse.urlsplit(urllib.parse.urljoin(url,exc.headers.get("Location","")))
            except ValueError:
                return exc.code,b"unknown"
            if loc.hostname == "docs.rsshub.app":
                return exc.code, b"docs"
            if loc.hostname == "rsshub.app":
                return exc.code, b"same_site"
            return exc.code, b"other_site"
        return exc.code, b""
    except Exception:
        return 0, b""


def identity(url, name, profile=False):
    m = (PROFILE if profile else POST).fullmatch(str(url or "").strip())
    if not m or m.group(1).lower() != name.lower():
        return False
    return True if profile else m.group(2)


def plain(s):
    s = re.split(r'<(?:blockquote|hr)\b|<div[^>]+rsshub-quote', s or "", maxsplit=1, flags=re.I)[0]
    return " ".join(html.unescape(re.sub("<[^>]{0,500}>", " ", s)).split())


def rss_rows(body, name):
    # Parse direct children only, never nested citations or markup as entries.
    if b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper() or b"\x00" in body:
        raise ValueError
    channel = ET.fromstring(body).find("channel")
    if channel is None or not identity(channel.findtext("link"), name, True):
        raise ValueError
    for item in channel.findall("item")[:100]:
        try:
            date = parsedate_to_datetime(item.findtext("pubDate") or "")
            sec = int(date.timestamp()) if date.tzinfo else None
        except (ValueError, TypeError, OverflowError, OSError):
            sec = None
        yield item.findtext("link"), sec, plain(item.findtext("description"))


# PHP only decodes stdin. The child has no inherited environment, network
# dependencies or repository working directory outside the parser directory.
PHP = r'''
require "XProfilesPage.php";
if (!function_exists("mb_strlen")) exit(8);
$result=XProfilesPage::parse(stream_get_contents(STDIN), $argv[1]);
if ($result===null) {echo "null"; exit(0);}
$rows=[];
foreach (array_slice($result["posts"],0,100) as $p) {
    $rows[]=[$p["link"],$p["date"],substr($p["html"],0,4096)];
}
echo json_encode($rows, JSON_INVALID_UTF8_SUBSTITUTE|JSON_THROW_ON_ERROR);
'''


def profile_rows(body, name):
    php = shutil.which("php")
    if not php:
        raise RuntimeError("php_unavailable")
    p = subprocess.run([php, "-d", "allow_url_fopen=0", "-d", "open_basedir=.",
                        "-d", "memory_limit=96M", "-d", "display_errors=0", "-r", PHP, "--", name],
                       cwd=BASE/"xprofiles", input=body, stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL, timeout=5, env={"LANG": "C.UTF-8"})
    if p.returncode:
        raise RuntimeError("parser_unavailable")
    rows = json.loads(p.stdout)
    if rows is None:
        return None
    return [(url, sec, plain(text)) for url, sec, text in rows]


def profile_fixture():
    # A synthetic page with a matching account and a duplicate pinned entry.
    tweet = {"__typename": "Tweet", "rest_id": "1800000000000000000", "details": {"created_at_ms": 1717988417039, "full_text": "ok"},
             "core": {"user_results": {"result": {"core": {"screen_name": ACCOUNTS[0]}}}}}
    entry = {"content": {"content": {"tweet_results": {"result": tweet}}}}
    obj = {"timeline": {"instructions": [{"entries": [entry]}, {"entry": entry}]}}
    sample = '<script>($R=>$R[1].next({result:{kind:0,value:' + json.dumps(obj) + '}}))($R["tsr"])</script>'
    rows = profile_rows(sample.encode(), ACCOUNTS[0])
    return bool(rows and len(rows) == 1 and rows[0][0].endswith(tweet["rest_id"]) and rows[0][2] == "ok")


def embedded_rows(body, name):
    """Public embedded timeline. Never infer original authorship from the requested name."""
    raw = re.search(rb'<script[^>]*\bid=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',body,re.S)
    if not raw:
        return None
    entries = json.loads(raw.group(1))["props"]["pageProps"]["timeline"]["entries"]
    rows = []
    for entry in entries[:100]:
        t = (entry.get("content") or {}).get("tweet") or {}
        if not t or t.get("retweeted_status") or t.get("in_reply_to_status_id_str"):
            continue
        author = (t.get("user") or {}).get("screen_name")
        sid = t.get("id_str")
        link = f"https://twitter.com/{author}/status/{sid}"
        relative = t.get("permalink")
        if relative and identity("https://twitter.com"+relative,name) != sid:
            link = ""
        try:
            dt = parsedate_to_datetime(t.get("created_at") or "")
            when = int(dt.timestamp()) if dt.tzinfo else None
        except (ValueError,TypeError,OverflowError,OSError):
            when = None
        rows.append((link,when,plain(t.get("full_text") or t.get("text"))))
    return rows


def archive_rows(body, name):
    rows = json.loads(body)["items"]
    for r in rows:
        if isinstance(r, dict) and r.get("source") == "X @" + name:
            yield r.get("url"), r.get("ts"), plain(r.get("desc") or r.get("title"))


def examine(code, data, name, parser, now):
    """Records stay in memory. Only aggregate counts and times are returned to the caller for publication."""
    out = {"http": code}
    valid = {}
    if 300 <= code < 400:
        kind = data.decode("ascii") if data in (b"docs",b"same_site",b"other_site") else "unknown"
        return dict(out,state="redirect",destination=kind), {}
    if code != 200:
        return dict(out, state="http_error" if code else "network_error"), valid
    try:
        rows = parser(data, name)
        if rows is None:
            return dict(out, state="no_embedded_timeline"), {}
        rejected = duplicate = 0
        for link, sec, text in rows:
            sid = identity(link, name)
            if (not sid or type(sec) is not int or sec > now or sec <= 0 or
                    ((int(sid) >> 22) + 1288834974657) // 1000 != sec or not text):
                rejected += 1
                continue
            if sid in valid:
                duplicate += 1
            valid[sid] = (sec, text)
        out.update(matched=len(valid), rejected=rejected, duplicate=duplicate,
                   last_1h=sum(s > now-3600 for s, _ in valid.values()),
                   last_24h=sum(s > now-86400 for s, _ in valid.values()))
        if valid:
            out["newest_at"] = stamp(max(s for s, _ in valid.values()))
        out["state"] = ("recent" if out["last_24h"] else "older_only") if valid else (
            "unverified" if rejected else "empty")
        return out, valid
    except Exception:
        return dict(out, state="parse_failed"), {}


def normalized(t):
    return re.sub(r"[\W_]", "", re.sub(r"https?://\S+", "", t).lower())


def oembed(code, data, name, sid, text):
    status = {"http": code, "identity_match": False, "text_prefix_match": None}
    if code != 200:
        return status
    try:
        doc = json.loads(data)
        snippet = doc.get("html") or ""
        match = re.search(r"<p\b[^>]*>(.*?)</p>", snippet, re.S|re.I)
        if (identity(doc.get("url"), name) != sid or not identity(doc.get("author_url"), name, True)
                or not match):
            return status
        status["identity_match"] = True
        a, b = normalized(text), normalized(plain(match.group(1)))
        if min(len(a),len(b)) >= 24:
            status["text_prefix_match"] = a[:24] == b[:24]
    except Exception:
        pass
    return status


def observe(now, stopped, get=request, parser=profile_rows, health=profile_fixture):
    checks = {name: {} for name in ACCOUNTS}
    def read(method, url):
        if method in stopped:
            return None, b""
        code, data = get(url)
        if code in (401, 403, 429):
            stopped.add(method)
        return code, data

    why = "fixture_mismatch"
    try:
        ready = bool(health())
    except Exception as exc:
        ready = False
        # Bounded enums only, no external error text in reports or logs.
        why = str(exc) if str(exc) in ("php_unavailable","parser_unavailable") else "fixture_error"
    archive = read("github_archive", ARCHIVE)
    for name, summary in checks.items():
        sampled = {}
        for source, url, decoder in (
            ("xprofiles_html", "https://x.com/"+name, parser),
            ("rsshub", "https://rsshub.app/twitter/user/"+name, rss_rows),
            ("x_embedded", "https://syndication.twitter.com/srv/timeline-profile/screen-name/"+name+"?showReplies=false", embedded_rows),
            ("github_archive", ARCHIVE, archive_rows),
        ):
            if source == "xprofiles_html" and not ready:
                summary[source] = {"state": "parser_unavailable", "reason": why}
                continue
            code, data = archive if source == "github_archive" else read(source, url)
            if code is None:
                summary[source] = {"state": "stopped"}
                continue
            summary[source], sampled[source] = examine(code,data,name,decoder,now)
        direct = sampled.get("xprofiles_html", {})
        rss = sampled.get("rsshub", {})
        embedded = sampled.get("x_embedded", {})
        prior = sampled.get("github_archive", {})
        summary["shared_ids"] = len(direct.keys() & rss.keys())
        summary["also_archived"] = len((direct.keys() | rss.keys() | embedded.keys()) & prior.keys())
        # Check one post. Never follow any links supplied by a remote body.
        options = {**prior, **embedded, **rss, **direct}
        if not options:
            summary["oembed"] = {"state":"no_id"}
            continue
        sid = max(options, key=int)
        params = urllib.parse.urlencode({"url":"https://twitter.com/"+name+"/status/"+sid,
                                        "omit_script":"true","dnt":"true"})
        code,data = read("oembed","https://publish.x.com/oembed?"+params)
        if code is None:
            summary["oembed"] = {"state":"stopped"}
            continue
        summary["oembed"] = oembed(code,data,name,sid,options[sid][1])
        summary["oembed"]["from"] = [k for k,v in sampled.items() if sid in v]
    return {"checked_at":stamp(now), "page_parser_fixture":ready, "checks":checks,
            "stopped":sorted(stopped)}


def run(data_dir, now=None, sample=observe):
    # At most three distinct full jobs, only on this repository's main branch.
    if (os.environ.get("GITHUB_ACTIONS") != "true" or
            os.environ.get("GITHUB_REPOSITORY") != "xumao5393/six-monitors-" or
            os.environ.get("GITHUB_REF") != "refs/heads/main"):
        return False
    path = Path(data_dir)/FILE
    doc = json.loads(path.read_bytes()) if path.exists() else {
        "mode":"diagnostic_only", "included_in_feed":False, "rounds":[]}
    now = int(time.time() if now is None else now)
    if now >= SUNSET:
        return False
    history = doc["rounds"]
    if history:
        parse = lambda t: int(datetime.fromisoformat(t.replace("Z","+00:00")).timestamp())
        if (len(history)>=MAX_ROUNDS or doc.get("complete") or
                now-parse(history[-1]["checked_at"]) < MIN_GAP or
                now-parse(history[0]["checked_at"]) > WINDOW):
            return False
    stopped = set(history[-1]["stopped"] if history else [])
    current = sample(now, stopped)
    current["revision"] = 2
    history.append(current)
    doc["complete"] = len(history)>=MAX_ROUNDS or {"rsshub","xprofiles_html","x_embedded"} <= set(history[-1]["stopped"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc,indent=2)+"\n",encoding="utf-8")
    tmp.replace(path)
    print("Public source comparison: round",len(history),"complete",doc["complete"])
    return True
