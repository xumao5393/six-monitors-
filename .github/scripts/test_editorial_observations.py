"""Offline regression checks. Run python3 .github/scripts/test_editorial_observations.py."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import snapshot as s


T0 = "2026-12-25T09:17:00Z"
T1 = "2026-12-25T10:17:00Z"
T2 = "2026-12-25T11:17:00Z"
T3 = "2026-12-25T12:17:00Z"
URL = "https://example.org/news/1"


class EditorialTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        p = patch.object(s, "DATA", temp.name)
        p.start()
        self.addCleanup(p.stop)

    def feed(self, generated=T3):
        with patch.object(s, "FETCHED_AT", generated), contextlib.redirect_stdout(io.StringIO()):
            s.build_editorial_feed()
        return s.load_old("editorial-feed.json")["events"]

    def put(self, name, **d):
        Path(s.DATA, name + ".json").write_text(json.dumps(d), encoding="utf-8")

    def one(self, stamp, heat=10, ok=True, lane="hn", clock=T2, **extra):
        item = dict(title="News", link=URL, heat=heat, **extra)
        self.put("x-trends", fetched_at=clock, lanes={
            lane: dict(updated_at=stamp, ok=ok, items=[item])})
        return self.feed()[0]

    def test_rebuild_is_not_an_observation(self):
        first = self.one(T0)
        for event in (first, self.one(T0, clock=T3), self.feed()[0]):
            self.assertEqual(event["observation"]["current"]["at"], T0)
            self.assertIsNone(event["observation"]["change"])

    def test_fresh_points_only(self):
        self.one(T0)
        event = self.one(T1, 34)
        self.assertEqual(event["observation"]["change"], dict(
            rank_delta=0, heat_delta=24, from_at=T0, to_at=T1))
        self.assertIsNone(self.feed()[0]["observation"]["change"])

    def test_failed_source_does_not_advance_baseline(self):
        self.one(T0)
        failed = self.one(T1, 20, ok=False)
        self.assertIn("stale", failed["time_flags"])
        self.assertEqual(failed["observation"]["current"]["at"], T0)
        self.assertIsNone(failed["observation"]["change"])
        self.assertEqual(self.one(T2, 32)["observation"]["change"]["heat_delta"], 22)

    def test_older_source_and_new_lane_not_compared(self):
        self.one(T1)
        rolled = self.one(T0)
        self.assertIsNone(rolled["observation"]["change"])
        self.assertEqual(rolled["observation"]["current"]["at"], T1)
        self.assertIsNone(self.one(T2, lane="bili")["observation"]["change"])

    def test_legacy_feed_cannot_be_a_false_baseline(self):
        legacy = self.one(T0)
        legacy["observation"]["current"] = dict(rank=10, heat=17, at=T1)
        self.put("editorial-feed", events=[legacy])
        self.assertIsNone(self.one(T2)["observation"]["change"])

    def test_cached_rss_item(self):
        self.put("quote-sources", fetched_at=T2, sources=[
            dict(name="Example", group="ai_first", status="ok", last_success_at=T2,
                 items=[dict(title="Cached", url=URL, last_seen_at=T0)])])
        event = self.feed()[0]
        self.assertIn("stale", event["time_flags"])
        self.assertEqual(event["observation"]["current"]["at"], T0)

    def test_skipped_part_inside_successful_lane(self):
        event = self.one(T2, carried_at=T0)
        self.assertIn("stale", event["time_flags"])
        self.assertEqual(event["observation"]["current"]["at"], T0)

    def test_no_measurement_without_timestamp(self):
        self.put("hot", platforms={"weibo": dict(ok=True, items=[dict(title="News")])})
        event = self.feed()[0]
        self.assertIsNone(event["observation"]["current"]["at"])
        self.assertIn("stale", event["time_flags"])

    def test_openrouter_is_a_channel_even_if_only_other_source_failed(self):
        def prices(ok, at):
            self.put("prices", ok=False, fetched_at=at,
                     sources={"openrouter": {"ok": ok}},
                     openrouter_models=[dict(id="llm/test")],
                     history={d: {"llm/test": dict(prompt_per_m=n, completion_per_m=3)}
                              for d, n in [("2026-12-24", 2), ("2026-12-25", 1)]})
            return self.feed()[0]
        first = prices(True, T0)
        self.assertEqual(first["evidence"]["grade"], "channel")
        self.assertIn("OpenRouter", first["title"])
        self.assertEqual(first["observation"]["current"]["at"], T0)
        failed = prices(False, T2)
        self.assertIn("stale", failed["time_flags"])
        self.assertIsNone(failed["observation"]["change"])


if __name__ == "__main__":
    unittest.main()
