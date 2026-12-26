"""Regression tests for a source -> feed migration and context boundaries."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import snapshot as s


T = "2026-12-26T01:00:00Z"
EARLIER = "2026-12-25T01:00:00Z"
URL = "https://example.org/story"


def source(name, title, link, pub=T, observed=T, first=T, **extra):
    return dict(name=name, group="industry_data_cn", status="ok", last_success_at=observed,
                items=[dict(url=link, title=title, published=pub,
                            last_seen_at=observed, first_seen_at=first, **extra)])


class ContextTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(s, "DATA", tmp.name))
        self.enterContext(patch.object(s, "FETCHED_AT", T))
        self.enterContext(redirect_stdout(io.StringIO()))

    def put(self, file, **obj):
        Path(s.DATA, file + ".json").write_text(json.dumps(obj), encoding="utf-8")

    def build(self, *sources):
        self.put("quote-sources", fetched_at=T, sources=sources)
        s.build_editorial_feed()
        return s.load_old("editorial-feed.json")["events"]

    def test_clock_conflict_does_not_disappear(self):
        row = source("Example","Old title",URL,first=EARLIER)
        merged = s._qs_merge_items(row["items"], row["items"], T)
        self.assertTrue(merged[0]["time_anomaly"])
        result = self.build(row)[0]
        self.assertIn("clock_conflict", result["time_flags"])
        self.assertEqual(result["use"], "reference_only")

    def test_publication_clock_and_age(self):
        def age(pub):
            return self.build(source("Example","Test",URL,pub=pub))[0]["publication_age"]
        self.assertEqual(age("2026-12-26T01:01:00Z"), "unreliable")
        self.assertEqual(age("2026-12-26T00:00:00Z"), "within_1h")
        self.assertEqual(age(EARLIER), "within_24h")
        self.assertEqual(age("2026-12-19T01:00:00Z"), "within_7d")
        self.assertEqual(age("2026-12-19T00:59:59Z"), "old")
        self.assertEqual(age(None), "undated")

    def test_migrate_and_dedupe(self):
        link = "https://m.baidu.com/s?word=example"
        self.put("editorial-feed", events=[
            dict(event_id="old", title="topic", first_seen_at=EARLIER,
                 platforms=["百度"], evidence=dict(url=link)),
            dict(event_id="newer", title="topic", first_seen_at=T,
                 platforms=["百度"], evidence=dict(url=None))])
        self.put("hot", fetched_at=T, platforms={"baidu":dict(ok=True,items=[dict(title="topic")])})
        self.put("x-trends", fetched_at=T, lanes={"baidu":dict(ok=True,items=[dict(title="topic",link=link)])})
        result = self.build()[0]
        self.assertEqual(result["previous_ids"],["newer"])
        self.assertEqual(result["event_id"],"old")
        self.assertEqual(result["first_seen_at"],EARLIER)
        self.assertEqual(result["use"],"find_original")
        self.assertEqual(self.build()[0]["previous_ids"],["newer"])

    def test_status_aliases_collapse_without_claiming_authorship(self):
        rows = self.build(*[source(name, "Label", link) for name,link in [
            ("A","https://twitter.com/Example/status/123?s=20"),
            ("B","https://x.com/i/web/status/123"),("C","https://x.com/Example/status/123")]])
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["independent_sources"],1)
        self.assertEqual(rows[0]["evidence"]["read_status"],"title_only")
        self.assertIsNone(rows[0]["evidence"]["repost_url"])

    def test_no_short_links_or_unsafe_urls(self):
        for link in ("https://t.co/short", "https://news.google.com./articles/example",
                     "https://www.google.com/url?q=y", "https://x.com/user/status/0",
                     "https://x.com/user/status/123/photo/1", "https://t.cn/short"):
            self.assertTrue(s._ef_is_search_link(link))

    def test_historical_titles_require_successful_observations(self):
        self.build(source("Example","First",URL,observed=EARLIER))
        updated = self.build(source("Example","Second",URL))[0]
        self.assertEqual(updated["history_refs"][0]["title"],"First")
        same = self.build(source("Example","Third",URL))[0]
        self.assertEqual(same["history_refs"],updated["history_refs"])

    def test_bad_clock_is_secondary_only(self):
        title = "An unusually long shared headline for our test"
        clean = source("Clean", title, URL)
        bad = source("Other", title, "https://other.org/b", first="2026-12-25T20:00:00Z")
        rows = self.build(bad,clean)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["platforms"][0],"Clean")
        self.assertIn("clock_conflict",rows[0]["related_reports"][0]["time_flags"])
        self.assertNotIn("trend_signals",rows[0])

    def test_topic_does_not_merge_or_corroborate(self):
        rows = self.build(source("A","Karpathy and Anthropic",URL,pub=EARLIER),
                          source("B","卡帕西回应Anthropic消息","https://b.test/news"),
                          source("C","Anthropic update","https://c.test/news"))
        self.assertEqual(len(rows),3)
        hits = [row for row in rows if row.get("topic_hints")]
        self.assertEqual(len(hits),1)
        self.assertEqual(hits[0]["independent_sources"],1)
        self.assertEqual(hits[0]["topic_hints"][0]["url"],URL)
        self.assertEqual(hits[0]["history_refs"],[])

    def test_public_rss_analogue(self):
        report = "https://openai.com/index/surprising-agent-behavior-in-eim1"
        rows = self.build(source("A","A Sonnet for Another Machine",report,pub=EARLIER),
                          source("B","OpenAI 办婚礼","https://b.test/new"))
        self.assertEqual(rows[0]["topic_hints"][0]["url"],report)
        self.assertEqual(rows[1]["history_refs"][0]["date"],"2026-12-20")

    def test_trend_group_excludes_mirrors_and_stale(self):
        title = "这是一条有足够长度的示例热榜标题"
        lanes = {k: dict(ok=True, updated_at=(EARLIER if k=="bili" else T),
                         items=[dict(title=title)]) for k in ("weibo","human","baidu","bili")}
        self.put("x-trends",fetched_at=T,lanes=lanes)
        rows = self.build()
        groups = [row["trend_group"] for row in rows if row.get("trend_group")]
        self.assertEqual((len(rows),len(groups),len(set(groups))),(3,2,1))
        self.assertEqual(len(rows[0]["trend_signals"]),2)
        self.assertTrue(all(row["independent_sources"]==0 for row in rows))

    def test_media_and_pending_never_enter(self):
        media = source("Media","A",URL)
        media["group"]="media_caution"
        pending=source("Other","B",URL,article_verified=False)
        self.assertEqual(self.build(media,pending),[])

    def test_undated_trend_expires_even_without_failed_fetch(self):
        def rebuild(at):
            self.put("x-trends", fetched_at=T, lanes={"bili":dict(ok=True, updated_at=at,
                     items=[dict(title="Video with no date", link=URL)])})
            return self.build()[0]
        self.assertEqual(rebuild("2026-12-25T23:00:00Z")["use"], "read_source")
        with patch.object(s, "FETCHED_AT", "2026-12-26T01:00:01Z"):
            expired = rebuild("2026-12-25T23:00:00Z")
            self.assertIn("observation_expired", expired["time_flags"])
            self.assertEqual(expired["use"], "reference_only")
            self.assertIsNone(expired["observation"]["change"])
            self.assertEqual(rebuild(T)["use"], "read_source")

    def test_reappearing_report_keeps_source_discovery(self):
        title = "Long identical title about reappearing content"
        first = source("A", title, URL, pub=EARLIER, first=EARLIER)
        other = source("B", title, "https://b.test/news", pub=EARLIER, first=EARLIER)
        original = self.build(first,other)[0]
        self.assertEqual(self.build(other)[0]["first_seen_at"], EARLIER)
        returned = self.build(first,other)[0]
        self.assertEqual(returned["event_id"],original["event_id"])
        self.assertEqual(returned["first_seen_at"], EARLIER)

    def test_invalid_discovery_cannot_move_clock(self):
        result = self.build(source("A", "Example", URL, first="2026-12-27T01:00:00Z"))[0]
        self.assertEqual(result["first_seen_at"],T)

    def test_hard_cap(self):
        rows=self.build(*(source("test",str(i),URL+str(i)) for i in range(312)))
        self.assertEqual(len(rows),300)
        self.assertEqual(len(set(row["event_id"] for row in rows)),300)
