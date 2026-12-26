import json
import tempfile
import unittest
from pathlib import Path

from pipeline_health import INPUTS, report

NOW = "2026-12-26T01:47:12Z"
OLD = "2026-12-25T23:47:11Z"
URL = "https://x.com/test/status/123"


class PipelineHealthTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.event = {"title": "sample", "use": "read_source", "published_at": NOW,
                      "paths": ["vertical"], "evidence": {"url": URL,
                      "read_status": "excerpt_only", "media": [{"url": URL}]}}
        self.feed = {"generated_at": NOW, "events": [self.event]}
        self.save("editorial-feed", self.feed)
        self.source = {"group": "ai_first", "status": "ok", "last_success_at": NOW,
                       "items": [{"url": URL, "published": "Fri, 25 Dec 2026 15:31:02 GMT"}]}
        for name, key in INPUTS.items():
            value = [{"id": "one"}]
            if name in ("hot", "x-trends", "trends"):
                value = {"one": {"ok": True, "items": [{"title": "sample"}], "updated_at": NOW}}
            if name == "quote-sources":
                value = [self.source, dict(self.source, group="media_caution")]
            self.save(name, {"ok": True, "fetched_at": NOW, key: value})

    def save(self, name, value):
        (self.root / (name + ".json")).write_text(json.dumps(value), encoding="utf-8")

    def check(self, **builders):
        return report(self.root, NOW, builders)

    def test_good_and_nonmedia(self):
        r = self.check(build_editorial_feed="ok")
        self.assertEqual(r["status"], "ok")
        for key in ("events", "read_source", "quote_active", "quote_x_status", "hot_active",
                    "x_trends_active", "x_status", "excerpts", "with_media"):
            self.assertEqual(r["counts"][key], 1, key)
        self.assertEqual(r["counts"]["quote_no_publication_7d"], 0)

    def test_only_core_failures_block(self):
        self.assertEqual(self.check(build_editorial_feed="FAILED")["status"], "failed")
        self.assertEqual(self.check(build_oss="FAILED")["status"], "degraded")
        for timestamp in (OLD, "bad", "2026-12-27T00:00:00Z", None):
            self.save("editorial-feed", dict(self.feed, generated_at=timestamp))
            self.assertEqual(self.check()["status"], "failed")
        self.save("editorial-feed", dict(self.feed, generated_at="2026-12-25T23:47:12Z"))
        self.assertEqual(self.check()["status"], "ok")
        for rows in ([], [{}], ["bad"], None):
            self.save("editorial-feed", dict(self.feed, events=rows))
            self.assertIn("feed_empty", self.check()["errors"])

    def test_live_and_supplement_warnings(self):
        self.save("post-index", dict(ok=True,checked_at=NOW, live=dict(state="ok",latest_at=OLD),
                  stats=dict(supplement_failures=["signal"],within_15m=0,authors_within_1h=1),
                  coverage=dict(handles=["a","b"],roster_verified=1)))
        result = self.check()
        self.assertIn("x_supplements_partial", result["warnings"])
        self.assertIn("x_no_recent_live_match", result["warnings"])
        self.assertEqual(result["counts"]["x_authors"],2)
        self.assertEqual(result["counts"]["x_roster_verified"],1)
        self.assertEqual(result["counts"]["x_authors_within_1h"],1)
        self.assertEqual(result["errors"],[])

    def test_cached_items_and_untrusted_content(self):
        self.save("quote-sources", {"fetched_at": NOW, "ok": True,
                  "sources": [dict(self.source, last_success_at=OLD)]})
        self.save("hot", {"ok": True, "fetched_at": OLD, "checked_at": NOW,
                          "platforms": {"a": {"ok": True, "items": [1]}}})
        (self.root / "x-trends.json").write_text("invalid", encoding="utf-8")
        r = self.check(**{"::error::SECRET": "FAILED"})
        self.assertEqual(r["status"], "degraded")
        self.assertNotIn("SECRET", json.dumps(r))
        for key in ("hot_active", "x_trends_active", "quote_active"):
            self.assertEqual(r["counts"][key], 0)

    def test_search_is_not_a_post_and_warning_keys_are_fixed(self):
        self.event["evidence"] = {"url": "https://x.com/search?q=foo", "media": "bad"}
        self.save("editorial-feed", self.feed)
        self.save("pipeline-health", {"counts": {"events": 20, "SECRET": 80, "read_source": "bad"}})
        r = self.check()
        self.assertEqual(r["status"], "degraded")
        self.assertEqual(r["drops"], {"events": {"before": 20, "after": 1}})
        self.assertNotIn("SECRET", json.dumps(r))
        for code in ("no_x_status", "no_excerpts", "no_media", "drop_events"):
            self.assertIn(code, r["warnings"])
