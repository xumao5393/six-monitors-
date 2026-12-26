import json
import unittest
from urllib.parse import parse_qs, urlsplit

import public_posts as p

NOW = 1798250400
SRC = [dict(group="ai_first", handle="Example")]
TXT = "A long enough statement for testing public consistency today on a model release."


def row(i=0, name="example", text=TXT):
    when = NOW-120-i
    sid = str(((when*1000 - 1288834974657) << 22) + 23)
    return dict(handle=name, id=sid, created_at=when, text=text, url=f"https://x.com/{name}/status/{sid}")


class Cases(unittest.TestCase):
    def run_case(self, rows, prior=None, code=200, text=TXT, author="example", now=NOW):
        self.calls = []
        def get(link):
            self.calls.append(link)
            if link.startswith(p.ARCHIVE):
                return 200, json.dumps(dict(date=link[-15:-5], items=rows)).encode()
            self.assertEqual(urlsplit(link).hostname, "publish.x.com")
            return code, json.dumps({"url": parse_qs(urlsplit(link).query)["url"][0],
                                  "author_url":"https://twitter.com/"+author, "html":"<p>"+text+"</p>"}).encode()
        return p.collect(SRC, prior or {}, p.stamp(now), get)

    def test_exact(self):
        a = self.run_case([row()])
        self.assertEqual(a["stats"]["confirmed"], 1)
        self.assertTrue(p.valid(a["items"][0], NOW))
        b = self.run_case([row()], a, now=NOW+3600)
        self.assertEqual(a["items"], b["items"])
        self.assertEqual(b["stats"]["requested"], 0)
        self.assertFalse(p.valid(a["items"][0], NOW+21600))

    def test_discard(self):
        a = self.run_case([dict(row(), id="1"), row(1, "other"), row(2,text="RT @other "+TXT),
                           row(3),row(3,text=TXT+"abc"),row(36*3600),row(-3600),
                           dict(row(4), created_at=NOW), dict(row(5),url="https://example.org/")])
        self.assertEqual(len(self.calls),2)
        self.assertEqual(a["items"],[])
        self.assertEqual(self.run_case([row()],text=TXT[::-1])["items"],[])
        self.assertEqual(self.run_case([row()],author="someone")["items"],[])

    def test_denied(self):
        a = self.run_case([row(),row(1)],code=429)
        self.assertEqual(a["stats"]["requested"],1)
        self.assertIn("embed", a["retry_after"])
        self.assertTrue(a["partial"])
        self.assertEqual(self.run_case([row()],a)["items"],[])
        self.assertEqual(len(self.calls),2)

    def test_fallback(self):
        a = self.run_case([row()])
        b = p.collect(SRC,a,p.stamp(NOW + 3600),lambda _: (503,b""))
        self.assertFalse(b["ok"])
        self.assertEqual([dict(a["items"][0], stale=True)], b["items"])
        self.assertEqual(a["fetched_at"],b["fetched_at"])

    def test_short_and_mention(self):
        short="Small AI lab"
        self.assertEqual(self.run_case([row(text=short)],text=short+" pic.twitter.com/Abc123")["stats"]["confirmed"],1)
        for suffix in (" https://unrelated.org", " pic.twitter.com/ABC?x=1", " edited pic.twitter.com/123"):
            self.assertFalse(self.run_case([row(text=short)],text=short+suffix)["items"])
        for txt in ("今天模型全面开源", "@partner 今天模型开源了！"):
            r = row(text=txt)
            result = self.run_case([r], text=txt)
            self.assertTrue(p.valid(result["items"][0], NOW))
            self.assertEqual(result["items"][0]["prefix_chars"], len(p.normalized(txt)))
            for bad in (txt+"。", txt+"后续"):
                self.assertFalse(self.run_case([r], text=bad)["items"])
            self.assertFalse(self.run_case([r], text=txt, author="other")["items"])
            self.assertFalse(self.run_case([dict(r, is_reply=True)], text=txt)["items"])
        self.assertFalse(self.run_case([row(text="模型开源了")], text="模型开源了")["items"])

    def test_partial_cache(self):
        a = self.run_case([row()])
        def get(url):
            day = url[-15:-5]
            if day == a["items"][0]["archive_date"]:
                return 503, b""
            return 200, json.dumps(dict(date=day, items=[])).encode()
        b = p.collect(SRC, a, p.stamp(NOW + 3600), get)
        self.assertTrue(b["partial"])
        self.assertEqual(b["items"], [dict(a["items"][0], stale=True)])
        self.assertFalse(p.valid(b["items"][0], NOW + 3600))
        c = self.run_case([row()], b, now=NOW+7200)
        self.assertEqual(c["items"], a["items"])
        d = self.run_case([row()], c, code=503, now=NOW+21600)
        self.assertEqual(d["items"], b["items"])
        self.assertFalse(p.valid(d["items"][0], NOW+21600))
        e = self.run_case([row()], d, now=NOW+32400)
        self.assertEqual(e["items"][0]["verified_at"], p.stamp(NOW+32400))
        self.assertFalse(self.run_case([row()], c, code=404, now=NOW+21600)["items"])

    def test_rotation(self):
        rows = [row(i) for i in range(p.LIMIT+1)]
        a = self.run_case(rows, code=404)
        self.assertEqual(a["deferred"], {r["id"]:p.stamp(NOW+10800) for r in rows[:-1]})
        self.assertNotIn(TXT, json.dumps(a))
        b = self.run_case(rows, a, now=NOW+3600)
        self.assertEqual(b["stats"]["requested"], 1)
        self.assertEqual(b["items"][0]["id"], rows[-1]["id"])
        c = self.run_case(rows, b, now=NOW+10800)
        self.assertEqual(c["deferred"], {})
        self.assertEqual(c["items"][0]["id"], rows[0]["id"])

    def test_cached_results_do_not_starve_more_authors(self):
        names = [f"user{i}" for i in range(p.LIMIT+4)]
        sources = [dict(handle=name,group="ai_first") for name in names]
        rows = [row(i,name=name) for i,name in enumerate(names)]
        def get(link):
            if link.startswith(p.ARCHIVE):
                return 200,json.dumps(dict(date=link[-15:-5],items=rows)).encode()
            url=parse_qs(urlsplit(link).query)["url"][0]
            return 200,json.dumps(dict(url=url,author_url=url.split("/status/")[0],
                                       html="<p>"+TXT+"</p>")).encode()
        one=p.collect(sources,{},p.stamp(NOW),get)
        self.assertEqual(one["stats"]["confirmed"],p.LIMIT)
        # Simulate an hour whose remaining slots were consumed by fast updates.
        one["hour_requests"] = p.HOURLY_LIMIT
        again=p.collect(sources,one,p.stamp(NOW+90),get)
        self.assertEqual(again["stats"]["requested"],0)
        self.assertEqual(again["items"],one["items"])
        two=p.collect(sources,again,p.stamp(NOW+3600),get)
        self.assertEqual(two["stats"]["requested"],4)
        self.assertEqual(two["stats"]["reused"],p.LIMIT)
        self.assertEqual(len(two["items"]),p.LIMIT+4)

    def test_raw_outage_same_file_only(self):
        import base64
        hits = []
        wrong = False
        def get(url):
            hits.append(url)
            if url.startswith(p.ARCHIVE):
                return 503, b""
            self.assertTrue(url.startswith(p.CONTENTS))
            path = url[len(p.CONTENTS):].split("?")[0]
            raw = json.dumps(dict(date=path[-15:-5],items=[])).encode()
            return 200, json.dumps(dict(type="file",encoding="base64",size=len(raw),
                path=path if not wrong else "unrelated.json",
                content=base64.encodebytes(raw).decode())).encode()
        a=p.collect(SRC,{},p.stamp(NOW),get)
        self.assertEqual(a["stats"]["archives"],2)
        self.assertEqual(len(hits),4)
        wrong=True
        self.assertFalse(p.collect(SRC,{},p.stamp(NOW),get)["ok"])
        hits.clear()
        def denied(url):
            hits.append(url)
            return 403,b""
        self.assertFalse(p.collect(SRC,{},p.stamp(NOW),denied)["ok"])
        self.assertEqual(len(hits),1)

    def test_post_preview(self):
        item = row()
        base = "https://pub-0708f297139a4d9a96070f16eb21ca4f.r2.dev/media/2026/12/26/"
        real = base + item["id"] + "/image_0.jpg"
        item["images"] = [base+"123/image_0.jpg",real+"?token=secret",real]
        out = self.run_case([item])
        self.assertEqual([m["url"] for m in out["items"][0]["media"]], [real])
        self.assertTrue(out["items"][0]["media"][0]["check_with_original"])
        self.assertNotIn(real, str(self.run_case([item],author="wrong")))


