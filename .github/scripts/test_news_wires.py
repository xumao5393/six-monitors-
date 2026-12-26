import json
import unittest
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import news_wires as wire
import public_posts as posts
from test_public_posts import NOW, TXT, row
from x_compare import stamp


class WireTest(unittest.TestCase):
    def setUp(self):
        reset=row(name="thsottiaux")
        watch=row(20,name="karpathy")
        self.when=stamp(NOW-10)
        self.reset=dict(stale=False,is_prediction=False,upstream_status="ok",fetched_at=stamp(NOW-40),
                        fresh_until=stamp(NOW+100),upstream_generated_at=stamp(NOW-50),
                        data=[dict(id=reset["id"],announced_at=stamp(reset["created_at"]),text=TXT,
                                   source=dict(type="x_post",author="thsottiaux",url=reset["url"]))])
        self.state=dict(snapshots={watch["id"]:dict(checked_at=self.when)})
        self.content=dict(run_at=self.when,posts=[dict(watch,user="karpathy",created_at=stamp(watch["created_at"]))])
        self.calls=[]

    def get(self,url):
        self.calls.append(url)
        if url==wire.RESETS:
            body=self.reset
        elif url==wire.WATCH+"state/state.json":
            body=self.state
        elif url.startswith(wire.WATCH+"hourly/"):
            suffix=datetime.fromtimestamp(NOW-10,timezone(timedelta(hours=8))).strftime("hourly/%Y-%m-%d/%H%M.json")
            self.assertEqual(url,wire.WATCH+suffix)
            body=self.content
        elif url in (posts.LIVE_URL,posts.PRIMARY_URL):
            body=dict(ok=True,items=[])
        else:
            self.assertEqual(urlsplit(url).netloc,"publish.x.com")
            link=parse_qs(urlsplit(url).query)["url"][0]
            body=dict(url=link,author_url=link.split("/status/")[0],html="<p>"+TXT+"</p>")
        return 200,json.dumps(body).encode()

    def run_wires(self):
        return posts.collect([dict(handle="karpathy",group="ai_first")],{},stamp(NOW),self.get,
                             live=True,fast=True,author_result=lambda:([],{}))

    def test_independent_posts(self):
        out=self.run_wires()
        self.assertEqual(out["stats"]["wire_verified"],2)
        self.assertEqual(out["stats"]["requested"],2)
        self.assertEqual(out["coverage"]["roster_verified"],1)
        self.assertEqual(out["stats"]["within_15m"],2)
        self.assertEqual({r["discovery"] for r in out["items"]},{"resets","watch"})

    def test_prediction_or_old_snapshot(self):
        initial=self.reset
        for key,value in (("is_prediction",True),("stale",True),("upstream_status","failed"),
                          ("error","failed"),("fresh_until",stamp(NOW)),("fetched_at",stamp(NOW-601)),
                          ("upstream_generated_at",stamp(NOW-901))):
            self.reset=dict(initial,**{key:value})
            self.assertEqual(self.run_wires()["stats"]["wire_verified"],1)

    def test_wrong_snapshot_and_author(self):
        self.content["run_at"]=stamp(NOW-200)
        self.reset["data"][0]["source"]["author"]="different"
        self.assertFalse(self.run_wires()["items"])
        self.assertFalse(any("publish.x.com" in url for url in self.calls))

    def test_no_state_or_untrusted_time(self):
        self.state={"snapshots":{"1":{"checked_at":"https://unrelated.example"}}}
        self.assertEqual(self.run_wires()["stats"]["wire_verified"],1)
        self.assertFalse(any("hourly/" in url for url in self.calls))
