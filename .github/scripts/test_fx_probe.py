"""Fixture-only tests, no HTTP, no write access to feed data."""
import unittest
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import fx_probe as f

NOW = 1800000000


def row(author="OpenAI", sid="123", seconds=1, **kwargs):
    return dict(dict(id=sid, type="status", provider="twitter",
                     created_timestamp=NOW - seconds,
                     author={"screen_name": author},
                     url=f"https://twitter.com/{author}/status/{sid}",
                     text="private test text", reposted_by=None, replying_to=None),
                **kwargs)


def run_with(data):
    return f.posts(dict(code=200, results=data), "OpenAI", NOW)


class FxTest(unittest.TestCase):
    def test_order_filter_dedupe(self):
        items = run_with([row(sid="5", seconds=300000), row(), row(), row(sid="6", seconds=-2)])
        self.assertEqual([v["id"] for v in items], ["123", "5"])
        self.assertEqual(items[0]["url"], "https://x.com/OpenAI/status/123")

    def test_wrong_author_or_host(self):
        self.assertFalse(run_with([row("other"), row(url="https://x.com.fake/openai/status/123"),
                                   row(url="https://x.com/openai/status/7"), row(type="tombstone"),
                                   row(url="https://x.com/search?q=OpenAI"), row(provider="other")]))

    def test_skip_reply_repost_and_protected(self):
        self.assertFalse(run_with([row(reposted_by={"screen_name":"OpenAI"}), row(replying_to="foo"),
                                   row(author="other"), dict(row(),author=dict(screen_name="OpenAI",protected=True))]))

    def test_one_shot_and_feed_isolation(self):
        calls = []
        def unavailable(path):
            calls.append(path)
            return 403, {}
        with TemporaryDirectory() as directory:
            feed = Path(directory) / "editorial-feed.json"
            feed.write_text("unchanged")
            with patch.dict(os.environ, {"GITHUB_ACTIONS": "false"}):
                self.assertFalse(f.run_once(directory,unavailable))
            with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
                self.assertTrue(f.run_once(directory,unavailable))
                self.assertFalse(f.run_once(directory,unavailable))
            self.assertEqual(calls, ["profile/OpenAI/statuses?count=10"])
            self.assertEqual(feed.read_text(), "unchanged")
            report=json.loads((Path(directory)/"fx-probe.json").read_text())
            self.assertFalse(report["included_in_feed"])
            self.assertEqual(report["checks"][0]["timeline_http"],403)

    def test_article(self):
        self.assertEqual(run_with([row(article={"content":{"blocks":[{"text":"first"},{"text":"second"}]}})])[0]["text"],
                         "first\nsecond")

    def test_since(self):
        self.assertEqual(f.posts(dict(code=200,results=[row()]),"OpenAI",NOW,NOW-1),[])

    def test_rate_limit_or_access_denied_stops(self):
        for http in [401,403,429,503,0]:
            self.assertEqual(f.probe(lambda _: (http,{}),NOW)["checks"][1]["result"],"not_attempted_after_stop")
        self.assertFalse(f.probe(lambda _: (204,{}),NOW)["all_verified"])

    def test_http_ok_is_not_enough(self):
        for invalid in [{},dict(code=503),dict(code=200,results=None),None,"login"]:
            self.assertIsNone(f.posts(invalid,"OpenAI",NOW))

    def test_status_id_mismatch(self):
        def request(path):
            if path.startswith("status/"):
                return 200,dict(code=200,status=row(sid="4"))
            return 200,dict(code=200,results=[row()])
        self.assertEqual(f.probe(request,NOW)["checks"][0]["result"],"mismatch")

    def test_no_posts_or_credentials_in_report(self):
        replies=[]
        for name in f.TARGETS:
            replies.extend([dict(code=200,results=[row(name)]),dict(code=200,status=row(name))])
        out = f.probe(lambda path:(200,replies.pop(0)), NOW)
        self.assertTrue(out["all_verified"])
        self.assertEqual(len(out["checks"]),2)
        self.assertNotIn("private test text",json.dumps(out))
        self.assertNotIn("/status/",json.dumps(out))


if __name__ == "__main__":
    unittest.main()
