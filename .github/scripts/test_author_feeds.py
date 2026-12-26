from email.utils import formatdate
import json
import unittest
from urllib.parse import urlsplit, parse_qs
import author_feeds as feeds
import public_posts as posts
from test_public_posts import NOW, SRC, TXT, row


def xml(name="example", item=None, text=TXT):
    item=item or row()
    return (f"<rss><channel><link>https://x.com/{name}</link>"
            f"<item><link>{item['url']}</link><pubDate>{formatdate(item['created_at'],usegmt=True)}</pubDate>"
            f"<description>{text}</description></item></channel></rss>").encode()


class AuthorCases(unittest.TestCase):
    def test_read_identity_and_time(self):
        seen=lambda b: feeds.parse(b,"example",NOW)[0]
        self.assertEqual(seen(xml()),[row()])
        for body in [xml(item=row(name="other")),xml(item=dict(row(),created_at=NOW)),
                     xml(item=row(-300)),xml(text="RT @friend something else"),xml(text="@someone hello")]:
            self.assertEqual(seen(body),[])
        for bad in [xml("other"),b"<!DOCTYPE feed>"+xml()]:
            with self.assertRaises(ValueError):
                seen(bad)

    def test_budget_and_rotation(self):
        roster={"user"+str(i) for i in range(55)}
        contacted=[]
        def get(url):
            name=url.split("/")[-1]
            contacted.append(name)
            return 200,xml(name,row(name=name))
        prior={}
        for i in range(5):
            rows,prior=feeds.collect(roster,set(),prior,NOW+i*600,get)
        self.assertEqual(len(contacted),24)
        self.assertEqual(len(set(contacted)),24)
        self.assertEqual(prior["state"],"cooldown")
        _,later=feeds.collect(roster,set(),prior,NOW+3600,get)
        self.assertEqual(later["used"],6)
        self.assertEqual(len(set(contacted)),30)

    def test_denial_and_bad_input(self):
        roster={"example","other","third","fourth","bad/../path"}
        _,first=feeds.collect(roster,set(),{},NOW,lambda url:(429,b""))
        self.assertEqual(first["used"],2)
        _,again=feeds.collect(roster,set(),first,NOW+3600,lambda url:self.fail())
        self.assertEqual(again["state"],"backoff")
        _,bad=feeds.collect(roster,set(),{},NOW,lambda url:(200,b"<not_xml"))
        self.assertEqual(bad["used"],4)
        self.assertEqual(bad["state"],"unavailable")

    def test_single_timeout_slot(self):
        roster=set(feeds.HOT)
        history={"dotey":dict(at=NOW-320,http=0),"vista8":dict(at=NOW-400,http=0)}
        first=feeds.plan(roster,set(),history,NOW)
        self.assertEqual(first[0],"vista8")
        self.assertNotIn("dotey",first)
        history["vista8"]["retried"]=True
        self.assertEqual(feeds.plan(roster,set(),history,NOW)[0],"dotey")

    def test_missing_author_timeout_slots(self):
        history={n:dict(at=NOW-400,http=0) for n in ("a","b","c","d","e","f")}
        history["a"]["retried"]=True
        history["b"]["http"]=403
        history["c"]["at"]=NOW-200
        roster=set(history)|{"new"}
        self.assertEqual(feeds.plan(roster,{"d"},history,NOW),["e","f","new"])
        _,out=feeds.collect(roster,{"d"},{"history":history},NOW,lambda url:(0,b""))
        self.assertTrue(out["history"]["e"]["retried"])
        self.assertNotIn("f",feeds.plan(roster,set(),out["history"],NOW+400))

    def test_recheck_missed_author_after_budget_resets(self):
        t = NOW + 3200
        raw = row(4000)
        def get(url):
            return 200,xml(item=raw)
        batch = feeds.collect({"example"},set(),{},t,get)
        out=self.run_check(lambda:batch,prior=dict(checked_at=posts.stamp(t),hour_requests=24),t=t)
        self.assertEqual(out["authors"]["waiting"],["example"])
        self.assertEqual(out["items"],[])
        def query(at,covered=frozenset()):
            return feeds.collect({"example"},covered,out["authors"],at,get)
        self.assertFalse(query(t+310)[0])
        self.assertFalse(query(NOW+3610,{"example"})[0])
        again=self.run_check(lambda:query(NOW+3610),prior=out,t=NOW+3610)
        self.assertEqual(again["coverage"]["roster_verified"],1)
        self.assertEqual(again["authors"]["waiting"],[])
        self.assertEqual(again["stats"]["within_1h"],0)

    def test_old_timeline_is_not_coverage(self):
        info=dict(at=NOW,state="ok",latest_at=posts.stamp(NOW-posts.LIFE-100))
        out=self.run_check(lambda:([],dict(history={"example":info})))
        self.assertEqual(out["authors"]["older_only"],["example"])
        self.assertEqual(out["coverage"]["roster_verified"],0)
        self.assertFalse(out["items"])

    def run_check(self,raw,author="example",prior=None,t=NOW):
        def get(link):
            if link.startswith(("https://tibo.cc/","https://raw.githubusercontent.com/aehyok/")):
                return 503,b""
            if link in (posts.LIVE_URL,posts.PRIMARY_URL):
                return 200,json.dumps(dict(ok=True,items=[])).encode()
            self.assertEqual(urlsplit(link).hostname,"publish.x.com")
            url=parse_qs(urlsplit(link).query)["url"][0]
            return 200,json.dumps(dict(url=url,author_url="https://twitter.com/"+author,html="<p>"+TXT+"</p>")).encode()
        return posts.collect(SRC,prior or {},posts.stamp(t),get,live=True,fast=True,author_result=raw)

    def test_independent_confirmation_and_expiry(self):
        def origin():
            return feeds.collect({"example"},set(),{},NOW,lambda url:(200,xml()))
        out=self.run_check(origin)
        self.assertEqual(out["stats"]["author_rss_verified"],1)
        self.assertEqual(out["stats"]["latest_live_candidate_at"],posts.stamp(NOW-120))
        self.assertEqual(out["items"][0]["discovery"],"author_rss")
        self.assertFalse(self.run_check(origin,author="wrong")["items"])
        again=self.run_check(lambda:([],{}),prior=out,t=NOW+1800)
        self.assertEqual(again["items"],out["items"])
        self.assertEqual(again["stats"]["requested"],0)
        expired=self.run_check(lambda:([],{}),prior=out,t=NOW+21600)
        self.assertEqual(expired["coverage"]["roster_verified"],0)

    def test_failure_isolation_and_conflict(self):
        def failed():
            raise RuntimeError("provider error")
        self.assertEqual(self.run_check(failed)["authors"]["state"],"failed")
        out=self.run_check(lambda:([row(),row(text=TXT[::-1])],{}))
        self.assertFalse(out["items"])
        self.assertEqual(out["stats"]["conflicts"],1)
        self.assertNotIn(TXT,str(out))
