"""Offline tests. Do not make live requests as part of unit tests."""
import socket
import time
import unittest
from unittest.mock import patch

import page_signals as pages


NOW = '2026-12-26T01:00:00Z'
URL = 'https://openai.com/index/example'


def row(uid='foo', url=URL, **extra):
    return dict(event_id=uid, use='read_source', paths=['vertical'],
                evidence=dict(url=url, type='web_original', read_status='title_only'), **extra)


class PageSignals(unittest.TestCase):
    def test_fragment(self):
        data = pages.extract('这次实验在 90 秒内完成，覆盖了 42 个省份和地区。', URL)
        self.assertEqual(data['numbers'], ['90', '42'])
        self.assertLessEqual(len(data['excerpt']), 72)
        self.assertFalse(pages.extract(None, URL))

    def test_article(self):
        data = pages.extract("""
        <meta property="og:image" content="/share.png">
        <nav><p>Not part of the real article.</p></nav>
        <article><h2>Details</h2>
        <p>An introduction to this report.</p>
        <p>Only <b>29%</b> checked, remaining cases not established.</p>
        <script>broken and secret</script><img src="/logo.png">
        <img width="1" src="/x.png"><img data-src="/real.jpg">
        <video poster="/poster.jpg"><source src="/demo.mp4"></video>
        <a href="https://x.com/hi/status/123456?s=23">Source</a>
        <a href="https://x.com/onlyuser">Contact</a>
        <a href="https://x.com.evil.org/u/status/123456">Fake</a></article>
        <p>Unrelated 90% report.</p>
        """, URL)
        self.assertEqual(data['numbers'], ['29%'])
        self.assertEqual(data['headings'], ['Details'])
        self.assertEqual(data['x_leads'], ['https://x.com/hi/status/123456'])
        self.assertEqual({obj['url'].rsplit('/', 1)[-1] for obj in data['media']},
                         {'demo.mp4', 'real.jpg', 'share.png', 'poster.jpg'})
        self.assertEqual(data['media'][-1]['kind'], 'preview')
        self.assertTrue(all(item['rights'] == 'unverified' for item in data['media']))

    def test_privacy(self):
        self.assertFalse(pages.extract("""
        <p>My email is an-example@example.org.</p>
        <img src="data:image/png,abc">
        <img src="https://cdn.example.org/page.jpg?token=private">
        <img src="https://127.0.0.1/secret"><img src="https://user@openai.com/key">
        <img src="https://[bad.url"><img src="//localhost/secret">
        """, URL))

    def test_untrusted_target(self):
        with patch.object(pages, '_Publisher') as client:
            for url in ('https://openai.com.invalid/blog', 'http://openai.com/a',
                        'https://127.0.0.1', 'https://openai.com:81/blog',
                        'https://user@openai.com/a', 'https://openai.com/a?token=test'):
                self.assertIsNone(pages._fetch(url, time.monotonic() + 5))
            client.assert_not_called()

    def test_private_address(self):
        with patch.object(socket, 'getaddrinfo', return_value=[
                (socket.AF_INET, None, None, None, ('127.0.0.1', 443))]), patch.object(socket, 'socket') as sock:
            with self.assertRaises(OSError):
                pages._Publisher('openai.com').connect()
            sock.assert_not_called()

    def test_redirect(self):
        with patch.object(pages, '_Publisher') as client:
            response = client.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            response.getheader.return_value = 'https://outside.invalid/'
            self.assertIsNone(pages._fetch(URL, time.monotonic() + 5))
            self.assertEqual(client.call_count, 1)

    def test_expiry(self):
        sample = {'excerpt': 'Science at the edge.'}
        with patch.object(pages, '_fetch', return_value=sample) as get:
            first = pages.enrich([row()], {}, NOW)
            self.assertEqual(first['foo']['excerpt_origin'], 'page')
            self.assertEqual(pages.enrich([row()], first, NOW), first)
            self.assertEqual(get.call_count, 1)
            get.side_effect = OSError()
            after = pages.enrich([row()], first, '2026-12-26T16:00:00Z')
            self.assertEqual(after['foo']['status'], 'stale')
            self.assertEqual(after['foo']['fetched_at'], NOW)
            self.assertEqual(pages.enrich([row()], after, '2026-12-29T16:00:00Z')['foo']['status'], 'failed')
            self.assertNotIn('excerpt', pages.enrich([row(url=URL+'2')], first, NOW)['foo'])

    def test_rss_fallback(self):
        entry = row(rss_signals={'excerpt': 'Public data from the RSS entry.'})
        with patch.object(pages, '_fetch', return_value=None) as get:
            sample = pages.enrich([entry], {}, NOW, online=False)
            get.assert_not_called()
            self.assertEqual(sample['foo']['excerpt_origin'], 'rss')
            self.assertEqual(pages.enrich([entry], {}, NOW)['foo']['page_status'], 'failed')

    def test_scope(self):
        items = [row(str(n), URL + str(n)) for n in range(10)]
        items.extend([row('x', 'https://x.com/u/status/123456'), dict(row(), use='reference_only'),
                      dict(row(), paths=['traffic']), row('local', 'https://localhost')])
        with patch.object(pages, '_fetch', return_value={}) as get:
            self.assertEqual(set(pages.enrich(items, {}, NOW)), {'0', '1', '2'})
            self.assertEqual(get.call_count, 3)

    def test_truncated_price(self):
        self.assertEqual(pages._short("amount 123.45", 9), "amount")
        self.assertEqual(pages._short("amount 1.25", 30), "amount 1.25")

    def test_page_response(self):
        with patch.object(pages, '_Publisher') as client:
            response = client.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.headers.get_content_type.return_value = 'text/html'
            response.read1.side_effect = [b'<p>A fresh announcement about prices: 40% off.</p>', b'']
            self.assertEqual(pages._fetch(URL, time.monotonic()+4)['numbers'], ['40%'])
            request = client.return_value.request.call_args
            self.assertEqual(request.args, ('GET', '/index/example'))
            self.assertEqual(set(request.kwargs['headers']), {'User-Agent', 'Accept'})

    def test_no_cache_lease_extension(self):
        with patch.object(pages, '_fetch', return_value={'excerpt': 'Public data from original.'}):
            first = pages.enrich([row()], {}, NOW)
        with patch.object(pages, '_fetch', return_value={'media': [{'type': 'image'}]}):
            second = pages.enrich([row(rss_signals={'excerpt': 'New public RSS text.'})], first, '2026-12-26T14:00:00Z')
            self.assertEqual(second['foo']['excerpt_origin'], 'rss')
            self.assertEqual(second['foo']['origin'], 'page')

    def test_rss_time_is_observation_not_generation(self):
        entry = row(rss_signals={'excerpt': 'Text from original RSS.'},
                    observation={'current': {'at': NOW, 'valid': True}})
        later = '2026-12-26T04:00:00Z'
        with patch.object(pages, '_fetch', return_value=None):
            for online in (True, False):
                item = pages.enrich([entry], {}, later, online)['foo']
                self.assertEqual(item['fetched_at'], NOW)
                self.assertEqual(item['checked_at'], later)
        no_clock = row(rss_signals=entry['rss_signals'])
        self.assertIsNone(pages.enrich([no_clock], {}, later, False)['foo']['fetched_at'])

    def test_page_failure_cooldown_allows_new_rss(self):
        with patch.object(pages, '_fetch', return_value=None) as get:
            first = pages.enrich([row()], {}, NOW)
            for minute in ('15', '30'):
                at = '2026-12-26T01:' + minute + ':00Z'
                entry = row(rss_signals={'excerpt': 'New RSS update ' + minute}, rss_fetched_at=at)
                first = pages.enrich([entry], first, at)
                item = first['foo']
                self.assertEqual(item['fetched_at'], at)
                self.assertEqual(item['excerpt'], 'New RSS update ' + minute)
                self.assertEqual(item['page_checked_at'], NOW)
                self.assertEqual(item['page_status'], 'failed')
                self.assertEqual(item['origin'], 'rss')
        self.assertEqual(get.call_count, 1)

    def test_media_query_preserves_resource_selectors(self):
        text = """<img src="/chart.png?size=600&amp;utm_source=feed&amp;v=a%2Bb&amp;v=2&amp;fbclid=secret#fragment">
                  <img src="/other.jpg?%74oken=test"><img src="/sign?X-Amz-Signature=private">"""
        data = pages.extract(text, URL)
        self.assertEqual([m['url'] for m in data['media']], ['https://openai.com/chart.png?size=600&v=a%2Bb&v=2'])
        self.assertEqual(pages._combine(None, data)['media'], pages._combine(data, None)['media'])
        self.assertEqual(pages._combine({'excerpt': 'Page content'}, data)['media_origin'], 'rss')

    def test_page_chrome(self):
        for fragment in ('25th December 2026', 'December 25, 2026 · Ian Clarke',
                         'There was an error while loading. Please reload this page.',
                         '新智元深度报道出口——大模型、芯片、具身智能、智能体,每日更新。',
                         '<h2>Repository navigation</h2><h3>Sorry, something went wrong.</h3>'):
            self.assertFalse(pages.extract(fragment, URL), fragment)
        bad = ('qrcode_QbitAI_1.jpg', 'pc-search.png', 'triangle_down.png', 'menu.png', 'search.png')
        doc = ''.join('<img src="/' + asset + '">' for asset in bad)
        doc += '<img alt="二维码" src="/hidden.jpg"><img src="/real.png">'
        self.assertEqual([m['url'] for m in pages.extract(doc, URL)['media']], ['https://openai.com/real.png'])

    def test_related_articles(self):
        article = '<article><p>The actual article body.</p>'
        for marker in ('</article><article>', '<h2>相关阅读</h2>', '<h3>Recent articles</h3>'):
            doc = article + marker + '<p>Another article about 50%.</p><img src="/other.jpg"></article>'
            self.assertEqual(pages.extract(doc, URL), {'excerpt': 'The actual article body.'})

    def test_cache_upgrade_and_duplicate_ad(self):
        prior = {'foo': dict(source_url=URL, page_checked_at=NOW, page_status='ok', excerpt='Old copy.')}
        with patch.object(pages, '_fetch', return_value={'excerpt': 'Uh oh!'}):
            data = pages.enrich([row(rss_signals={'excerpt': 'Feed text from this item.'})], prior, NOW)
            self.assertEqual(data['foo']['excerpt_origin'], 'rss')
        rss = pages.extract('<img src="/ad-common.jpg"><img src="/repeated.jpg">', URL)
        data = pages.enrich([row(rss_signals=rss), row('two', URL+'2', rss_signals=rss),
                             row('three', 'https://github.com/demo/release', rss_signals=rss)], {}, NOW, False)
        self.assertNotIn('media', data['foo'])
        self.assertEqual(data['two']['status'], 'empty')
        self.assertEqual(len(data['three']['media']), 1)

    def test_cached_ui_images_and_cdn_copies(self):
        urls = ["https://www.latepost.com/images/list_dujia.png",
                "https://www.latepost.com/images/user-default.png",
                "https://s0.wp.com/_si/?t=site",
                "https://storage.ghost.io/p/content/images/size/w600/format/webp/2026/12/hero.jpg",
                "https://storage.ghost.io/p/content/images/2026/12/hero.jpg"]
        old = dict(source_url=URL, index_revision=2, page_status='ok', page_checked_at=NOW,
                   media=[dict(url=url) for url in urls], status='ok')
        out = pages.enrich([row()], {'foo': old}, NOW, online=False)
        self.assertEqual([m['url'] for m in out['foo']['media']], [urls[3]])
        self.assertEqual(len(old['media']), 5)
