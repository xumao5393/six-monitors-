"""Aggregate the finite, live publication test. No unverified post text."""
import hashlib
import math
from author_feeds import tier
from public_posts import _epoch, valid
from x_compare import stamp

DAY = 86400
STEP = 240


def fingerprint(sid):
    return hashlib.sha256(sid.encode("ascii")).hexdigest()[:24]


def roster(sources):
    return {s["handle"].lower() for s in sources if s.get("handle")
            and s.get("group") in ("ai_first","ai_creators","industry_data_cn")} - {
            s["handle"].lower() for s in sources if s.get("handle") and s.get("group")=="media_caution"}


def new(start, key, names):
    return dict(schema=1, run=key, phase="running", started_at=stamp(start),
                ends_at=stamp(start+DAY), interval_seconds=STEP,
                roster={n:tier(n) for n in sorted(names)}, reads={}, attempts={}, failures=[],
                first={}, reference={}, ticks=[], summary={})


def verify(index, feed, brief, now):
    if feed.get("generated_at") != brief.get("generated_at") or not feed.get("generated_at"):
        raise ValueError("edition mismatch")
    updates = feed["x_updates"]
    if updates != brief.get("x_updates") or updates["checked_at"] != index["checked_at"]:
        raise ValueError("updates mismatch")
    if index["hour_requests"]>32 or index["authors"]["used"]>24:
        raise ValueError("hourly limit")
    ids = [p["id"] for p in index["items"] if not p.get("stale")]
    if len(ids)!=len(set(ids)) or len(ids)>60:
        raise ValueError("index limit or duplicate")
    if any(not valid(p,now) for p in index["items"] if not p.get("stale")):
        raise ValueError("invalid active record")
    recent = sorted((p["id"] for p in index["items"] if not p.get("stale")
                     and now-_epoch(p["published_at"])<=10800),key=int,reverse=True)
    if recent != [p["id"] for p in updates["items"]]:
        raise ValueError("update membership")
    if index["mode"]=="full":
        events = feed["events"]
        if len({e["event_id"] for e in events})!=len(events) or len(events)>300:
            raise ValueError("edition membership")


def observe(report, index):
    now = _epoch(index["checked_at"])
    start = _epoch(report["started_at"])
    ticks = report["ticks"]
    if not start<=now<start+DAY or (ticks and now<=ticks[-1]["at"]):
        return False
    authors, live, stats = index["authors"],index["live"],index["stats"]
    for name,info in authors.get("batch",{}).items():
        if name not in report["roster"] or info.get("at")!=now:
            continue
        report["attempts"][name]=report["attempts"].get(name,0)+1
        if info["state"]=="ok":
            report["reads"][name]=report["reads"].get(name,0)+1
    for key,when in authors.get("reference",{}).items():
        if start<=when<=now:
            report["reference"].setdefault(key,when)
    for p in index["items"]:
        t = _epoch(p["published_at"])
        if t>=start and valid(p,now):
            report["first"].setdefault(fingerprint(p["id"]),dict(
                handle=p["handle"],posted=t,check=now,origin=p.get("discovery","archive")))
    ticks.append(dict(at=now,mode=index["mode"],live=live.get("state") in ("ok","empty")
                      and not live.get("reused") and _epoch(live.get("checked_at"))==now,
                      both=not live.get("partial") and len(live.get("streams",{}))==2,
                      within_15m=stats["within_15m"],within_1h=stats["within_1h"],
                      roster=index["coverage"]["roster_verified"],rss=len(authors.get("batch",{})),
                      rss_ok=authors.get("success",0),embed=stats["requested"],
                      stale=stats["stale"],age=stats["latest_post_age_seconds"]))
    return True


def confirm_commit(report, index, committed):
    # Always use git's data commit time, never FETCHED_AT or a cache hit.
    if not report["ticks"]:
        return
    tick = report["ticks"][-1]
    if tick["at"] != _epoch(index["checked_at"]) or committed<tick["at"]:
        return
    tick.setdefault("commit",committed)
    for p in report["first"].values():
        if p["check"]==tick["at"]:
            p.setdefault("commit",committed)


def distribution(seq, goal):
    values = sorted(seq)
    return dict(count=len(values),within_goal=sum(v<=goal for v in values),goal_seconds=goal,
                p50=values[(len(values)-1)//2] if values else None,
                p95=values[math.ceil(.95*len(values))-1] if values else None,
                maximum=values[-1] if values else None)


def summarize(report, now):
    start=_epoch(report["started_at"])
    end=min(start+DAY,now)
    ticks=report["ticks"]
    live=[t["at"] for t in ticks if t["live"]]
    bounds=[start]+live+[end]
    gaps=[b-a for a,b in zip(bounds,bounds[1:])]
    roster=report["roster"]
    published={key:p for key,p in report["first"].items() if "commit" in p and p["commit"]<=end}
    reference=set(report["reference"])
    hits=len(reference & published.keys())
    groups={}
    for group,goal in (("S",300),("A",900),("B",900),("other",900)):
        names={n for n in roster if roster[n]==group}
        posts=[p for p in published.values() if roster.get(p["handle"],"other")==group]
        groups[group]=dict(accounts=len(names),tried=len(names & report["attempts"].keys()),
                           read=len(names & report["reads"].keys()),
                           authors_published=len({p["handle"] for p in posts}),
                           latency=distribution((p["commit"]-p["posted"] for p in posts),goal))
    expected=max(1,math.ceil((end-start)/STEP))
    report["summary"]=dict(elapsed_seconds=end-start,expected_slots=expected,checks=len(ticks),
        live_checks=len(live),both_streams=sum(t["live"] and t["both"] for t in ticks),
        live_slots=len({(t-start)//STEP for t in live}),largest_gap_seconds=max(gaps),
        gaps_over_5m=sum(g>300 for g in gaps),failed_runs=len(report["failures"]),
        attempted_accounts=len(report["attempts"]),read_accounts=len(report["reads"]),
        never_read=sorted(roster.keys()-report["reads"].keys()),
        verified_posts_published=len(published),groups=groups,
        roster_reference_posts=len(reference),reference_published=hits,
        reference_percent=round(100*hits/len(reference),2) if reference else None,
        publish_seconds=distribution((t["commit"]-t["at"] for t in ticks if "commit" in t),120))
    report["updated_at"]=stamp(now)
    if now>=start+DAY:
        report["phase"]="finished"
        report["continuous"]=max(gaps)<=300 and not report["failures"]
    return report
