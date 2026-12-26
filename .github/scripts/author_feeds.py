"""Bounded public RSS subscriptions for the existing, public technology roster.

Only return candidates to the caller. A subscription never verifies its own posts.
"""
from concurrent.futures import ThreadPoolExecutor
import re
import time
from xml.etree.ElementTree import ParseError

from x_compare import identity, request, rss_rows, stamp

BASE = "https://rsshub.ktachibana.party/twitter/user/"
HOT = ("vista8", "dotey", "op7418", "testingcatalog", "ehuanglu", "minchoi")
FIRST = ("karpathy", "sama", "OpenAI", "AnthropicAI", "GoogleDeepMind", "DrJimFan",
         "huggingface", "GaryMarcus", "ArtificialAnlys", "rasbt", "fchollet", "_akhaliq")
PER_HOUR = 24
PER_RUN = 6
CORE = frozenset(n.lower() for n in FIRST[:6]) | {"gdb","openai","darioamodei","demishassabis","ylecun"}


def tier(name):
    if name in CORE:
        return "S"
    if name in HOT or name in {n.lower() for n in FIRST} or name in {"emollick","simonw","drfeifei","markgurman"}:
        return "A"
    return "B"


def paced_plan(roster, covered, history, now, waiting, used):
    """Release two slots per five minutes. Always reserve a fair rotation."""
    limit = min(PER_HOUR, 2 + (now % 3600)//150)
    # Never spend a backlog of unused slots in a single cycle.
    slots = min(2, max(0,limit-used))
    candidates = plan(roster,covered,history,now,waiting)
    def age(n):
        return history.get(n,{}).get("at",0)
    # Direct reads are scarcer than aggregate checks. Do not let hot authors
    # or repeated timeouts keep the tail of the list out of the rotation.
    result=[]
    while candidates and len(result)<slots:
        offset=(used+len(result))%4
        if offset==1:
            n=min(candidates,key=lambda x:(x not in waiting,tier(x)!="S",age(x),x))
        elif offset==3:
            n=min(candidates,key=lambda x:(x not in waiting,tier(x)!="A",age(x),x))
        else:
            n=min(candidates,key=lambda x:(age(x),x in covered,tier(x)=="B",x))
        result.append(n)
        candidates.remove(n)
    return result


def plan(roster, covered, history, now, waiting=()):
    popular = [n.lower() for n in HOT if n.lower() in roster]
    rank = {name.lower(): i for i, name in enumerate(FIRST)}
    def last(n):
        return history.get(n, {}).get("at", 0)
    def ready(n):
        return now - last(n) >= (1200 if n in popular else 3600)
    # Two slots for frequent posters, remainder rotate through the *whole*
    # list. Last attempt (including failures) takes precedence over rank.
    # Give at most one of these slots to a timeout from a previous run.
    # Never retry denials or repeat a failed retry on the short interval.
    retry = sorted((n for n in popular if history.get(n,{}).get("http")==0
                    and not history[n].get("retried") and now-last(n)>=300),key=last)[:1]
    front = (retry + sorted((n for n in popular if ready(n) and n not in retry),key=last))[:2]
    # Keep at least two slots for rotation. Re-read the public feed once in
    # the following hour, never promote an old indication to a verified post.
    revisit = sorted((n for n in (set(waiting) & roster) - covered - set(front)
                      if history.get(n,{}).get("state")=="ok"
                      and last(n)//3600 == now//3600-1 and now-last(n)>=300),
                     key=lambda n:(last(n),n))[:2]
    # Spare revisit slots may retry recent network failures once for missing
    # authors. A real HTTP response, including a denial, never qualifies.
    missed = sorted((n for n in roster-covered-set(front)-set(revisit)
                     if history.get(n,{}).get("http")==0 and not history[n].get("retried")
                     and 300 <= now-last(n) < 3600 and n not in popular),
                    key=lambda n:(-last(n),n))
    revisit += missed[:2-len(revisit)]
    rest = sorted((n for n in roster if ready(n) and n not in front and n not in revisit),
                  key=lambda n:(last(n), n in covered, rank.get(n,100), n))
    return front + revisit + rest


def parse(body, name, now):
    from public_posts import _posted
    candidates = []
    newest = 0
    for url, when, text in rss_rows(body, name):
        sid = identity(url, name)
        if not sid or not when or when > now or _posted(sid) != when:
            continue
        if re.match(r"\s*(?:RT\b|Repost(?:ed)?\b|Replying to\b|@)",text,re.I):
            continue
        newest = max(newest, when)
        candidates.append(dict(handle=name, id=sid, url=url, created_at=when, text=text))
    return candidates, newest


def collect(roster, covered, prior, now, get=None, *, paced=False):
    # Do not take a URL or a hostname from a subscription or the previous run.
    roster = {n for n in roster if re.fullmatch(r"[a-z0-9_]{1,15}",n)}
    history = {k:v for k,v in prior.get("history",{}).items()
               if k in roster and isinstance(v,dict) and type(v.get("at")) is int and v["at"] <= now}
    hour = now // 3600
    used = prior.get("used",0) if prior.get("hour")==hour else 0
    until = prior.get("resume_at",0)
    report = dict(hour=hour,used=used,history=history,checked_at=stamp(now),batch={})
    # Carry the reduced rate across hour boundaries and older snapshots.
    # This clock is independent of the mandatory no-request period.
    slow_until = max(prior.get("slow_until",0),max(
        (v["at"]+86400 for v in history.values() if v.get("http")==429),default=0))
    if slow_until>now:
        report["slow_until"]=slow_until
    if until > now:
        return [], dict(report,resume_at=until,state="backoff")
    waiting = prior.get("waiting",())
    if paced:
        names = paced_plan(roster,covered,history,now,waiting,used)
        if slow_until>now:
            last = max((v["at"] for v in history.values()),default=0)
            names = names[:1] if now-last>=480 else []
    else:
        names = plan(roster,covered,history,now,waiting)[:max(0,min(PER_RUN,PER_HOUR-used))]
    if not names:
        return [],dict(report,state="cooldown")
    def one(name):
        try:
            url = BASE + name
            code, body = get(url) if get else request(url,timeout=26)
            if code!=200:
                return [],dict(at=now,http=code,state="unavailable")
            rows, newest = parse(body,name,now)
            return rows,dict(at=now,http=code,state="ok",count=len(rows),
                             latest_at=stamp(newest) if newest else None)
        except (TypeError, ValueError, ParseError, OSError, RecursionError, OverflowError):
            return [],dict(at=now,state="parse_error")
    rows = []
    stop = time.monotonic()+38
    with ThreadPoolExecutor(max_workers=2) as workers:
        for i in range(0,len(names),2):
            if time.monotonic()>=stop or "resume_at" in report:
                break
            pair = names[i:i+2]
            for n,(items,info) in zip(pair,workers.map(one,pair)):
                report["used"] += 1
                if info.get("http")==0 and history.get(n,{}).get("http")==0:
                    info["retried"]=True
                history[n]=info
                report["batch"][n]=info
                rows.extend(items)
                if info.get("http") in (401,403,429):
                    if info["http"]==429:
                        report["slow_until"]=now+86400
                    wait = 21600 if info["http"]==429 else 86400
                    report["resume_at"]=max(report.get("resume_at",0),now+wait)
    ok=sum(i["state"]=="ok" for i in report["batch"].values())
    report.update(success=ok,state="ok" if ok==len(names) else "partial" if ok else "unavailable")
    return rows,report
