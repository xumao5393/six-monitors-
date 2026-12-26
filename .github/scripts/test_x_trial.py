import unittest

import author_feeds as feeds
import public_posts as posts
import x_metrics as metrics
import x_trial as trial
from x_compare import stamp
from test_public_posts import SRC, NOW, row, TXT
from test_author_feeds import xml


class Trial(unittest.TestCase):
    def test_pacing_and_rotation(self):
        history={}
        names={"member"+str(i) for i in range(42)} | set(feeds.HOT) | set(list(feeds.CORE)[:7])
        totals={}
        for i in range(15*6):
            now=NOW+240*i
            used=totals.get(now//3600,0)
            batch=feeds.paced_plan(names,set(),history,now,[],used)
            self.assertEqual(len(set(batch)),len(batch))
            self.assertLessEqual(len(batch),2)
            totals[now//3600]=used+len(batch)
            history.update({name:{"at":now,"state":"ok"} for name in batch})
        self.assertEqual(names,set(history))
        self.assertEqual(set(totals.values()),{24})

    def test_paced_backoff(self):
        names={"example","other","one","two"}
        _,r=feeds.collect(names,set(),{},NOW,lambda u:(429,b""),paced=True)
        self.assertEqual(r["used"],2)
        _,r=feeds.collect(names,set(),r,NOW+3600,lambda u:self.fail(),paced=True)
        self.assertEqual(r["state"],"backoff")

    def test_clock(self):
        self.assertEqual(trial.mode(NOW+1020,NOW-3400,NOW+900),"--full")
        self.assertEqual(trial.mode(NOW+1020,NOW-900,NOW+900),"skip")
        self.assertEqual(trial.mode(NOW+1020,NOW-900,NOW+780),"--x-only")
        self.assertEqual(trial.next_due(NOW,NOW+710),NOW+720)
        state=metrics.new(NOW,"job",set())
        metrics.summarize(state,NOW)
        self.assertTrue(trial.active(state,NOW+539))
        self.assertFalse(trial.active(state,NOW+540))

    def test_recovery_never_catches_up_a_backlog(self):
        names={f"author{i}" for i in range(55)}
        resume=NOW+6*3600+34*60
        prior={"resume_at":resume,"history":{"author0":dict(at=resume-21600,http=429)}}
        calls=[]
        def send(url):
            calls.append(url)
            return 503,b""
        for seconds,expected in [(-1,0),(0,1),(240,1),(480,2),(960,3),(1440,4),
                                 (1680,4),(1920,5)]:
            _,prior=feeds.collect(names,set(),prior,resume+seconds,send,paced=True)
            self.assertEqual(len(calls),expected)
            self.assertEqual(prior["slow_until"],resume+64800)
        self.assertEqual(len(set(calls)),len(calls))
        self.assertEqual(len(feeds.paced_plan(names,set(),{},resume,[],0)),2)

    def test_repeat_limit_stops_after_one_request(self):
        names={f"author{i}" for i in range(55)}
        _,r=feeds.collect(names,set(),{"slow_until":NOW+1},NOW,lambda u:(429,b""),paced=True)
        self.assertEqual(r["used"],1)
        self.assertEqual(r["resume_at"],NOW+21600)
        self.assertEqual(r["slow_until"],NOW+86400)

    def sample(self):
        a,b=row(),row(3)
        item=dict(id=a["id"],handle=a["handle"],url=a["url"],published_at=stamp(a["created_at"]),
                  verified_at=stamp(NOW),excerpt=TXT,verification="x_oembed_author_id_prefix")
        stats=dict(within_15m=1,within_1h=1,requested=1,stale=0,latest_post_age_seconds=120)
        authors=dict(batch={"example":dict(at=NOW,state="ok"),"other":dict(at=NOW,state="unavailable")},
                     used=2,success=1,reference={metrics.fingerprint(x["id"]):x["created_at"] for x in (a,b)})
        return dict(checked_at=stamp(NOW),live=dict(checked_at=stamp(NOW),state="ok",streams={"a":{},"b":{}}),
                    items=[item],stats=stats,authors=authors,mode="fast",coverage=dict(roster_verified=1),hour_requests=1)

    def test_actual_commit_and_denominator(self):
        r=metrics.new(NOW-180,"run",{"example","other"})
        data=self.sample()
        self.assertTrue(metrics.observe(r,data))
        self.assertFalse(metrics.observe(r,data))
        self.assertEqual(metrics.summarize(r,NOW)["summary"]["verified_posts_published"],0)
        metrics.confirm_commit(r,data,NOW+30)
        metrics.confirm_commit(r,data,NOW+90)
        stats=metrics.summarize(r,NOW+90)["summary"]
        self.assertEqual(stats["groups"]["B"]["latency"]["p50"],150)
        self.assertEqual(stats["read_accounts"],1)
        self.assertEqual(stats["attempted_accounts"],2)
        self.assertEqual(stats["reference_percent"],50)
        self.assertEqual(stats["never_read"],["other"])
        metrics.summarize(r,NOW+86400)
        self.assertFalse(r["continuous"])
        self.assertEqual(r["phase"],"finished")

    def test_cached_and_late(self):
        r=metrics.new(NOW,"job",set())
        data=self.sample()
        data["live"]["reused"]=True
        metrics.observe(r,data)
        summary=metrics.summarize(r,NOW+10)["summary"]
        self.assertEqual(summary["live_checks"],0)
        self.assertEqual(summary["roster_reference_posts"],0)
        self.assertIsNone(summary["reference_percent"])
        self.assertEqual(len(r["first"]),0)
        data["checked_at"]=stamp(NOW+86400)
        self.assertFalse(metrics.observe(r,data))

    def test_whole_day(self):
        r=metrics.new(NOW,"job",set())
        data=self.sample()
        for i in range(360):
            data["checked_at"]=data["live"]["checked_at"]=stamp(NOW+240*i)
            metrics.observe(r,data)
        metrics.summarize(r,NOW+86399)
        self.assertEqual(r["phase"],"running")
        metrics.summarize(r,NOW+86400)
        self.assertTrue(r["continuous"])
        self.assertEqual(r["summary"]["live_slots"],360)

    def test_validate_pair(self):
        data=self.sample()
        feed=dict(generated_at=stamp(NOW-3600),
                  x_updates=dict(checked_at=stamp(NOW),items=data["items"]))
        metrics.verify(data,feed,feed,NOW)
        with self.assertRaises(ValueError):
            metrics.verify(data,feed,dict(feed,generated_at="bad"),NOW)
        with self.assertRaises(ValueError):
            metrics.verify(dict(data,hour_requests=33),feed,feed,NOW)
        with self.assertRaises(ValueError):
            metrics.verify(dict(data,items=data["items"]*2),feed,feed,NOW)

    def test_no_unverified_rss_text_or_link(self):
        def author():
            return feeds.collect({"example"},set(),{},NOW,lambda url:(200,xml()),paced=True)
        idx=posts.collect(SRC,{},stamp(NOW),lambda url:(503,b""),live=True,fast=True,author_result=author)
        self.assertNotIn(TXT,str(idx))
        self.assertNotIn(row()["url"],str(idx))
        self.assertNotIn(row()["id"],str(idx["authors"]))
        self.assertEqual(idx["items"],[])
        self.assertIn(metrics.fingerprint(row()["id"]),idx["authors"]["reference"])
