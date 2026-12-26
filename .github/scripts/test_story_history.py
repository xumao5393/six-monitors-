"""Offline replay of the multi-snapshot public archive."""
import copy
import unittest

from story_history import update


A = '2026-12-24T01:00:00Z'
B = '2026-12-25T01:00:00Z'
C = '2026-12-26T01:00:00Z'


def row(eid, title, at, source='quote:ai_first|OpenAI', **extra):
    obs = dict(valid=True, source=source, at=at, rank=3, heat=17)
    r = dict(event_id=eid, title=title, published_at=at, time_flags=[], use='read_source',
             history_refs=[], paths=['vertical'], evidence=dict(type='web_original',
             url='https://example.test/' + eid), observation=dict(current=obs))
    r.update(extra)
    return r


class StoryTest(unittest.TestCase):
    def test_cross_hour_topic_hints(self):
        archive = update([row('a', 'Karpathy joins Anthropic', A),
                          row('c', 'Anthropic news', A)], {}, A)
        b = row('b', '卡帕西和 Anthropic 再度合作', B)
        before = copy.deepcopy(b)
        h = update([b], archive, B)
        self.assertEqual(b['topic_hints'][0]['url'], 'https://example.test/a')
        self.assertEqual(len(b['topic_hints']), 1)
        self.assertEqual(before['history_refs'], b['history_refs'])
        self.assertEqual(h, update([b], h, B))
        self.assertEqual(len(b['topic_hints']), 1)
        self.assertEqual(h, update([before], h, B))

    def test_version_and_variant(self):
        archive = update([row('a','DeepSeek V4.1 Flash 1017 pricing', A),
                          row('b','DeepSeek V4.1 Flash 1214 发布', A),
                          row('c','DeepSeek V4.1 Pro 1214', A)], {}, A)
        r = row('d','DeepSeek V4.1 Flash 1214 降价', B)
        update([r], archive, B)
        self.assertEqual([h['url'] for h in r['topic_hints']], ['https://example.test/b'])

    def test_stale_future_too_old_bad_timestamp_or_undated(self):
        archive = update([row('a', 'Anthropic and Karpathy', A)], {}, A)
        for bad in [dict(time_flags=['clock_conflict']), dict(time_flags=['stale']),
                    dict(published_at=C), dict(published_at='bad'),
                    dict(observation=dict(current=dict(valid=True, source='quote:a', at=A)))]:
            r = row('b', '卡帕西 Anthropic', B, **bad)
            self.assertNotIn('b', update([r], archive, B)['stories'])
            self.assertNotIn('topic_hints', r)
        r = row('b', '卡帕西 Anthropic', B, published_at=None, time_flags=['missing_time'])
        update([r], archive, B)
        self.assertNotIn('topic_hints', r)
        self.assertFalse(update([], archive, '2027-01-29T01:00:00Z')['stories'])

    def test_same_url_headline_change_survives_gaps(self):
        old = update([row('a', 'old', A)], {}, A)
        old = update([], old, B)
        r = row('a', 'new', C, history_refs=[dict(kind='prior_source', title='verified')])
        update([r],old,C)
        self.assertEqual(r['history_refs'][1]['kind'], 'earlier_title')
        self.assertEqual(r['history_refs'][1]['date'], A)
        self.assertEqual(r['history_refs'][0]['title'], 'verified')
        self.assertNotIn('metric_history', r)
        switched = row('a', 'another', C, 'quote:ai_first|Another')
        update([switched],old,C)
        self.assertEqual(switched['history_refs'], [])

    def test_same_observation_is_immutable(self):
        r = row('a','OpenAI outage',A)
        old = update([r],{},A)
        same = row('a','changed',A)
        self.assertEqual(old,update([same], old,A))
        self.assertEqual(same['history_refs'], [])

    def test_price_fallback_and_exchange(self):
        def price(t, val):
            return row('a', '渠道输入价（输入 $0.15→$'+val+'/M）', t,
                       'prices|OpenRouter', paths=['original'], published_at=None,
                       clue='渠道；输出 $0.6→$0.1/M，渠道价口径')
        first = price(A, '0.02')
        old = update([first], {}, A)
        same = price(B, '0.02')
        same['observation']['current']['heat'] = -235.6
        old = update([same], old, B)
        self.assertNotIn('metric_history',same)
        after = price(C, '0.013')
        after['price_per_m'] = {'input': .013, 'output': .21}
        now = update([after], old, C)
        self.assertEqual(after['metric_history']['changes'],
                         [dict(at=A,input_usd_per_m=.02,output_usd_per_m=.1),
                          dict(at=C,input_usd_per_m=.013,output_usd_per_m=.21)])
        self.assertEqual(now, update([after], now, C))
        self.assertIsNone(now['stories']['a']['published_at'])
        self.assertEqual(after['history_refs'],[])

    def test_ranks_need_matching_sources(self):
        a = row('a','unknown date', A,'hot:weibo|微博', paths=['traffic'],
                published_at=None, use='find_original', evidence=dict(url=None))
        b = copy.deepcopy(a)
        old = update([a],{},A)
        b['observation']['current'].update(rank=1,at=B)
        new = update([b],old,B)
        self.assertEqual([x['rank'] for x in b['metric_history']['changes']],[3,1])
        b['observation']['current'].update(rank=4,at=C,source='hot:baidu|百度')
        update([b],new,C)
        self.assertNotIn('metric_history',b)

    def test_cap_and_original_refs_have_priority(self):
        rows = [row(str(i), 'Qwen4 development', A) for i in range(1205)]
        h = update(rows,{},A)
        self.assertLessEqual(len(h['stories']),1200)
        b = row('test','Qwen4 news',B,topic_hints=[dict(url='https://one.test/'),
                                                   dict(url='https://two.test/')])
        update([b],h,B)
        self.assertEqual(len(b['topic_hints']),2)
        self.assertNotIn('origin', b['topic_hints'][1])
