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
        a = self.run_case(rows, code=503)
        self.assertEqual(a["deferred"], {r["id"]:p.stamp(NOW+10800) for r in rows[:-1]})
        self.assertNotIn(TXT, json.dumps(a))
        b = self.run_case(rows, a, now=NOW+3600)
        self.assertEqual(b["stats"]["requested"], 1)
        self.assertEqual(b["items"][0]["id"], rows[-1]["id"])
        c = self.run_case(rows, b, now=NOW+10800)
        self.assertEqual(c["deferred"], {})
        self.assertEqual(c["items"][0]["id"], rows[0]["id"])

    def test_cached_results_do_not_starve_more_authors(self):
        names = [f"user{i}" for i in range(14)]
        sources = [dict(handle=name,group="ai_first") for name in names]
        rows = [row(i,name=name) for i,name in enumerate(names)]
        def get(link):
            if link.startswith(p.ARCHIVE):
                return 200,json.dumps(dict(date=link[-15:-5],items=rows)).encode()
            url=parse_qs(urlsplit(link).query)["url"][0]
            return 200,json.dumps(dict(url=url,author_url=url.split("/status/")[0],
                                       html="<p>"+TXT+"</p>")).encode()
        one=p.collect(sources,{},p.stamp(NOW),get)
        self.assertEqual(one["stats"]["confirmed"],10)
        again=p.collect(sources,one,p.stamp(NOW+90),get)
        self.assertEqual(again["stats"]["requested"],0)
        self.assertEqual(again["items"],one["items"])
        two=p.collect(sources,again,p.stamp(NOW+3600),get)
        self.assertEqual(two["stats"]["requested"],4)
        self.assertEqual(two["stats"]["reused"],10)
        self.assertEqual(len(two["items"]),14)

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
