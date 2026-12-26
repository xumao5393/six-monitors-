"""Fixtures only. No online access, credentials or writes to repository data."""
import json
import os
import tempfile
import unittest
from email.utils import formatdate
from pathlib import Path
from unittest.mock import patch

import x_compare as c

NOW = 1798245600
MESSAGE = "An untrusted long example which never goes into a receipt."
ENV = dict(GITHUB_ACTIONS="true", GITHUB_REPOSITORY="xumao5393/six-monitors-", GITHUB_REF="refs/heads/main")


def post(owner="OpenAI", sec=NOW-60):
    sid = str(((sec * 1000 - 1288834974657) << 22) + 12345)
    return ("https://x.com/"+owner+"/status/"+sid,sec,MESSAGE)


def rss(owner="OpenAI", rows=None):
    data = "<rss><channel><link>https://x.com/"+owner+"</link>"
    for link,sec,text in rows if rows is not None else [post(owner)]:
        data += ("<item><link>"+link+"</link><pubDate>"+formatdate(sec,usegmt=True)+
                 "</pubDate><description>"+text+
                 '&lt;div class="rsshub-quote"&gt;other&lt;/div&gt;</description></item>')
    return (data+"</channel></rss>").encode()


def embed(owner):
    return json.dumps(dict(author_url="https://twitter.com/"+owner,
                           url=post(owner)[0].replace("x.com","twitter.com"),
                           html="<blockquote><p>"+MESSAGE+"</p></blockquote>")).encode()


def fixture(url):
    owner = next((a for a in c.ACCOUNTS if a in url),"")
    if url == c.ARCHIVE:
        return 200, json.dumps({"items":[dict(source="X @"+a,url=post(a)[0],ts=NOW-60,desc=MESSAGE)
                                        for a in (*c.ACCOUNTS,"noother")]}).encode()
    if url.startswith("https://syndication.twitter.com/"):
        return 200,b"<html>empty</html>"
    if url.startswith("https://rsshub.app/"):
        return 200,rss(owner)
    if url.startswith("https://publish.x.com/"):
        return 200,embed(owner)
    if url.startswith("https://x.com/"):
        return 200,b"html"
    raise AssertionError("unexpected request")


def simulated(now,stopped,get=fixture):
    return c.observe(now,stopped,get,lambda b,n:[post(n)],lambda:True)


