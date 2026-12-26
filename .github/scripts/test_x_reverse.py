"""No live requests, only aggregate outputs."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import x_reverse as r

NOW = 1798248000
SID = "1800000000000000000"
LINK = "https://openai.com/index/alpha"
TEXT = "Synthetic archive content for an example only. "
ROW = dict(handle="openai", url="https://x.com/openai/status/"+SID, id=SID,
           created_at=1717988417, text=TEXT+LINK)
SOURCE = dict(handle="OpenAI", group="ai_first", status="ok", feed="https://openai.com/news/rss.xml",
              items=[{"url": LINK+"/"}])
SHORT = "https://t.co/ABCDef0102"


def page(*rows):
    return json.dumps(dict(date=r.DATES[0], items=rows or [ROW])).encode()


def embed(author="OpenAI", text=TEXT, target=SHORT):
    return json.dumps(dict(url=ROW["url"], author_url="https://twitter.com/"+author,
                           html=f'<p>{text}<a href="{target}">source</a></p>')).encode()


class Reverse(unittest.TestCase):
    def test_strict_links(self):
        self.assertEqual(r.article(LINK+"/","OpenAI"), "/index/alpha")
        for link in (LINK+"?ref=x", LINK+"#other", LINK+"%20", "https://openai.com.evil/index/alpha",
                     "https://example.com/?q="+LINK, "javascript:"+LINK, "http://openai.com/index/alpha"):
            self.assertIsNone(r.article(link,"OpenAI"))
        self.assertEqual(r.indexed(b'<a href="/research/x"></a><a href="/news/y"></a>'
                          b'<a href="//evil.org/research/test"></a>', r.INDEXES[1]), {"/research/x"})

    def test_only_matching_posts(self):
        def matches(*rows):
            return r.archive_matches(rows,"OpenAI",{"/index/alpha"},NOW)
        self.assertEqual(len(matches(ROW,ROW)),1)
        for override in (dict(handle="Fake"),dict(url=ROW["url"]+"1"),dict(id=int(SID)),
                         dict(created_at=NOW+1),dict(created_at=0),dict(text="RT @foo "+LINK),
                         dict(text="https://evil.org/?q="+LINK),dict(zh=LINK,text=TEXT)):
            self.assertFalse(matches({**ROW,**override}))
        self.assertFalse(matches(ROW,dict(ROW,text=TEXT+"other")))

    def check_doc(self, doc, target=LINK, **options):
        def get(location):
            if location.startswith(r.ARCHIVE):
                return 200, page()
            if location in r.INDEXES:
                return 200, b""
            self.assertTrue(location.startswith("https://publish.x.com/oembed?"))
            return 200, doc
        return r.compare([SOURCE],NOW,get,options.get("resolve",lambda addr:(301,target)))

    def test_match_and_redact(self):
        result=self.check_doc(embed())
        self.assertEqual(result["counts"]["OpenAI"]["destination_also"],1)
        for token in (LINK, SHORT, SID, "http://", "https://", TEXT, "alpha"):
            self.assertNotIn(token,json.dumps(result))
        self.assertFalse(result["included_in_feed"])

    def test_identity_text_destination_separate(self):
        for doc, expected in ((embed("fake"),(0,0,0)), (embed(text="x"),(1,0,0)), (embed(),(1,1,0)),
                              (embed(target=LINK),(1,1,1))):
            row = self.check_doc(doc,target=LINK+"-other")["counts"]["OpenAI"]
            self.assertEqual(tuple(row[k] for k in ("author_and_id","prefix_also","destination_also")),expected)

    def test_shortlink_does_not_follow_untrusted_hosts(self):
        def fail(_):
            self.fail("unexpected URL request")
        self.check_doc(embed(target="https://t.co.evil/abcdefghi"),resolve=fail)
        self.check_doc(embed(author="Bad"),resolve=fail)
        self.assertEqual(r.short_target("https://t.co/abcdefghi?next=test"),(0,None))

    def test_stop_on_denials(self):
        seen=[]
        result=r.compare([SOURCE],NOW,lambda addr: (seen.append(addr) or 429,b""))
        self.assertEqual(len(seen), 2)
        self.assertEqual(result["stopped"],["archive","publisher"])
        self.assertEqual(self.check_doc(embed(),resolve=lambda x:(403,None))["stopped"],["short_link"])

    def test_ambiguous_article_not_sampled(self):
        sid2=str(int(SID)+1)
        second=dict(ROW, id=sid2,url=ROW["url"][:-len(SID)]+sid2)
        def read(loc):
            self.assertFalse(loc.startswith("https://publish.x.com/"))
            return (200,page(ROW,second)) if loc.startswith(r.ARCHIVE) else (404,b"")
        stats=r.compare([SOURCE],NOW,read)["counts"]["OpenAI"]
        self.assertEqual((stats["matched_paths"],stats["ambiguous_paths"],stats["checked"]),(1,1,0))

    def test_once_and_errors_closed(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {
            "GITHUB_REPOSITORY":"xumao5393/six-monitors-","GITHUB_ACTIONS":"true",
            "GITHUB_REF":"refs/heads/main"}):
            Path(d,"quote-sources.json").write_text('{"sources":[]}')
            prior=Path(d,"x-source-check.json")
            prior.write_text('{"complete":true,"rounds":[{"stopped":["oembed"]}]}')
            calls=[]
            def bad(*a):
                calls.append(1)
                raise ValueError(TEXT)
            self.assertFalse(r.run(d,NOW,bad))
            prior.write_text('{"complete":true,"rounds":[{"stopped":["x_embedded"]}]}')
            self.assertFalse(r.run(d,r.UNTIL,bad))
            self.assertTrue(r.run(d,NOW,bad))
            self.assertFalse(r.run(d,NOW,bad))
            self.assertEqual(len(calls),1)
            self.assertNotIn(TEXT,Path(d,r.RECEIPT).read_text())
