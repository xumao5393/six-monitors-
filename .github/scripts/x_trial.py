"""Bounded 24-hour CI publication test and independent foreground scheduler."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from public_posts import _epoch, LIVE_INTERVAL
from x_compare import stamp
from x_metrics import (DAY, STEP, new, roster, observe, verify, summarize, confirm_commit)

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT/"monitors/data"
REPORT = "x-validation.json"
INDEX = "post-index.json"
FEED = "editorial-feed.json"
BRIEF = "editorial-brief.json"
PART = 17400


def read(name, folder=DATA):
    return json.loads((folder/name).read_text(encoding="utf-8"))


def active(state, now):
    return (state.get("phase")=="running" and 0<=now-_epoch(state.get("updated_at"))<540
            and now<_epoch(state.get("ends_at")))


def mode(now, edition, live):
    # Also catch up a missed full edition on a delayed scheduler.
    boundary=((now-17*60)//3600)*3600+17*60
    if edition<boundary and now-edition>=2400:
        return "--full"
    return "--x-only" if now-live>=LIVE_INTERVAL else "skip"


def choose(now, folder=DATA):
    return mode(now,_epoch(read(BRIEF, folder)["generated_at"]),
                _epoch(read(INDEX,folder).get("live",{}).get("checked_at")))


def git(*args):
    for i in range(3):
        try:
            return subprocess.check_output(["git",*args],cwd=ROOT,text=True,timeout=60).strip()
        except subprocess.SubprocessError:
            if args[0] not in ("pull","push") or i==2:
                raise
            time.sleep(3*(i+1))


def save_report(report, folder=DATA):
    tmp=folder/(REPORT+".tmp")
    tmp.write_text(json.dumps(report,separators=(",",":"),ensure_ascii=False)+"\n",encoding="utf-8")
    tmp.replace(folder/REPORT)


def collect_once(kind, folder, report=None, timeout=330):
    """Stage and check a whole edition before anything can be published."""
    with tempfile.TemporaryDirectory() as temp:
        base=Path(temp)
        target=base/"monitors/data"
        scripts=base/".github/scripts"
        shutil.copytree(ROOT/".github/scripts",scripts,ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(folder,target)
        before=read(INDEX,target)
        subprocess.run([sys.executable,"-B",str(scripts/"snapshot.py"),kind],cwd=base,
                       check=True,timeout=timeout)
        index=read(INDEX,target)
        if index["checked_at"]==before["checked_at"]:
            if kind=="--x-only" and choose(int(time.time()),folder)=="skip":
                return False
            raise ValueError("No new index")
        verify(index,read(FEED,target),read(BRIEF,target),_epoch(index["checked_at"]))
        names=[f.name for f in target.glob("*.json") if f.name!=REPORT] if kind=="--full" else [INDEX,FEED,BRIEF]
        if kind=="--x-only":
            for name in (FEED,BRIEF):
                old,updated=read(name,folder),read(name,target)
                old.pop("x_updates",None)
                updated.pop("x_updates",None)
                if old!=updated:
                    raise ValueError("hourly edition changed")
        for name in names:
            out=folder/name
            source=target/name
            if out.exists() and source.read_bytes()==out.read_bytes():
                continue
            tmp=out.with_suffix(".publish")
            shutil.copyfile(source,tmp)
            tmp.replace(out)
        if report is not None:
            observe(report,index)
        return True


def next_due(start, now):
    return start + ((now-start)//STEP+1)*STEP


def segment(key):
    if os.environ.get("GITHUB_ACTIONS")!="true" or os.environ.get("GITHUB_REF")!="refs/heads/main":
        raise RuntimeError("CI on main only")
    if git("status","--porcelain","--","monitors/data"):
        raise RuntimeError("unclean checkout")
    git("config","user.name","github-actions[bot]")
    git("config","user.email","41898282+github-actions[bot]@users.noreply.github.com")
    initial=int(time.time())
    until=initial+PART
    while True:
        if int(time.time())>=until:
            return
        git("pull","--ff-only","origin","main")
        now=int(time.time())
        report=read(REPORT) if (DATA/REPORT).exists() else {}
        if report.get("run")!=key:
            if active(report,now):
                raise RuntimeError("another acceptance test is active")
            report=new(now,key,roster(read("quote-sources.json")["sources"]))
        if report["phase"]=="finished":
            return
        start=_epoch(report["started_at"])
        end=start+DAY
        if report["ticks"]:
            confirm_commit(report, read(INDEX),int(git("log","-1","--format=%ct","--","monitors/data/"+INDEX)))
        last=report.get("last_attempt",0)
        if last and now<end:
            due=next_due(start,last)
            wake=min(end,due,until)
            if wake>now:
                time.sleep(max(0,wake-time.time()))
                if wake==until:
                    return
                # Check for newer repository data after the wait.
                git("pull","--ff-only","origin","main")
                now=int(time.time())
        kind="report"
        if now<end:
            kind=choose(now)
            report["last_attempt"]=now
            if kind!="skip":
                try:
                    collect_once(kind,DATA,report)
                except (subprocess.SubprocessError,ValueError,KeyError,OSError) as exc:
                    print("::warning::Snapshot validation failed",type(exc).__name__,flush=True)
                    report["failures"].append(dict(at=now,mode=kind,reason=type(exc).__name__))
        # Finish only on the next pass to include the last real data commit.
        summarize(report,now if now>=end else min(end-1,int(time.time())))
        save_report(report)
        git("add","--","monitors/data/*.json")
        git("commit","-m","test(data): X 24h "+kind+" [skip ci]")
        # Never overwrite a concurrent change. A later segment can resume from main.
        git("push","origin","HEAD:main")
        print("Published",kind,report["updated_at"],report["summary"],flush=True)
        if report["phase"]=="finished":
            break


def serve(folder):
    """For an independent host. Deliberately has no git or publishing credentials."""
    folder=Path(folder).resolve()
    if folder==DATA.resolve():
        raise ValueError("use a separate output folder")
    if not folder.exists():
        shutil.copytree(DATA,folder,ignore=shutil.ignore_patterns(REPORT))
    from apscheduler.schedulers.blocking import BlockingScheduler
    scheduler=BlockingScheduler(timezone="UTC")
    def tick():
        kind=choose(int(time.time()),folder)
        if kind!="skip":
            collect_once(kind,folder)
    from datetime import datetime,timezone
    scheduler.add_job(tick, "interval", seconds=STEP, next_run_time=datetime.now(timezone.utc),
                      coalesce=True,max_instances=1,misfire_grace_time=60)
    scheduler.start()


if __name__=="__main__":
    cmd=sys.argv[1]
    if cmd=="--segment":
        segment(os.environ["GITHUB_RUN_ID"])
    elif cmd=="--serve":
        serve(sys.argv[2])
    elif cmd=="--mode":
        state=read(REPORT) if (DATA/REPORT).exists() else {}
        now=int(time.time())
        print("skip" if active(state,now) else choose(now))
    else:
        raise SystemExit("use --segment, --mode or --serve OUTPUT_FOLDER")