class SourceComparison(unittest.TestCase):
    def test_original_only_and_dedupe(self):
        good=post()
        rows=[post(sec=NOW-8*86400),good,good,post("another"),post(sec=NOW+1),
              (good[0],NOW-67,MESSAGE), (good[0].replace("x.com","x.com.example"),NOW-60,MESSAGE)]
        report,valid=c.examine(200,rss(rows=rows),"OpenAI",c.rss_rows,NOW)
        self.assertEqual((report["matched"],report["last_24h"],report["rejected"],report["duplicate"]),(2,1,4,1))
        self.assertEqual(report["newest_at"],c.stamp(NOW-60))
        self.assertEqual(next(iter(valid.values()))[1],MESSAGE)

    def test_wrong_channel_or_html_and_entities(self):
        for data in (rss("AnthropicAI"),b"<html/>",b"<!DOCTYPE rss>"+rss(),b"not xml",b""):
            out,valid=c.examine(200,data,"OpenAI",c.rss_rows,NOW)
            self.assertEqual(out["state"],"parse_failed")
            self.assertEqual(valid,{})

    def test_empty_old_and_missing_timeline_differ(self):
        self.assertEqual(c.examine(200,rss(rows=[]),"OpenAI",c.rss_rows,NOW)[0]["state"],"empty")
        self.assertEqual(c.examine(200,b"","OpenAI",lambda b,n:None,NOW)[0]["state"],"no_embedded_timeline")
        data=rss(rows=[post(sec=NOW-90000)])
        self.assertEqual(c.examine(200,data,"OpenAI",c.rss_rows,NOW)[0]["state"],"older_only")

    def test_optional_parser_and_no_automatic_fallback(self):
        calls=[]
        def get(url):
            calls.append(url)
            return 200,b""
        result=c.observe(NOW,set(),get,health=lambda:False)
        self.assertFalse(any(u.startswith("https://x.com/") for u in calls))
        self.assertEqual(result["checks"]["OpenAI"]["oembed"]["state"],"no_id")

    def test_no_content_or_links_in_report(self):
        calls=[]
        def get(url):
            calls.append(url)
            return fixture(url)
        result=simulated(NOW,set(),get)
        self.assertEqual(len(calls),9)
        self.assertEqual(set(result["checks"]),{"OpenAI","AnthropicAI"})
        for x in result["checks"].values():
            self.assertEqual((x["shared_ids"],x["also_archived"]),(1,1))
            self.assertTrue(x["oembed"]["identity_match"])
            self.assertTrue(x["oembed"]["text_prefix_match"])
        saved=json.dumps(result)
        for word in (MESSAGE,"https://","another",post()[0].split("/")[-1]):
            self.assertNotIn(word,saved)

    def test_canonical_feed_redirect_only(self):
        src = "https://rsshub.app/twitter/user/OpenAI"
        self.assertTrue(c.allowed_redirect(src,src+"/"))
        for dest in ["https://others.test","https://rsshub.app/login",src+"?id=5",src+"@unauthorized"]:
            self.assertFalse(c.allowed_redirect(src,dest))
        self.assertEqual(c.examine(302,b"docs","OpenAI",c.rss_rows,NOW)[0]["destination"],"docs")

    def test_parser_fixture(self):
        def check(body,name):
            self.assertIn(b'"__typename": "Tweet"',body)
            return [("https://x.com/OpenAI/status/1800000000000000000",1717988417,"ok")]
        with patch.object(c,"profile_rows",check):
            self.assertTrue(c.profile_fixture())
        if c.shutil.which("php"):
            self.assertTrue(c.profile_fixture())

    def test_public_embed_filters(self):
        def entry(name, **extra):
            return {"content":{"tweet":{"user":{"screen_name":name},"id_str":post()[0].split("/")[-1],
                                "created_at":formatdate(NOW-60,usegmt=True),"text":MESSAGE,**extra}}}
        entries=[entry("OpenAI"),entry("Else"),entry("OpenAI",retweeted_status=True),
                 entry("OpenAI",permalink="/OpenAI/status/123")]
        obj={"props":{"pageProps":{"timeline":{"entries":entries}}}}
        raw=('<script id="__NEXT_DATA__">'+json.dumps(obj)+'</script>').encode()
        summary,_=c.examine(200,raw,"OpenAI",c.embedded_rows,NOW)
        self.assertEqual((summary["matched"],summary["rejected"]),(1,2))

    def test_reject_wrong_id_or_author(self):
        sid=post()[0].split("/")[-1]
        self.assertFalse(c.oembed(200,embed("OpenAI"),"OpenAI",sid+"1",MESSAGE)["identity_match"])
        self.assertFalse(c.oembed(200,embed("OpenAI"),"AnthropicAI",sid,MESSAGE)["identity_match"])
        self.assertFalse(c.oembed(200,embed("OpenAI"),"OpenAI",sid,"not the same"*5)["text_prefix_match"])

    def test_denial_persists(self):
        for code in (401,403,429):
            calls=[]
            def get(url):
                calls.append(url)
                return code,b""
            stopped=set()
            rep=simulated(NOW,stopped,get)
            self.assertEqual(rep["checks"]["AnthropicAI"]["rsshub"]["state"],"stopped")
            self.assertEqual(len(calls),4)
            simulated(NOW+300,stopped,get)
            self.assertEqual(len(calls),4)

    def test_limit_isolation_and_time_gate(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,ENV):
            feed=Path(tmp,"editorial-feed.json")
            feed.write_bytes(b"unchanged")
            for step,expect in [(0,True),(30,False),(300,True),(600,True),(1000,False)]:
                self.assertEqual(c.run(tmp,NOW+step,simulated),expect)
            doc=json.loads(Path(tmp,c.FILE).read_text())
            self.assertTrue(doc["complete"])
            self.assertFalse(doc["included_in_feed"])
            self.assertEqual(len(doc["rounds"]),3)
            self.assertEqual(feed.read_bytes(),b"unchanged")

    def test_no_automatic_restart_after_deadline(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,ENV):
            self.assertFalse(c.run(tmp,c.SUNSET,simulated))
            self.assertFalse(Path(tmp,c.FILE).exists())

    def test_other_refs_and_expiration(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,ENV):
            with patch.dict(os.environ,{"GITHUB_REF":"refs/heads/unrelated"}):
                self.assertFalse(c.run(tmp,NOW,simulated))
            self.assertTrue(c.run(tmp,NOW,simulated))
            self.assertFalse(c.run(tmp,NOW+c.WINDOW+1,simulated))


if __name__=="__main__":
    unittest.main()
