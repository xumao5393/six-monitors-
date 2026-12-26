"""Exercise only local fixtures. Never consult external or private data."""
from contextlib import redirect_stdout
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import snapshot as s
import public_posts as p


T = "2026-12-26T02:00:00Z"
URL = "https://openai.com/index/example/"
XID = str(((p._epoch(T)*1000 - 120000 - 1288834974657) << 22) + 99)
XURL = "https://x.com/example/status/" + XID


class Integration(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(s, "DATA", self.enterContext(tempfile.TemporaryDirectory())))
        self.enterContext(patch.object(s, "FETCHED_AT", T))
        self.enterContext(redirect_stdout(io.StringIO()))

    def test_write_guard(self):
        s.save("x.json", dict(n=1))
        with self.assertRaises(ValueError):
            s.save("x.json", dict(n=float("nan")))
        self.assertEqual(s.load_old("x.json"), dict(n=1))
        self.assertEqual(len(list(Path(s.DATA).iterdir())), 1)

    def test_utf8_inputs(self):
        doc = {"title": "选题与原帖 🐼"}
        s.save("sample.json", doc)
        self.assertEqual(s.load_old("sample.json"), doc)
        self.assertEqual(s._ef_load("sample.json")[0], doc)

    def test_cached_x_status(self):
        earlier = "2026-12-26T01:59:00Z"
        post = dict(handle="example", id=XID, url=XURL, verified_at=earlier,
                    published_at="2026-12-26T01:58:00Z", excerpt="An announcement about new tools",
                    verification="x_oembed_author_id_prefix")
        other = str(int(XID)+1)
        s.save("post-index.json", dict(ok=True, checked_at=T, fetched_at=T,
            live=dict(state="ok", checked_at=earlier, reused=True), stats=dict(within_1h=99),
            items=[post, dict(post, id=other, url=XURL.replace(XID,other))]))
        s.build_editorial_feed()
        x = s.load_old("editorial-brief.json")["x_status"]
        self.assertEqual((x["within_1h"], x["authors_within_1h"], x["verified_this_run"]), (2,1,0))
        self.assertEqual(x["latest_post_at"], post["published_at"])
        self.assertEqual(x["live_checked_at"], earlier)
        self.assertTrue(x["live_reused"])
        with patch.object(s, "FETCHED_AT", "2026-12-26T03:00:00Z"):
            s.build_editorial_feed()
        x = s.load_old("editorial-brief.json")["x_status"]
        self.assertEqual((x["item_count"], x["within_1h"], x["authors_within_1h"]), (2,0,0))

    def test_fast_clock_and_admission(self):
        post = dict(handle="example", id=XID, url=XURL, verified_at=T, published_at="2026-12-26T01:58:00Z",
                    excerpt="An announcement about new tools",verification="x_oembed_author_id_prefix")
        idx = dict(ok=True, checked_at=T, items=[post, dict(post, stale=True),dict(post,verification="unverified")])
        edition = {"generated_at":"2026-12-26T01:30:00Z","events":[{"example":1}]}
        for name in ("editorial-feed.json","editorial-brief.json"):
            s.save(name,edition)
        with patch.object(s,"build_public_posts", return_value=idx) as job:
            s.refresh_x_only()
            job.assert_called_once_with(fast=True)
        docs = [s.load_old(name) for name in ("editorial-feed.json","editorial-brief.json")]
        self.assertEqual(docs[0],docs[1])
        updates = docs[0].pop("x_updates")
        self.assertEqual(docs[0],edition)
        self.assertEqual(updates["items"],[post])
        self.assertEqual(updates["within_1h"],1)
        self.assertEqual(s.x_updates(idx,"2026-12-26T03:00:00Z")["items"],[])
        self.assertEqual(s.x_updates(dict(idx,checked_at="2026-12-26T05:00:00Z"),
                                     "2026-12-26T05:00:00Z")["items"],[])

    def test_fast_mismatched_editions_and_cooldown(self):
        s.save("editorial-feed.json",dict(generated_at=T))
        with patch.object(s,"build_public_posts") as job:
            with self.assertRaises(RuntimeError):
                s.refresh_x_only()
            s.save("editorial-brief.json",dict(generated_at=T))
            s.save("post-index.json",dict(live=dict(checked_at=T)))
            s.refresh_x_only()
            job.assert_not_called()

    def test_merge_evidence(self):
        rss = (f'<feed><entry><title>Example update</title><updated>2026-12-30T02:00:00Z</updated>'
               f'<link href="{URL}"/><link rel="self" href="https://openai.com/rss"/>'
               f'<published>{T}</published><summary><![CDATA[<p>There are 32 releases in this example.</p>'
               f'<img src="/test.jpg"><a href="{XURL}">link</a>]]></summary></entry></feed>')
        items = s._qs_parse_feed(rss.encode())
        src = dict(name="Example",status="ok",group="ai_first",grade="vendor",
                   last_success_at=T,items=items)
        s.save("quote-sources.json",dict(fetched_at=T,sources=[src,dict(src,group="media_caution")]))
        s.build_editorial_feed()
        first = s.load_old("editorial-feed.json")
        self.assertEqual(first["stats"]["events"],1)
        row = first["events"][0]
        ev = row["evidence"]
        self.assertEqual((ev["url"], ev["read_status"], ev["grade"]), (URL,"excerpt_only","vendor"))
        self.assertEqual(row["published_at"],T)
        self.assertEqual(ev["media"][0]["rights"],"unverified")
        self.assertNotIn("rss_signals",row)
        self.assertNotIn(XID, str(first))
        self.assertIn(XURL, str(s.load_old("source-evidence.json")))
        brief = s.load_old("editorial-brief.json")
        self.assertEqual(brief["sections"]["recent"],[row["event_id"]])
        self.assertEqual(brief["sections"],first["reading_index"])
        s.build_editorial_feed()
        self.assertEqual(first, s.load_old("editorial-feed.json"))

    def test_gate_and_isolation(self):
        post = dict(handle="example",id=XID,url=XURL,verified_at=T,published_at="2026-12-26T01:58:00Z",
                    excerpt="The new model can run locally on a watch",
                    verification="x_oembed_author_id_prefix")
        for name in ("fx-probe", "x-source-check", "x-reverse-check"):
            s.save(name+".json",dict(items=[post]))
        s.build_editorial_feed()
        self.assertEqual(s.load_old("editorial-feed.json")["events"],[])
        for i, example in enumerate([dict(post, stale=True),dict(post, url="https://example.org"),
                                     dict(post, verification="unverified"),post]):
            s.save("post-index.json",dict(ok=True, items=[example],checked_at=T,fetched_at=T))
            s.build_editorial_feed()
            feed=s.load_old("editorial-feed.json")
            self.assertEqual(feed["stats"]["x_embed_checked"], int(i==3))
        self.assertEqual(feed["events"][0]["evidence"]["url"], XURL)
        self.assertEqual(feed["events"][0]["publication_age"],"within_1h")

    def test_recommendations(self):
        lanes = dict(hn=dict(ok=True, updated_at=T, items=[
            dict(title="OpenAI 发布新模型",link=URL),
            dict(title="AI 在医疗中的使用",link=URL+"1",carried_at=T),
            dict(title="AI search",link="https://x.com/search?q=ai"),
            dict(title="AI stocks",link=URL+"2")]))
        got, avoid = s._xt_recommendations(lanes,{}, {})
        self.assertEqual(len(got),1)
        self.assertEqual((got[0]["category"],got[0]["question"]),("ai",""))
        self.assertNotIn(URL,[r["link"] for r in avoid])
        lanes["hn"]["updated_at"]="2026-12-25T20:00:00Z"
        self.assertFalse(s._xt_recommendations(lanes,{}, {})[0])
        self.assertEqual(s._xt_fit("An ordinary chair", "hn")[1],"general")

    def test_old_builder_does_not_refresh(self):
        s.save("hot.json",dict(ok=True,checked_at="2026-12-25T02:00:00Z"))
        with patch.object(s,"LIVE_ENRICHMENT",True):
            obj, st=s._ef_load("hot.json")
            self.assertFalse(st["ok"])
            self.assertTrue(s._ef_sample(obj,dict(ok=True,updated_at=T))[1])
