"""Offline fixtures for additional publishers."""
import json
import unittest
from unittest.mock import patch

import page_signals
import extra_sources as e
from snapshot import _qs_parse_feed, _qs_merge_items


NOW, NEXT = "2026-12-26T01:00:00Z", "2026-12-26T02:00:00Z"
SPECS = {spec.name: spec for spec in e.PUBLISHERS}
FEED = b"""<rss><channel><item><title>Article title</title>
<link>https://www.testingcatalog.com/story/</link>
<pubDate>Thu, 24 Dec 2026 20:12:11 GMT</pubDate></item>
<item><title>Duplicate</title><link>https://www.testingcatalog.com/story?utm_source=test</link></item>
<item><title>Third party</title><link>https://other.test/article</link></item>
</channel></rss>"""
ARTICLE = b"""<html><title>Headline of the article</title>
<meta property="article:published_time" content="2026-12-26T00:45:00Z"/>
<p>""" + b"some paragraphs of actual article content " * 7 + b"</p></html>"


class SourceTest(unittest.TestCase):
    def case(self, names, responses, sources=None, prior=None, stamp=NOW):
        calls = []
        def fetch(url, timeout):
            self.assertLessEqual(timeout, 5)
            calls.append(url)
            return responses.get(url, (503, b""))
        with patch.object(e, "PUBLISHERS", tuple(SPECS[n] for n in names)):
            rows = e.extend(sources or [], stamp, fetch, _qs_parse_feed,
                            prior or {}, _qs_merge_items)
        return rows, calls

    def test_cache_is_not_fresh(self):
        name = "AI News | TestingCatalog"
        url = SPECS[name].url
        seed = [dict(name=name, group=e.TOOLS, status="link_only", handle="testingcatalog"),
                dict(name="Keep", group="media_caution", status="ok")]
        fresh, _ = self.case([name], {url: (200, FEED)}, seed)
        self.assertEqual(fresh[0]["handle"], "testingcatalog")
        self.assertEqual(fresh[1], seed[1])
        self.assertEqual(fresh[0]["item_count"], 1)
        stale, _ = self.case([name], {url: (429, b"")}, seed, {"sources": fresh}, NEXT)
        self.assertEqual(stale[0]["fetch_error"], "http_429")
        self.assertEqual(stale[0]["status"], "stale")
        self.assertEqual(stale[0]["last_success_at"], NOW)
        self.assertEqual(stale[0]["items"], fresh[0]["items"])
        again, _ = self.case([name], {url: (200, FEED)}, seed, {"sources": stale}, NEXT)
        self.assertEqual(again[0]["items"][0]["first_seen_at"], NOW)
        self.assertEqual(again[0]["items"][0]["last_seen_at"], NEXT)
        self.assertNotIn("fetch_error", again[0])

    def test_article_verification_and_allowlist(self):
        spec = SPECS["Anthropic"]
        page = b'<a href="//other.test/news/news">Not a source</a><a href="/news/demo">News</a><a href="/news/fake">Fake</a><a href="/news/announcements">Category</a>'
        items, calls = self.case([spec.name], {
            spec.url: (200, page),
            spec.url + "/demo": (200, ARTICLE),
            spec.url + "/fake": (200, b'<link rel="canonical" href="/news">'+ARTICLE),
        })
        self.assertEqual(calls, [spec.url, spec.url+"/demo", spec.url+"/fake"])
        self.assertEqual(items[0]["item_count"], 1)
        self.assertEqual(items[0]["grade"], "vendor")
        self.assertTrue(items[0]["items"][0]["article_verified"])
        self.assertEqual(items[0]["items"][0]["published"], "2026-12-26T00:45:00Z")

    def test_unavailable_is_not_a_link(self):
        rows, calls = self.case(["Anthropic"], {SPECS["Anthropic"].url: (200, b"loading")})
        self.assertEqual(rows[0]["status"], "unavailable")
        self.assertFalse(rows[0]["items"])
        self.assertEqual(len(calls), 1)

    def test_release_feed_stable_only(self):
        spec = SPECS["OpenAI Codex"]
        feed = ("<feed>"+"".join('<entry><title>' + tag +
                '</title><link href="https://github.com/' + tag +
                '"/><updated>2026-12-26T00:00:00Z</updated></entry>' for tag in
                ["openai/codex/releases/tag/v1.0-alpha.5", "openai/codex/releases/tag/v1.0",
                 "unknown/codex/releases/tag/v2.0"]) + "</feed>").encode()
        rows, _ = self.case([spec.name], {spec.url:(200,feed)})
        self.assertEqual(rows[0]["item_count"], 1)
        self.assertEqual(rows[0]["items"][0]["published"], "")

    def test_engineering_research_paths(self):
        spec = SPECS["Anthropic Engineering"]
        page = b'<a href="/research/real-post">Article</a><a href="/research">Index</a><a href="/research/topics/all">Topic</a>'
        url = "https://www.anthropic.com/research/real-post"
        rows, calls = self.case([spec.name], {spec.url: (200, page), url: (200, ARTICLE)})
        self.assertEqual(calls, [spec.url, url])
        self.assertEqual(rows[0]["items"][0]["url"], url)

    def test_codex_alpha_fallback(self):
        spec = SPECS["OpenAI Codex"]
        feed = b'<feed><entry><title>alpha</title><link href="https://github.com/openai/codex/releases/tag/rust-v1.1.0-alpha.3"/></entry></feed>'
        stable = dict(draft=False, prerelease=False, tag_name="rust-v1.0.0", published_at=NOW,
                      html_url="https://github.com/openai/codex/releases/tag/rust-v1.0.0")
        def run(**changes):
            return self.case([spec.name], {spec.url:(200, feed), e.CODEX_LATEST:
                             (200, json.dumps(dict(stable, **changes)).encode())})
        rows, calls = run()
        self.assertEqual(calls, [spec.url, e.CODEX_LATEST])
        item = rows[0]["items"][0]
        self.assertEqual(item["url"], stable["html_url"])
        self.assertEqual(item["published"], NOW)
        for changes in (dict(html_url="https://other.test/x"), dict(prerelease=True),
                        dict(draft=True), dict(tag_name="rust-v0.2"), dict(published_at=None)):
            self.assertFalse(run(**changes)[0][0]["items"])
        for code in (401, 403, 429):
            rows, calls = self.case([spec.name], {spec.url: (code, b"")})
            self.assertEqual(calls, [spec.url])
            self.assertEqual(rows[0]["fetch_error"], "http_" + str(code))

    def test_access_challenge_stops(self):
        spec = SPECS["36氪"]
        rows, calls = self.case([spec.name], {spec.url: (200, "正在进行安全检测".encode())})
        self.assertEqual(calls, [spec.url])
        self.assertEqual(rows[0]["fetch_error"], "access_challenge")

    def test_research_sources_identity_and_dates(self):
        for name, path, shown, expected in [
            ("Dario Amodei", "/post/analysis", "November 2026", "2026-11"),
            ("Artificial Analysis", "/articles/evaluation", "December 24, 2026", "2026-12-24"),
        ]:
            spec = SPECS[name]
            target = e.urljoin(spec.url, path)
            fake = f'<a href="https://example.org{path}">Wrong host</a>'
            links = (fake + f'<a href="{path}">Actual</a>').encode()
            page = (f'<title>Published analysis</title><time>{shown}</time><h1>Headline</h1>'
                    + '<p>In this test the evaluation took 48 hours to complete.</p>' * 4
                    + '<img src="/fig1.jpg">').encode()
            seed = [dict(name=name, group=spec.group, handle="author", status="link_only")]
            with patch.object(page_signals, "HOSTS", {e.urlsplit(target).hostname}):
                rows, calls = self.case([name], {spec.url: (200, links), target: (200, page)}, seed)
            self.assertEqual(calls, [spec.url, target])
            self.assertEqual(rows[0]["handle"], "author")
            self.assertEqual(rows[0]["grade"], e.AUTHOR)
            item = rows[0]["items"][0]
            self.assertEqual(item["display_date"], expected)
            self.assertEqual(item["published"], "")
            self.assertEqual(item["rss_signals"]["media"][0]["url"], e.urljoin(target, "/fig1.jpg"))

    def test_luma_markdown(self):
        spec = SPECS["Luma AI"]
        url = spec.url + "/demo"
        index = f"---\ntitle: News\n---\n### [New product (launch)]({url})".encode()
        article = (f'---\ncanonical: "{url}"\n---\n# New product\n_By Luma team · December 22, 2026_\n'
                   + "This is a concrete explanation of the new product. " * 5).encode()
        rows, calls = self.case([spec.name], {spec.url:(200,index),url:(200,article)})
        self.assertEqual(calls, [spec.url,url])
        self.assertEqual(rows[0]["grade"], e.VENDOR)
        self.assertEqual(rows[0]["items"][0]["display_date"], "2026-12-22")
        self.assertIsNone(e._check_article(spec, url, article.replace(url.encode(),b"https://other.example")))

    def test_rolling_app_page_and_outage(self):
        spec = SPECS["Google Antigravity"]
        html = (b'<nav><h3>v9.9.9</h3></nav><h2>Antigravity App</h2>'
                b'<h3>v2.43.1</h3><span>Latest</span><time>December 24, 2026</time>'
                b'<h3>Change the menu</h3><p>A detailed explanation of the latest change in the settings panel.</p>'
                b'<h2>Antigravity CLI</h2><h3>v5.1.2</h3><time>December 25, 2026</time><h3>CLI update</h3>')
        with patch.object(page_signals, "HOSTS", {"antigravity.google"}):
            rows,calls = self.case([spec.name],{spec.url:(200,html)})
        self.assertEqual(calls,[spec.url])
        item = rows[0]["items"][0]
        self.assertEqual(item["release_version"], "v2.43.1")
        self.assertEqual(item["display_date"], "2026-12-24")
        self.assertIn("explanation", item["rss_signals"]["excerpt"])
        self.assertNotIn("CLI", str(item))
        stale,_ = self.case([spec.name], {spec.url:(200,html.replace(b"App", b"Mobile"))},
                            prior={"sources":rows}, stamp=NEXT)
        self.assertEqual(stale[0]["status"],"stale")
        self.assertEqual(stale[0]["items"][0]["last_seen_at"], NOW)

    def test_publisher_metadata_precision(self):
        spec = SPECS["Dario Amodei"]
        base = b'<title>Article title</title><h1>Article title</h1><p>On December 20, 2026 this took place.</p>'
        page = base + b"<p>More text</p>" * 20
        url = spec.url + "post/demo"
        item = e._check_article(spec, url, page)
        self.assertNotIn("display_date", item)
        stamp = b'<script type="application/ld+json">{"@type":"Article","datePublished":"2026-11-01T16:00:00+08:00"}</script>'
        self.assertEqual(e._check_article(spec, url, stamp+page)["published"], "2026-11-01T16:00:00+08:00")

    def test_budget(self):
        with patch.object(e, "TIME_BUDGET", 0):
            rows, calls = self.case(list(SPECS), {})
        self.assertEqual(calls, [])
        self.assertTrue(all(s["fetch_error"] == "budget" for s in rows))

    def test_existing_success_not_replaced(self):
        seed = [dict(name="Sam Altman", group=e.FIRST, status="ok")]
        rows, calls = self.case(["Sam Altman"], {}, seed)
        self.assertEqual(rows, seed)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
