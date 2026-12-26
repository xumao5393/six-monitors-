"""Small public feeds with independent update clocks. No predictions or quoted bodies."""
from datetime import datetime, timedelta, timezone
import json

from x_compare import stamp

RESETS = "https://tibo.cc/api/v1/resets?limit=5"
WATCH = "https://raw.githubusercontent.com/aehyok/x-en-viral-monitor/main/data/"
WATCH_HANDLES = {"karpathy","steipete","gregisenberg","levelsio","egeberkina","marclou"}


def reset_posts(get, now, epoch):
    doc = get(RESETS)
    fetched = epoch(doc.get("fetched_at"))
    if (doc.get("stale") is not False or doc.get("is_prediction") is not False
            or doc.get("upstream_status") != "ok" or doc.get("error")
            or not 0 <= now-fetched <= 600 or not 0 <= now-epoch(doc.get("upstream_generated_at")) <= 900
            or epoch(doc.get("fresh_until")) <= now or not isinstance(doc.get("data"),list)):
        raise ValueError
    for item in doc["data"][:5]:
        if not isinstance(item,dict) or not isinstance(item.get("source"),dict):
            continue
        ref = item["source"]
        when = epoch(item.get("announced_at"))
        if (ref.get("type")=="x_post" and ref.get("author")=="thsottiaux" and when<=fetched
                and not item.get("is_prediction")):
            yield dict(handle="thsottiaux",id=item.get("id"),url=ref.get("url"),
                       created_at=when,text=item.get("text"))


def watch_posts(get, now, epoch):
    state = get(WATCH+"state/state.json")
    snapshots = state.get("snapshots")
    if not isinstance(snapshots,dict):
        raise ValueError
    when=max((epoch(v.get("checked_at")) for v in snapshots.values() if isinstance(v,dict)),default=0)
    if not 0 <= now-when <= 5400:
        return
    slot=datetime.fromtimestamp(when,timezone(timedelta(hours=8)))
    doc=get(WATCH+slot.strftime("hourly/%Y-%m-%d/%H%M.json"))
    if epoch(doc.get("run_at"))!=when or not isinstance(doc.get("posts"),list):
        raise ValueError
    for item in doc["posts"][:150]:
        if not isinstance(item,dict):
            continue
        sid=item.get("id")
        name=str(item.get("user")).lower()
        posted=epoch(item.get("created_at"))
        if (isinstance(sid,str) and isinstance(snapshots.get(sid),dict)
                and epoch(snapshots[sid].get("checked_at"))==when
                and name in WATCH_HANDLES and 0 <= when-posted <= 43200):
            yield dict(item,handle=name,created_at=posted)


def collect(read,now,epoch):
    rows, reports = [], {}
    for key,reader in (("resets",reset_posts),("watch",watch_posts)):
        info=reports[key]=dict(checked_at=stamp(now),ok=False)
        def get(url):
            code,data=read(key,url)
            info["http"]=code
            if code!=200:
                raise ValueError
            doc=json.loads(data)
            if not isinstance(doc,dict):
                raise ValueError
            return doc
        try:
            found=list(reader(get,now,epoch))
            info.update(ok=True,rows=len(found))
            rows.extend((key,r) for r in found)
        except (ValueError,TypeError,RecursionError,OverflowError,OSError):
            continue
    return rows,reports
