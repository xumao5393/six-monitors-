"""Read-only FxEmbed v2 diagnostic. No keys, cookies or raw response storage.

Use this explicitly on a network where access to the public API is allowed.
Checks two fixed public organizations only. No feed updates, no auto retries.
"""
import json
import re
import socket
import os
from pathlib import Path
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HOST = "https://api.fxtwitter.com/2"
AGENT = "SixMonitors/1.0 (+https://github.com/xumao5393/six-monitors-)"
TARGETS = ("OpenAI", "AnthropicAI")
LIMIT = 3_000_000
ID = re.compile(r"[1-9]\d{0,19}", re.ASCII)
LINK = re.compile(r"https://(?:www\.)?(?:twitter\.com|x\.com)/([a-z0-9_]{1,15})/status/([0-9]{1,20})/?(?:\?[^#]*)?", re.I)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def get_json(path):
    if not re.fullmatch(r"profile/[A-Za-z0-9_]{1,15}/statuses\?count=10|status/[1-9][0-9]{0,19}", path):
        raise ValueError("Not a supported public path")
    req = urllib.request.Request(HOST + "/" + path, headers={
        "User-Agent": AGENT, "Accept": "application/json"})
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=6) as response:
            status = response.status
            if status != 200:
                return status, {}
            if response.headers.get_content_type() != "application/json":
                return 200, {}
            body = response.read(LIMIT + 1)
            if len(body) > LIMIT:
                return 200, {}
            data = json.loads(body)
            return status, data if isinstance(data, dict) else {}
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except (OSError, socket.timeout, ValueError, RecursionError):
        return 0, {}


def validate(post, handle, now, expected=None):
    """Return a private local record only for a matching, original public post."""
    if not isinstance(post, dict) or post.get("type") != "status" or post.get("provider") != "twitter":
        return None
    if post.get("reposted_by") is not None or post.get("replying_to") is not None:
        return None
    author = post.get("author")
    if not isinstance(author, dict) or author.get("protected") or str(author.get("screen_name")).lower() != handle.lower():
        return None
    sid = post.get("id")
    if not isinstance(sid, str) or not ID.fullmatch(sid) or (expected and sid != expected):
        return None
    link = LINK.fullmatch(str(post.get("url") or ""))
    if not link or link.group(1).lower() != handle.lower() or link.group(2) != sid:
        return None
    ts = post.get("created_timestamp")
    if type(ts) not in (int, float) or not 0 < ts <= now:
        return None
    article = post.get("article")
    text = post.get("text")
    if isinstance(article, dict) and isinstance(article.get("content"), dict):
        blocks = article["content"].get("blocks")
        if isinstance(blocks, list):
            paragraphs = [x["text"].strip() for x in blocks
                          if isinstance(x, dict) and isinstance(x.get("text"), str)]
            if any(paragraphs):
                text = "\n".join(paragraphs)
    if not isinstance(text, str) or not text.strip():
        return None
    return {"id": sid, "url": "https://x.com/" + handle + "/status/" + sid,
            "created_timestamp": int(ts), "text": text.strip()}


def posts(data, handle, now, after=0):
    if not isinstance(data, dict) or data.get("code") != 200 or not isinstance(data.get("results"), list):
        return None
    rows = {}
    for entry in data["results"]:
        item = validate(entry, handle, now)
        if item and item["created_timestamp"] > after:
            rows[item["id"]] = item
    return sorted(rows.values(), key=lambda x: (x["created_timestamp"], int(x["id"])), reverse=True)


def probe(request=get_json, now=None):
    # Limit to one timeline and one matching status per target. A service
    # block or rate-limit response stops the entire run, including other users.
    stamp = int(time.time() if now is None else now)
    checks = []
    for account in TARGETS:
        http, data = request("profile/" + account + "/statuses?count=10")
        row = {"account": account, "timeline_http": http, "result": "timeline_failed"}
        checks.append(row)
        if http in (0, 401, 403, 429) or http >= 500:
            break
        if http != 200:
            if http == 204:
                row["result"] = "no_content"
            continue
        hits = posts(data, account, stamp)
        if hits is None:
            row["result"] = "bad_timeline"
            continue
        row["matching_posts"] = len(hits)
        row["recent_24h"] = sum(h["created_timestamp"] > stamp - 86400 for h in hits)
        if not hits:
            row["result"] = "no_original"
            continue
        sid = hits[0]["id"]
        code, result = request("status/" + sid)
        row["status_http"] = code
        row["result"] = "status_failed"
        if code in (0, 401, 403, 429) or code >= 500:
            break
        if code == 200 and isinstance(result, dict) and result.get("code") == 200:
            record = validate(result.get("status"), account, stamp, sid)
            if record and record["created_timestamp"] == hits[0]["created_timestamp"]:
                row["result"] = "verified"
            else:
                row["result"] = "mismatch"
    for name in TARGETS[len(checks):]:
        checks.append({"account": name, "result": "not_attempted_after_stop"})
    return {"checked_at": datetime.fromtimestamp(stamp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "checks": checks, "all_verified": len(checks) == len(TARGETS) and
            all(r["result"] == "verified" for r in checks)}


def run_once(data_dir, request=get_json):
    """The checked-in receipt is a stop marker, also on failure."""
    path = Path(data_dir) / "fx-probe.json"
    if os.environ.get("GITHUB_ACTIONS") != "true" or path.exists():
        return False
    try:
        result = probe(request)
    except Exception:
        # Do not print untrusted HTTP body or exception details into public logs.
        result = {"checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "checks": [], "all_verified": False, "error": "invalid_response"}
    result["mode"] = "diagnostic_only"
    result["included_in_feed"] = False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    print("FxEmbed read-only probe", json.dumps(result, sort_keys=True))
    return True


if __name__ == "__main__":
    print(json.dumps(probe(), ensure_ascii=False, indent=2))
