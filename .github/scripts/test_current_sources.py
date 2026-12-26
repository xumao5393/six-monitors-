import unittest
import json
from contextlib import redirect_stdout
import io
from tempfile import TemporaryDirectory
from unittest.mock import patch

import current_sources as c
import snapshot as s

T = "2026-12-26T02:00:00Z"
T0 = "2026-12-26T01:12:00Z"
TITLE = "OpenAI releases several new tools for developers"
URL = "https://www.ithome.com/0/998/456.htm"
HN = dict(objectID="12345678", title=TITLE, points=10, num_comments=3,
          url="https://example.org/", created_at=T0)


class Current(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(s, "DATA", self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.object(s, "FETCHED_AT", T))
        self.enterContext(redirect_stdout(io.StringIO()))

    def test_incident(self):
        first = dict(name="Availability", id="abc234567890", created_at=T0, updated_at=T,
                     resolved_at=T, status="resolved")
        doc = dict(page={"url":"https://status.claude.com/"},incidents=[first,
            dict(first, updated_at="2026-12-27T01:00:00Z"), dict(first, id="not here")])
        rows = c._incidents("Claude", json.dumps(doc), c.date(T))
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["incident"]["resolved_at"],T)
        self.assertEqual(rows[0]["published"],T0)
        self.assertEqual(rows[0]["url"],"https://status.claude.com/incidents/abc234567890")
        with self.assertRaises(ValueError):
            c._incidents("OpenAI",json.dumps(doc),c.date(T))

    def test_discussion_time(self):
        src = dict(hits=[HN, dict(HN,objectID="invalid"), dict(HN,points=0),dict(HN,created_at="2026-12-23T00:00:00Z")])
        data = c.collect(T,lambda url:(200,json.dumps(src).encode()) if "algolia.com" in url else (503,b""))
        self.assertTrue(data['ok'])
        self.assertEqual(len(data['items']),1)
        s.save("current-sources.json", data)
        s.build_editorial_feed()
        feed = s.load_old("editorial-feed.json")
        row = feed["events"][0]
        self.assertIsNone(row["published_at"])
        self.assertEqual(row["listed_at"],T0)
        self.assertIn(row["event_id"],feed["reading_index"]["new_discussions"])
        self.assertEqual(row["discussion"]["url"],'https://news.ycombinator.com/item?id=12345678')

    def test_frontpage(self):
        hnrows=s._parse_xt_hn(json.dumps({"hits":[HN]}))
        s.save("x-trends.json",{"ok":True,"fetched_at":T,"lanes":{"hn":dict(ok=True,items=hnrows)}})
        s.build_editorial_feed()
        row=s.load_old("editorial-feed.json")['events'][0]
        self.assertIsNone(row['published_at'])
        self.assertEqual(row["discussion"]["url"],row["evidence"]["url"])
        self.assertEqual(row['evidence']['grade'],'repost')

    def test_rss(self):
        def xml(url,title=TITLE):
            return f'<rss><item><title>{title}</title><link>{url}</link><pubDate>{T0}</pubDate></item></rss>'.encode()
        self.assertEqual(c._rss("ITHome",xml(URL),c.date(T))[0]["published"],T0)
        for body in [xml(URL.replace('www.ithome.com','example.org')),xml(URL,'AI 促销领券')]:
            self.assertEqual(c._rss("ITHome",body,c.date(T)),[])
        x=xml('https://www.techmeme.com/261226/p3').replace(b'</item>',(
            '<description><![CDATA[<a href="https://one.example.com/story">link</a>]]></description></item>').encode())
        r=c._rss('Techmeme',x,c.date(T))[0]
        self.assertNotIn('published',r)
        self.assertEqual(r['url'],'https://one.example.com/story')

    def test_report_match(self):
        obj=dict(checked_at=T,items=[dict(kind="reported",url=URL,title=TITLE,published=T0)])
        lead=dict(title=TITLE+" - abc",publisher="abc",publisher_url="https://ithome.com")
        find=c.match_reports({},obj,T)
        self.assertIsNone(find(dict(lead,publisher_url="https://another-ithome.com")))
        self.assertIsNone(find(dict(lead,title=TITLE+"1")))
        self.assertEqual(find(lead)["url"],URL)
        obj['items'].append(dict(obj['items'][0],url=URL+'2'))
        self.assertIsNone(c.match_reports({},obj,T)(lead))

    def test_publication_day(self):
        self.assertEqual(s._calendar_flag("2026-11",c.date(T)), "older_than_7d")
        self.assertIsNone(s._calendar_flag("2026-12",c.date(T)))
        self.assertEqual(s._calendar_flag("2027-01-02",c.date(T)), "future")
        self.assertIsNone(s._calendar_flag("invalid",c.date(T)))

    def test_trend_links(self):
        xml=b"""<rss xmlns:ht="urn:trend"><item><title>topic</title><link>https://trends.google.com/trending/</link>
          <ht:news_item><ht:news_item_title>title</ht:news_item_title><ht:news_item_url>https://example.org/news</ht:news_item_url></ht:news_item>
          <ht:news_item><ht:news_item_title>bad</ht:news_item_title><ht:news_item_url>javascript:bad</ht:news_item_url></ht:news_item>
          </item></rss>"""
        items=s.parse_trends_rss(xml)
        s.save("trends.json",dict(fetched_at=T,geos=dict(US=dict(items=items,ok=True))))
        s.build_editorial_feed()
        row=s.load_old('editorial-feed.json')['events'][0]
        self.assertEqual(row["use"],"find_original")
        self.assertIsNone(row["evidence"]["url"])
        self.assertEqual(len(row["coverage_refs"]),1)
        self.assertEqual(row['coverage_refs'][0]['url'],'https://example.org/news')
