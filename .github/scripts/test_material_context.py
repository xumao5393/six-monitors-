"""Local fixtures for evidence navigation and conservative matching."""
import copy
import unittest

import material_context as m

NOW = '2026-12-26T02:54:12Z'
BEFORE = '2026-12-26T01:47:12Z'
AFTER = '2026-12-26T02:41:48Z'


def article(title='Model', url='https://example.org/page'):
    return dict(title=title, evidence=dict(url=url), use='read_source', paths=['vertical'],
                event_id='new', observation=dict(current=dict(valid=True, at=NOW, source='quote:ai_first|Lab')),
                published_at=AFTER)


def older(title, url='https://example.org/old', published=BEFORE):
    return dict(title=title, url=url, vertical=True, published_at=published, observed_at=NOW)


def run(row, stories=None, items=None, others=None):
    m.annotate([row] + (others or []), dict(stories=stories or {}), items or {}, NOW)
    return row.get('context', {})


class Context(unittest.TestCase):
    def test_quote_and_report(self):
        s = dict(old=older('A Sonnet for Another Machine', m._REPORT))
        quoted = article('《A sonnet for another machine》是哪一篇')
        self.assertEqual(run(quoted, s)['related'][0]['match'], 'quoted_title')
        self.assertEqual(run(article('EIM-1 changes'), s)['related'][0]['match'], 'report_identifier')
        self.assertFalse(run(article('EIM-11 changes'), s))
        self.assertTrue(run(article('OpenAI agent wedding'), s)['related'][0]['weak'])
        self.assertFalse(run(article('OpenAI new program'), s))
        self.assertFalse(run(article('OpenAI agent wedding', m._REPORT), s))

    def test_narrow_and_older(self):
        s = dict(old=older('Anthropic’s guardrails against open science'))
        x = article('Anthropic 开放研究限制')
        self.assertTrue(run(x, s)['related'][0]['weak'])
        for title in ('Anthropic hires a new employee', 'OpenAI open research'):
            self.assertFalse(run(article(title), s))
        for bad in (NOW, AFTER, None, '2025-01-01T00:00:00Z'):
            s['old']['published_at'] = bad
            self.assertFalse(run(x, s))
        s['old']['published_at'] = BEFORE
        s['old']['url'] = 'https://somehost@other.example/a'
        self.assertFalse(run(x, s))

    def test_exact_variant(self):
        base = 'DeepSeek V4.1 Flash '
        ref = 'https://github.com/example/DeepSeek-V4.1-Flash-1214'
        s = dict(old=older(base+'1214', ref, None))
        self.assertFalse(run(article(base+'1017'), s))
        match = run(article(base+'1214'), s)['related'][0]
        self.assertEqual(match['match'], 'model_reference')
        self.assertNotIn('published_at', match)
        self.assertEqual(match['observed_at'], NOW)

    def test_release(self):
        base = 'https://github.com/lab/agent/releases/tag/v'
        s = {tag:older(tag, base+tag, None) for tag in ['1.0.8','1.0.9','1.0.11','1.0.10-beta1']}
        s['other'] = older('1.0.10', base.replace('lab','another')+'1.0.10', None)
        rel = run(article('Release', base+'1.0.10'), s)['related']
        self.assertEqual([r['title'] for r in rel], ['1.0.9'])
        self.assertEqual(rel[0]['match'], 'lower_version_in_archive')
        self.assertNotIn('published_at', rel[0])

    def test_source_locator(self):
        x = article()
        media = [dict(kind=k,type='image',url='https://example.org/diagram',rights='unverified')
                 for k in ('preview','article')]
        x['evidence']['media'] = media
        items = dict(new=dict(source_url=x['evidence']['url'], status='ok',
                              headings=['No results found','Introduction','Pricing'],media=media))
        before = copy.deepcopy((x, items))
        result = run(x, items=items)
        self.assertEqual(result['locator']['heading_prefixes'], ['Pricing','Introduction'])
        self.assertEqual(result['locator']['article_image_index'], 1)
        self.assertEqual(result,run(x, items=items))
        items['new']['status'] = 'stale'
        self.assertFalse(run(x, items=items))
        items['new']['status'] = 'ok'
        self.assertEqual((x,items),before)
        items['new']['source_url'] += '2'
        self.assertFalse(run(x, items=items))

    def test_comparison(self):
        x = article('Model','https://openrouter.ai/lab/model')
        x['evidence']['grade'] = 'channel'
        x['price_per_m'] = dict(input=.02,output=.1)
        x['observation']['current']['source'] = 'prices|OpenRouter'
        x['metric_history'] = dict(source='prices|OpenRouter',changes=[
            dict(at=BEFORE,input_usd_per_m=.013,output_usd_per_m=.21),
            dict(at=AFTER,input_usd_per_m=.02,output_usd_per_m=.1)])
        comp = run(x)['price_move']
        self.assertTrue(comp['opposite_directions'])
        self.assertEqual(comp['input_delta_usd_per_m'], '0.007')
        self.assertEqual(comp['output_delta_usd_per_m'], '-0.11')
        self.assertEqual([(r['before_usd'],r['after_usd']) for r in comp['hypothetical_list_costs']],
                         [('0.0151','0.021'),('0.034','0.03')])
        for key, value in [('time_flags',['stale']), ('price_per_m',dict(input=.01,output=.1)),
                           ('use','reference_only'), ('metric_history',dict(x['metric_history'],source='other'))]:
            self.assertFalse(run(dict(x,**{key:value})))
        for bad in (True,float('nan'),-1,None):
            x['metric_history']['changes'][0]['input_usd_per_m'] = bad
            self.assertFalse(run(x))
        x['metric_history']['changes'][0]['input_usd_per_m'] = .03
        self.assertNotIn('hypothetical_list_costs', run(x)['price_move'])
        x['metric_history']['changes'][0]['at'] = AFTER
        self.assertFalse(run(x))