class LiveCases(unittest.TestCase):
    def setUp(self):
        self.live = []
        self.primary = []
        self.primary_calls = 0
        self.archive = []
        self.lookups = []
        self.live_calls = 0
        self.code = 200

    def get(self, url):
        if url == p.PRIMARY_URL:
            self.primary_calls += 1
            return 200, json.dumps(dict(ok=True, items=self.primary)).encode()
        if url == p.LIVE_URL:
            self.live_calls += 1
            return self.code, json.dumps(dict(ok=True, items=self.live)).encode()
        if url.startswith(p.ARCHIVE):
            return 200, json.dumps(dict(date=url[-15:-5], items=self.archive)).encode()
        self.assertEqual(urlsplit(url).netloc, "publish.x.com")
        status = parse_qs(urlsplit(url).query)["url"][0]
        self.lookups.append(status.rsplit("/",1)[-1])
        return 200, json.dumps(dict(url=status, author_url=status.split("/status/")[0],
                                   html="<p>" + TXT + "</p>")).encode()

    def collect(self, prior=None, now=NOW, leads=None, sources=SRC):
        return p.collect(sources, prior or {}, p.stamp(now), self.get, leads=leads, live=True)

    def test_live_priority_and_reuse(self):
        self.live = [row(name="vllm_project"), row(5), dict(row(8), monitored="other")]
        self.archive = [row(3800), row(4000)]
        first = self.collect()
        self.assertEqual(first["stats"]["within_1h"], 2)
        self.assertEqual(first["stats"]["latest_post_age_seconds"], 120)
        self.assertEqual(first["coverage"]["status"], "within_1h")
        self.assertEqual(first["coverage"]["project_verified"], 1)
        self.assertEqual(first["stats"]["live_verified"],2)
        self.assertEqual(first["stats"]["discovered"], 4)
        self.assertEqual(self.lookups, [row(name="vllm_project")["id"], row(5)["id"], row(3800)["id"]])
        again = self.collect(first, NOW + 90)
        self.assertEqual(self.live_calls, 1)
        self.assertEqual(first["items"], again["items"])
        self.assertEqual(again["stats"]["requested"], 0)
        self.assertEqual(again["stats"]["latest_post_age_seconds"], 210)
        self.assertEqual(again["coverage"]["latest_discovered_at"],first["coverage"]["latest_discovered_at"])
        self.live = []
        later = self.collect(again, NOW + 7*3600)
        self.assertEqual(later["stats"]["live_verified"],0)
        self.assertEqual(later["coverage"]["status"],"older_only")

    def test_newer_posts_replace_old_without_failure(self):
        self.archive = [row(5000)]
        prior = self.collect()
        self.live = [row(), row(1)]
        result = self.collect(prior, NOW + 3600)
        self.assertEqual([r["id"] for r in result["items"]], [r["id"] for r in self.live])
        self.assertEqual(result["stats"]["stale"], 0)
        self.assertFalse(result["partial"])
        self.assertEqual(result["stats"]["requested"], 2)

    def test_author_id_only(self):
        leads = [row(i)["url"] for i in range(5)] + [row(120,name="other")["url"]]
        first = self.collect(leads=leads)
        self.assertEqual(first["stats"]["requested"],2)
        self.assertEqual(first["stats"]["link_only"],2)
        self.assertEqual(first["items"],[])
        self.assertNotIn(TXT, str(first))
        self.assertTrue(all(not p.valid(item, NOW) for item in first["link_checks"]))
        again = self.collect(first, NOW + 10, leads)
        self.assertEqual(again["stats"]["requested"],0)
        self.assertEqual(again["link_checks"], first["link_checks"])
        self.archive = [row()]
        later = self.collect(again, NOW+3600, leads)
        self.assertTrue(p.valid(later["items"][0], NOW+3600))
        self.assertNotIn(row()["id"], [r["id"] for r in later["link_checks"]])

    def test_live_failure_limited_to_live(self):
        self.code = 429
        self.archive=[row()]
        first = self.collect()
        self.assertTrue(first["ok"] and first["partial"])
        self.assertEqual(first["stats"]["confirmed"],1)
        again = self.collect(first, NOW+3600)
        self.assertEqual(again["live"]["state"],"backoff")
        self.assertEqual(self.live_calls,1)
        self.assertEqual(first["items"],again["items"])

    def test_handle_and_text_disagreement_excluded(self):
        self.live=[row(), row(1,name="other"), row(2,name="excluded")]
        self.archive=[row(text=TXT+"conflict")]
        first=self.collect(leads=[row()["url"]], sources=SRC+[dict(handle="excluded",group="media_caution")])
        self.assertFalse(first["items"])
        self.assertEqual(self.lookups,[])

    def test_no_project_starvation(self):
        names = [f"first{i}" for i in range(16)]
        self.archive = [row(i, name=name) for i, name in enumerate(names)]
        self.live = [row(i+1000, name=name) for i,name in enumerate(sorted(p.PROJECTS))]
        first=self.collect(sources=[dict(group="ai_first",handle=n) for n in names])
        self.assertEqual(first["coverage"]["project_verified"],8)
        self.assertEqual(first["coverage"]["roster_verified"],8)
        self.assertEqual(first["stats"]["requested"],16)

    def test_primary_dedup_conflict_and_refresh(self):
        self.live = [row(),row(1)]
        self.primary = [row(),row(1,text="different text with enough letters"),row(2,name="goodside")]
        first = self.collect()
        self.assertEqual(first["stats"]["conflicts"],1)
        self.assertEqual(first["stats"]["authors_within_1h"],2)
        self.assertEqual(len(self.lookups),2)
        again = self.collect(first,NOW+300)
        self.assertTrue(again["live"]["reused"])
        self.primary.append(row(3,name="sundarpichai"))
        later = self.collect(again,NOW+900)
        self.assertEqual(later["stats"]["confirmed"],1)
        self.assertEqual(later["stats"]["within_15m"],0)
        self.assertEqual(self.primary_calls,2)

    def test_topical_and_exclusions(self):
        self.primary = [row(name="elonmusk",text="Meet the family https://ai.example"),
                        row(1,name="scobleizer",text="OpenAI and an interesting AI story here"),
                        row(2,name="goodside")]
        self.collect(sources=[dict(handle="goodside",group="media_caution")])
        self.assertEqual(self.lookups,[row(1)["id"]])
        self.code = 429
        self.collect()
        self.assertEqual(self.primary_calls,1)

    def test_reserve_and_fast_budget(self):
        self.primary = [row(i,name=f"user{i}") for i in range(12)]
        self.archive = [row(5000)]
        src = SRC+[dict(handle=f"user{i}",group="ai_first") for i in range(12)]
        def run(used):
            return p.collect(src,dict(checked_at=p.stamp(NOW),hour_requests=used),
                             p.stamp(NOW), self.get, live=True, fast=True)
        self.assertEqual(run(0)["stats"]["requested"],6)
        self.assertEqual(run(30)["stats"]["requested"],2)
        self.assertEqual(run(32)["stats"]["requested"],0)
        self.assertEqual(self.collect(dict(checked_at=p.stamp(NOW-10),hour_requests=32),sources=src)
                         ["stats"]["requested"],13)
        self.primary = []
        self.assertEqual(run(0)["stats"]["requested"],0)
        self.assertEqual(self.collect(dict(checked_at=p.stamp(NOW),hour_requests=24))["stats"]["requested"],0)

    def test_fast_missing_roster_uses_only_spare_capacity(self):
        src = SRC+[dict(handle=n,group="ai_first") for n in ("alice","bob","chris")]
        self.live = [row(4000), row(4100), row(4300,"alice"), row(4400,"bob"),
                     row(4500,"chris"), row(3600,"goodside"), row(name="alice")]
        def run(used):
            return p.collect(src,dict(checked_at=p.stamp(NOW),hour_requests=used),
                             p.stamp(NOW), self.get, live=True, fast=True)
        a = run(0)
        self.assertEqual([x["handle"] for x in a["items"]],["alice","example","bob"])
        self.assertEqual(a["stats"]["roster_backfill_requests"],2)
        self.assertEqual(a["stats"]["within_1h"],1)
        self.assertEqual(run(22)["hour_requests"],24)
        self.assertEqual(run(24)["stats"]["requested"],1)

    def test_temporary_embed_outage_does_not_lose_whole_first_hour(self):
        self.live = [row(),row(5000)]
        def get(url):
            if url.startswith("https://publish.x.com/"):
                return 503,b""
            return self.get(url)
        a=p.collect(SRC,{},p.stamp(NOW),get,live=True)
        self.assertEqual(a["deferred"][row()["id"]],p.stamp(NOW+1200))
        self.assertEqual(a["deferred"][row(5000)["id"]],p.stamp(NOW+10800))
        self.assertEqual(self.collect(a,NOW+900)["stats"]["requested"],0)
        self.assertEqual(self.collect(a,NOW+1200)["stats"]["confirmed"],1)

    def test_supplement_evidence_and_cache(self):
        first = row(4000)
        second = row(4200, name="swyx")
        calls = []
        def send(url):
            if url in p.SUPPLEMENTS.values():
                calls.append(url)
                if url == p.SUPPLEMENTS["relay"]:
                    items = [dict(source="X @swyx",url=second["url"],ts=second["created_at"],desc=TXT)]
                    return 200,json.dumps(dict(generated_at=p.stamp(NOW),items=items)).encode()
                tweet = dict(first,created_at=p.stamp(first["created_at"]))
                group = dict(handle="example",tweets=[tweet,dict(tweet,id=second["id"]),
                             dict(tweet,text="@user Reply"),dict(tweet,url=second["url"])])
                return 200,json.dumps(dict(generated_at=p.stamp(NOW),x=[group])).encode()
            return self.get(url)
        result = p.collect(SRC,{},p.stamp(NOW),send,live=True,supplements=True)
        self.assertEqual(result["stats"]["supplement_verified"],2)
        self.assertEqual(result["supplements"]["signal"]["matched"],1)
        self.assertEqual(result["coverage"]["roster_verified"],1)
        self.assertEqual(result["stats"]["within_1h"],0)
        self.assertEqual(result["items"][0]["published_at"],p.stamp(first["created_at"]))
        next_run = p.collect(SRC,result,p.stamp(NOW+900),send,live=True,fast=True,supplements=True)
        self.assertEqual(next_run["items"],result["items"])
        self.assertEqual(next_run["stats"]["requested"],0)
        self.assertEqual(len(calls),2)
        self.assertEqual(next_run["archives"],[])
        self.assertFalse(next_run["partial"])

    def test_supplement_denial_and_expiration(self):
        for dt in (-p.LIFE-1,1):
            with self.assertRaises(ValueError):
                p._supplement("relay",json.dumps(dict(items=[],generated_at=p.stamp(NOW+dt))),NOW)
        self.archive=[row()]
        def send(url):
            if url == p.SUPPLEMENTS["signal"]:
                return 429,b""
            return self.get(url)
        result = p.collect(SRC,{},p.stamp(NOW),send,live=True,supplements=True)
        self.assertIn("supplement",result["retry_after"])
        self.assertEqual(result["stats"]["confirmed"],1)

    def test_fast_keeps_verified_archive_without_renewal(self):
        self.archive=[row(7000)]
        prior=self.collect()
        self.live=[row(4,name="swyx")]
        fast=p.collect(SRC,prior,p.stamp(NOW+900),self.get,live=True,fast=True)
        self.assertEqual(fast["items"][1],prior["items"][0])
        self.assertEqual(fast["stats"]["confirmed"],1)
        self.assertEqual(fast["stats"]["archives"],0)

    def test_full_index_keeps_roster_without_displacing_breaking_news(self):
        from unittest.mock import patch
        self.archive = [row(120000),row(125000,"alice")]
        src = SRC + [dict(group="ai_first",handle="alice")]
        old=self.collect(sources=src)
        self.live = [row(name="swyx"),row(4100,"goodside"),row(4200,"goodside")]
        with patch.object(p,"INDEX_LIMIT",3):
            first=self.collect(old,NOW+900,sources=src)
            self.assertEqual([r["handle"] for r in first["items"]],["swyx","example","alice"])
            second=self.collect(first,NOW+1800,sources=src)
            self.assertEqual(second["items"],first["items"])
        with patch.object(p,"INDEX_LIMIT",1):
            limited=self.collect(old,NOW+900,sources=src)
            self.assertEqual(limited["items"][0]["handle"],"swyx")

    def test_roster_priority_after_breaking_news(self):
        self.archive=[row(81000),row(4200,name="goodside"),row(name="swyx")]
        self.collect()
        self.assertEqual(self.lookups,[row()["id"],row(81000)["id"],row(4200)["id"]])
