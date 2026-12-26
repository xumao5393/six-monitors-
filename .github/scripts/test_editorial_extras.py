"""Synthetic fixtures, no network or production writes."""
import unittest
from tempfile import TemporaryDirectory
import json
from pathlib import Path
from unittest.mock import patch

import snapshot as s


class MoreTests(unittest.TestCase):
    def test_search_or_profile(self):
        for url in ["https://www.douyin.com/search/123", "https://m.baidu.com/s?word=phone",
                    "https://news.google.com/rss/articles/story", "https://x.com/OpenAI",
                    "https://x.com/search?q=case", "https://s.weibo.com/weibo?q=case",
                    "javascript:alert(1)", "https://x.com/author/status/1extra"]:
            self.assertTrue(s._ef_is_search_link(url),url)
        self.assertFalse(s._ef_is_search_link("https://x.com/OpenAI/status/123"))
        self.assertFalse(s._ef_is_search_link("https://www.infoq.cn/article/XYZ"))
        self.assertFalse(s._ef_x_status("https://x.com.example.com/OpenAI/status/123"))

    def test_same_news_and_unrelated(self):
        def pub(host, change="", date="2026-12-25"):
            return dict(title="同一版产品在本月发布四项更新并调整了应用开放时间"+change,
                lanes=["quote:sample"],published_at=date + "T08:00:00Z",time_flags=[],
                evidence={"type":"web_original","url":"https://"+host+"/item"},
                platforms=[host],paths=["vertical"])
        merged=s._ef_group_reprints([pub("a.test"),pub("b.test"),pub("c.test","2"),
                          pub("d.test",date="2026-12-26")])
        self.assertEqual(len(merged),3)
        self.assertEqual(merged[0]["platform_count"],2)
        self.assertEqual(merged[0]["independent_sources"],1)
        self.assertEqual(merged[0]["related_reports"][0]["url"], "https://b.test/item")

    def test_history_is_exact_match(self):
        url = next(iter(s._EF_EARLIER))
        item = dict(evidence={"url":url+"/?utm_source=s"},published_at="2026-12-02T10:00:00Z")
        self.assertEqual(len(s._ef_refs(item, {})),1)
        item["evidence"]["url"] = url + "-unrelated"
        self.assertFalse(s._ef_refs(item, {}))

    def test_rolling_window_including_local_midnight(self):
        def compare(first, second):
            events = [dict(title="同一版产品在本月发布四项更新并调整了应用开放时间",
                           lanes=["quote:sample"],published_at=t,time_flags=[],
                           evidence={"type":"web_original","url":"https://"+host+"/item"},
                           platforms=[host],paths=["vertical"])
                      for t,host in [(first,"a.test"),(second,"b.test")]]
            return len(s._ef_group_reprints(events))
        self.assertEqual(compare("2026-12-24T23:59:00Z","2026-12-25T00:01:00Z"),1)
        self.assertEqual(compare("2026-12-25T15:59:00Z","2026-12-25T16:01:00Z"),1)
        self.assertEqual(compare("2026-12-25T07:33:54Z","2026-12-25T16:46:57Z"),1)
        self.assertEqual(compare("2026-12-25T07:33:54Z","2026-12-26T07:33:54Z"),2)

    def test_x_stats(self):
        src = [{"items":[{"url":url} for url in [
              "https://mobile.x.com/test/status/123", "https://twitter.com/i/web/status/1",
              "https://x.com/test/status/1extra", "https://x.com/test/"]]}]
        self.assertEqual(s._qs_stats(src)["x_direct_link_count"],2)

    def test_discovery_url_is_separate(self):
        for bad in ("javascript:alert(1)", "https://bad:pw@x.com/", "ftp://a.com",
                    "https://a.com:invalid/", "https://bad host/", "https://[broken/"):
            self.assertIsNone(s._ef_discovery_url(bad))
        url = "https://www.douyin.com/search/a"
        with TemporaryDirectory() as tmp, patch.object(s,"DATA",tmp):
            src = {"lanes":{"douyin":{"items":[{"title":"测试搜索","link":url}]}}}
            Path(tmp,"x-trends.json").write_text(json.dumps(src),encoding="utf-8")
            s.build_editorial_feed()
            row=s.load_old("editorial-feed.json")["events"][0]
            self.assertEqual(row["independent_sources"],0)
            self.assertIsNone(row["evidence"]["url"])
            self.assertEqual(row["evidence"]["discovery_url"],url)

if __name__=="__main__":
    unittest.main()
