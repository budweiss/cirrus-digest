import unittest
import json
from unittest.mock import patch, mock_open
from snowbrief import bill_snow_weekly as s

SECTION=f'{s.CHANGE_HEADING}\nSnowfall estimate unchanged. Source, published 2026-11-01.'

class Decision(unittest.TestCase):
    def test_reviewed_system_is_node_independent_but_task_keeps_sender(self):
        # Cloud review evidence is shared between the two hosts. Do not bake
        # NODE into its exact system-prompt hash; the task carries the sender.
        self.assertNotIn('CIRRUS',s.SYSTEM)
        self.assertNotIn('CUMULUS',s.SYSTEM)
        self.assertIn("sending node named in the task's voice instructions",s.SYSTEM)
        for node in ['CIRRUS','CUMULUS']:
            with patch.object(s,'NODE',node),patch.object(s,'_read',return_value='fixture'):
                self.assertIn('sign as '+node,s.build_prompt('synthetic evidence',[]))

    def test_valid_quiet_and_material(self):
        self.assertTrue(s.validate_decision(dict(material_change=False, reason='unchanged', refresh_md='', email_subject='', email_body='')))
        self.assertTrue(s.validate_decision(dict(material_change=True, reason='changed', refresh_md=SECTION, email_subject='update', email_body=SECTION)))

    def test_false_string_cannot_authorize_delivery(self):
        for value in ['false', 'true', 0, 1, None, [], {}]:
            self.assertFalse(s.validate_decision(dict(material_change=value, reason='unchanged', refresh_md='outlook', email_subject='update', email_body='body')))

    def test_incomplete_and_contradictory(self):
        good=dict(material_change=True, reason='changed', refresh_md=SECTION, email_subject='update', email_body=SECTION)
        for key in ['reason','refresh_md','email_subject','email_body']:
            for value in [None, [], {}, 1, '  ']:
                self.assertFalse(s.validate_decision(dict(good, **{key:value})))
        self.assertFalse(s.validate_decision(dict(good, material_change=False)))
        for value in [None, [], 'text', {'material_change':True}]:
            self.assertFalse(s.validate_decision(value))

    def test_material_update_must_carry_the_change_section(self):
        good=dict(material_change=True, reason='changed', refresh_md=SECTION, email_subject='update', email_body=SECTION)
        for key in ['refresh_md','email_body']:
            self.assertFalse(s.validate_decision(dict(good, **{key:'outlook'})))
            self.assertFalse(s.validate_decision(dict(good, **{key:s.CHANGE_HEADING+' Source, published 11-01.'})))
            self.assertFalse(s.validate_decision(dict(good, **{key:s.CHANGE_HEADING+' Snowfall estimate unchanged.'})))
        self.assertFalse(s.validate_decision(dict(good, refresh_md=SECTION+'x'*s.REFRESH_MAX_CHARS)))

    def test_prompt_and_system_require_the_section_and_dates(self):
        with patch.object(s,'_read',return_value='fixture'):
            prompt=s.build_prompt('synthetic evidence',[])
        self.assertIn(s.CHANGE_HEADING,prompt)
        self.assertIn('newly published corridor seasonal snowfall forecast',prompt)
        self.assertIn('published before the baseline',prompt)
        self.assertIn('figures the baseline does not\nalready report',prompt)
        # S739: an in-range forecast is not material even if unreported, and an undated source is never this week's
        self.assertIn("fall inside the baseline's central estimate does not meaningfully\ndiffer",prompt)
        self.assertIn('clearly outside that central estimate does differ',prompt)
        self.assertIn('no date shown still counts as evidence; just\nnever describe it as this week',prompt)
        for words in [s.CHANGE_HEADING,'publish date not shown','never guess a date',"line starting 'Snowfall estimate:'","line starting 'Sources:'","never present last week's facts as new",
                      'directional estimate','placeholders pending',"You NEVER fabricate numbers",'never blend sources into a new range','what happens when Bill replies','exact node signature']:
            self.assertIn(words,s.SYSTEM)

    def test_report_is_dated_by_the_task_not_the_current_date(self):
        # S682: renewal re-runs replay a fixed report date while every prompt also carries the real
        # date (S650); the refresh header used the real one. The task now states the report date.
        with patch.object(s,'TODAY','2026-11-09'),patch.object(s,'_read',return_value='fixture'):
            prompt=s.build_prompt('synthetic evidence',[])
        self.assertTrue(prompt.startswith('REPORT DATE: 2026-11-09\n'))
        self.assertIn('markdown dated 2026-11-09',prompt)
        self.assertIn('Update (2026-11-09)',prompt)
        self.assertIn("Date refresh_md and email_subject with the task's REPORT DATE only",s.SYSTEM)
        self.assertIn('no asterisks or other Markdown in email_body',s.SYSTEM)

    def test_every_query_gets_a_turn_before_any_gets_a_second(self):
        def search(q,max_results=6):return [f'{s.QUERIES.index(q)}-{i}' for i in range(max_results)]
        picked=[u for u,_ in s.select_sources(s.QUERIES,search,lambda u:'x'*400)]
        self.assertEqual(picked,[f'{i}-0' for i in range(6)])
        self.assertTrue(any('snowfall' in q and 'Mount Holly' in q for q in s.QUERIES))
        self.assertTrue(any('snowfall' in q and 'Sterling' in q for q in s.QUERIES))
        self.assertTrue(any('ENSO advisory' in q for q in s.QUERIES))
        fetched=s.select_sources(['a'],lambda q,max_results=6:['u'],lambda u:'y'*9000)
        self.assertEqual(len(fetched[0][1]),3500)

    def test_final_answer_missing_a_required_line_fails_the_run_not_quiet(self):
        meta=dict(mode='test',members=[],judge='test',degraded=False,reason='fixture')
        loose=f'{s.CHANGE_HEADING}\nThe estimate held. Published 11-01.'
        full=f'{s.CHANGE_HEADING}\nSnowfall estimate: unchanged.\nSources: x, published 11-01.'
        def run(body):
            decision=dict(material_change=True,reason='changed',refresh_md=full,email_subject='update',email_body=body)
            with patch('builtins.open',mock_open(read_data='{}')), patch.object(s,'gather_web',return_value=('fresh synthetic evidence',[])), patch.object(s,'build_prompt',return_value='synthetic prompt'), patch.object(s,'_local_hint',return_value={}), patch.object(s.ensemble,'best_answer',return_value=(meta,json.dumps(decision))):
                return s.decide()[0]
        self.assertTrue(s.validate_decision(dict(material_change=True,reason='r',refresh_md=loose,email_subject='s',email_body=loose)))
        data=run(loose)
        self.assertTrue(s._run_failed(data))
        self.assertNotIn('email_body',data)
        self.assertEqual(run(full)['email_body'],full)

    def test_final_email_is_plain_text_and_promises_nothing(self):
        # S709: S704's Kimi member wrote **moderate** and "send them and we'll adjust" in Bill's
        # plain-text email (rules 7 and 5). The judges removed both; now a script does too.
        meta=dict(mode='test',members=[],judge='test',degraded=False,reason='fixture')
        full=f'{s.CHANGE_HEADING}\nSnowfall estimate: unchanged.\nSources: x, published 11-06.'
        def run(body):
            decision=dict(material_change=True,reason='changed',refresh_md='**Bold** is fine here\n'+full,email_subject='update',email_body=body)
            with patch('builtins.open',mock_open(read_data='{}')), patch.object(s,'gather_web',return_value=('fresh synthetic evidence',[])), patch.object(s,'build_prompt',return_value='synthetic prompt'), patch.object(s,'_local_hint',return_value={}), patch.object(s.ensemble,'best_answer',return_value=(meta,json.dumps(decision))):
                return s.decide()[0]
        data=run('Bill,\n\nEl Nino is now **moderate**.\n* first point\n'+full+'\n\nThanks,\nCUMULUS')
        self.assertFalse(s._run_failed(data))
        self.assertEqual(data['email_body'],'Bill,\n\nEl Nino is now moderate.\n- first point\n'+full+'\n\nThanks,\nCUMULUS')
        self.assertTrue(data['refresh_md'].startswith('**Bold**'))
        for promise in ("send them and we'll adjust.","we’ll recompute.","I'll flag it.","We will adjust the package.","I am going to update it.","Any corrections you send get folded into the estimate.","Everything recomputes with your real rates."):
            data=run(full+'\n'+promise+'\nCUMULUS')
            self.assertTrue(s._run_failed(data),promise)
            self.assertNotIn('email_body',data)
            self.assertIn('promises future work',data['reason'])
        for fine in ("we will not invent numbers.","we'd welcome the correction.","El Nino will likely peak.","Bill will see it."):
            self.assertEqual(run(full+'\n'+fine+'\nCUMULUS')['email_body'],full+'\n'+fine+'\nCUMULUS',fine)

    def test_a_refused_final_email_is_retried_once_with_the_same_input(self):
        # S739: the 12-14 renewal's Claude judge kept a member's "which we'll replace with your
        # real numbers". One retry on the identical reviewed input; only the send gate triggers it.
        meta=dict(mode='test',members=[],judge='test',degraded=False,reason='fixture')
        full=f'{s.CHANGE_HEADING}\nSnowfall estimate: unchanged.\nSources: x, published 11-06.'
        def answer(body):
            return meta,json.dumps(dict(material_change=True,reason='changed',refresh_md=full,email_subject='update',email_body=body))
        promise=answer(full+"\nThese are placeholders, which we'll replace with your real numbers.\nCUMULUS")
        missing=answer(f'{s.CHANGE_HEADING}\nThe estimate held. Published 11-06.\nCUMULUS')
        clean=answer(full+'\nCUMULUS')
        def run(*replies):
            with patch('builtins.open',mock_open(read_data='{}')), patch.object(s,'gather_web',return_value=('fresh synthetic evidence',[])), patch.object(s,'build_prompt',return_value='synthetic prompt'), patch.object(s,'_local_hint',return_value={}), patch.object(s.ensemble,'best_answer',side_effect=list(replies)) as council:
                return s.decide()[0],council
        for first in (promise,missing):
            data,council=run(first,clean)
            self.assertFalse(s._run_failed(data))
            self.assertEqual(data['email_body'],full+'\nCUMULUS')
            self.assertEqual(council.call_count,2)
            self.assertEqual(council.call_args_list[0],council.call_args_list[1])
            self.assertEqual(council.call_args_list[0].args[:2],(s.SYSTEM,'synthetic prompt'))
        data,council=run(promise,promise)
        self.assertTrue(s._run_failed(data))
        self.assertNotIn('email_body',data)
        self.assertEqual(council.call_count,2)
        self.assertIn('promises future work',data['reason'])
        self.assertIn('Retried once',data['reason'])
        data,council=run(clean)
        self.assertEqual(council.call_count,1)
        # Codex review: the model cannot ask for a retry by writing the field itself.
        meta2,text=clean
        data,council=run((meta2,json.dumps(dict(json.loads(text),retry=True))))
        self.assertFalse(s._run_failed(data))
        self.assertEqual(council.call_count,1)
        data,council=run((meta,'not json'))
        self.assertTrue(s._run_failed(data))
        self.assertEqual(council.call_count,1)
        with patch('builtins.open',mock_open(read_data='{}')), patch.object(s,'gather_web',return_value=('fresh synthetic evidence',[])), patch.object(s,'build_prompt',return_value='synthetic prompt'), patch.object(s,'_local_hint',return_value={}), patch.object(s.ensemble,'best_answer',side_effect=RuntimeError('provider down')) as council:
            self.assertTrue(s._run_failed(s.decide()[0]))
        self.assertEqual(council.call_count,1)

    def test_the_date_is_the_article_s_own_never_another_item_on_the_page(self):
        # S743 (Codex's limit at S739): the first datePublished anywhere in the HTML was taken,
        # so a related story or a video placed earlier could date the page wrongly.
        page = 'https://www.example.com/news/winter-outlook'
        ld = lambda *objs: ''.join('<script type="application/ld+json">%s</script>' % json.dumps(o) for o in objs)
        main = {"@type": "NewsArticle", "url": page, "datePublished": "2026-12-01T18:07:55-05:00"}
        video = {"@type": "VideoObject", "datePublished": "2025-01-05"}
        related = {"@type": "ItemList", "itemListElement": [
            {"@type": "NewsArticle", "url": "https://www.example.com/news/old-story", "datePublished": "2024-02-02"}]}
        meta = '<meta property="article:published_time" content="2026-11-30T09:00:00Z">'
        cases = [
            (ld(video, related, main), 'published 2026-12-01', 'earlier video and related story ignored'),
            (ld({"@graph": [related, dict(main, url=None, mainEntityOfPage={"@id": page + "/#article"})]}),
             'published 2026-12-01', 'page named through mainEntityOfPage in an @graph'),
            (ld(dict(main, url='http://example.com/news/winter-outlook/?ref=x')), 'published 2026-12-01',
             'http, no www, trailing slash and query are the same page'),
            (ld(related) + meta, 'published 2026-11-30', 'only another page named: meta tag wins'),
            (ld(related), 'no publish date', 'only another page named, no meta: no guess'),
            (ld(video), 'no publish date', 'a video is not the article'),
            (ld({"@type": "WebPage", "datePublished": "2025-03-03"}), 'no publish date', 'a page wrapper is not the article'),
            (ld(main, dict(main, datePublished="2026-11-02")) + meta, 'published 2026-11-30',
             'two dates for this page: meta tag, not a pick'),
            (ld(main, dict(main, datePublished="2026-11-02")), 'no publish date', 'two dates, no meta: no guess'),
            (ld({"@type": ["NewsArticle", "Thing"], "datePublished": "2026-10-10"}), 'published 2026-10-10',
             'an article naming no page still counts'),
            ('<script type="application/ld+json">{not json</script>' + meta, 'published 2026-11-30',
             'unparsable JSON-LD falls back to the meta tag'),
            # Codex's three cases at S743 review:
            (ld(dict(main, url=page.replace('/news/winter', '/News/Winter'))) + meta, 'published 2026-11-30',
             'path case differs: another page, so the meta tag'),
            (ld(dict(main, url='https://WWW.Example.com/news/winter-outlook')), 'published 2026-12-01',
             'host case does not matter'),
            (ld(dict(main, url=None, datePublished="2024-02-02",
                     mainEntityOfPage={"@type": "WebPage", "url": "https://example.com/other"})), 'no publish date',
             'mainEntityOfPage naming another page by url, not @id: not this article'),
            (ld(dict(main, url=None, **{"@id": "#article"})), 'published 2026-12-01',
             'a relative @id resolves against this page'),
            # Codex's second pass: a malformed name must not raise, and must not count as unnamed.
            (ld(dict(main, url='https://[broken', datePublished="2024-02-02")) + meta, 'published 2026-11-30',
             'unparsable article url, meta present: meta tag'),
            (ld(dict(main, url='https://[broken', datePublished="2024-02-02")), 'no publish date',
             'unparsable article url, no meta: no guess'),
            (ld(dict(main, url='https://[broken', datePublished="2024-02-02"), main), 'published 2026-12-01',
             'a broken related item does not hide the real article'),
        ]
        for html, want, why in cases:
            self.assertEqual(s.dated(html, page), want, why)
        self.assertEqual(s.dated(ld(main) + meta, 'https://[broken'), 'published 2026-11-30',
                         'a malformed page URL does not raise; it matches nothing named')

    def test_sources_carry_their_page_date_and_each_run_keeps_its_evidence(self):
        # S739: FOX29's 12-01 forecast reached the models with no date, and a judge called it
        # "published this week". The page's own metadata date now heads each source's text.
        import tempfile,pathlib
        self.assertEqual(s.dated('<script type="application/ld+json">{"@type":"NewsArticle","datePublished":"2026-12-01T18:07:55-05:00"}</script>'),'published 2026-12-01')
        self.assertEqual(s.dated('<meta content="2026-11-05T10:00Z" property="article:published_time">'),'published 2026-11-05')
        for html in ['','<meta name="date" content="2026-12-14">','<meta property="article:published_time" content="soon">']:
            self.assertEqual(s.dated(html),'no publish date',html)
        tools=(lambda q,max_results=6:['https://a.example/x','https://b.example/y'],
               lambda u:('readable text '*40,), lambda u:True)
        pages={'https://a.example/x':'<meta property="article:published_time" content="2026-12-01T00:00Z">'}
        with tempfile.TemporaryDirectory() as td, \
             patch.object(s,'OUT',pathlib.Path(td)), patch.object(s,'page_html',side_effect=lambda u:pages.get(u,'')):
            block,urls=s.gather_web(tools)
            saved=list((pathlib.Path(td)/'evidence').glob('*.md'))
            self.assertEqual(len(saved),1)
            self.assertEqual(saved[0].read_text(),block)
        self.assertEqual(urls,['https://a.example/x','https://b.example/y'])
        self.assertIn('--- SOURCE 1: https://a.example/x ---\n[page metadata: published 2026-12-01]\nreadable',block)
        self.assertIn('--- SOURCE 2: https://b.example/y ---\n[page metadata: no publish date]\nreadable',block)

    def test_impersonal_promises_are_held_but_facts_and_requests_pass(self):
        section=f'{s.CHANGE_HEADING}\nSnowfall estimate: unchanged.\nSources: x, published 11-06.'
        def ready(sentence):
            return s.ready_for_bill(dict(email_body=section+'\n'+sentence, refresh_md=section))
        for sentence in (
            "The moment you send your real numbers, everything recomputes.",
            "Any corrections you send get folded straight into the estimate.",
            "Your actual numbers will recompute everything and make it a real bid.",
            "Your corrections will be incorporated into the next refresh.",
            "Once you confirm rates, the estimate updates automatically.",
        ):
            with self.subTest(sentence=sentence):
                self.assertFalse(ready(sentence))
        for sentence in (
            "Please send your corrections for expert review.",
            "Your rates are placeholders until you confirm them.",
            "Your corrections were incorporated into the previous estimate.",
            "CPC updates its outlook monthly.",
            "The estimate will not recompute itself.",
            "Your numbers might recompute the estimate in a different tool.",
            "The estimate is unchanged; no new snowfall figures were supplied.",
            "If blocking develops, snowfall could increase.",
        ):
            with self.subTest(sentence=sentence):
                self.assertTrue(ready(sentence))

    def test_decide_reports_malformed_reply_as_error(self):
        meta=dict(mode='test',members=[],judge='test',degraded=False,reason='fixture')
        bad=dict(material_change='false',reason='unchanged',refresh_md='outlook',email_subject='update',email_body='body')
        with patch('builtins.open',mock_open(read_data='{}')), patch.object(s,'gather_web',return_value=('fresh synthetic evidence',[])), patch.object(s,'build_prompt',return_value='synthetic prompt'), patch.object(s,'_local_hint',return_value={}), patch.object(s.ensemble,'best_answer',return_value=(meta,json.dumps(bad))):
            data,_=s.decide()
        self.assertIs(data['material_change'],False)
        self.assertTrue(s._run_failed(data))
        self.assertNotIn('email_body',data)

    def test_weekly_budget_is_scoped_and_preserves_lower_limits(self):
        from datetime import datetime
        original={'llm_budget':{'per_session_usd':100,'per_call_usd':10,'per_day_usd':200}}
        scoped, session=s.weekly_budget(original,datetime(2026,9,21))
        self.assertEqual(session,'billsnow:2026-W39')
        self.assertEqual(scoped['llm_budget'],{'per_session_usd':20,'per_call_usd':5,'per_day_usd':200})
        self.assertEqual(original['llm_budget']['per_session_usd'],100)
        lower,_=s.weekly_budget({'llm_budget':{'per_session_usd':0.5,'per_call_usd':0.1}})
        self.assertEqual(lower['llm_budget']['per_session_usd'],0.5)
        self.assertEqual(lower['llm_budget']['per_call_usd'],0.1)
        self.assertEqual(s.weekly_budget({},datetime(2026,9,27))[1],session)
        self.assertNotEqual(s.weekly_budget({},datetime(2026,9,28))[1],session)
        with self.assertRaises(ValueError):s.weekly_budget({'llm_budget':{'per_session_usd':float('nan')}})

    def test_five_dollar_admission_and_twenty_dollar_weekly_limit(self):
        import tempfile
        from datetime import datetime
        from pathlib import Path
        import llm_budget
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'pricing.json').write_text(json.dumps({'models':{}, 'caps_usd':{
                'per_call':10, 'per_session':100, 'per_day':200}}))
            creds={'llm_budget':{'pricing_path':'pricing.json', 'ledger_path':'spend.jsonl'}}
            scoped,session=s.weekly_budget(creds,datetime(2026,9,28))
            cfg,box,ledger=llm_budget.resolve(scoped,app_dir=str(root))
            def allowed(cost,session_id=session):
                return llm_budget.allow(session_id,cost,cfg,box=box,ledger_path=ledger)[0]
            self.assertTrue(allowed(4.99))
            self.assertTrue(allowed(5.00))
            self.assertFalse(allowed(5.01))
            Path(ledger).write_text(json.dumps({'session_id':session,'cost':3.00})+'\n')
            self.assertTrue(allowed(5.00))
            Path(ledger).write_text(json.dumps({'session_id':session,'cost':15.00})+'\n')
            self.assertTrue(allowed(5.00))
            Path(ledger).write_text(json.dumps({'session_id':session,'cost':18.00})+'\n')
            self.assertTrue(allowed(2.00))
            self.assertFalse(allowed(2.01))
            Path(ledger).write_text(json.dumps({'session_id':session,'cost':20.00})+'\n')
            self.assertFalse(allowed(0.01))
            _,next_week=s.weekly_budget(creds,datetime(2026,10,5))
            self.assertTrue(allowed(5.00,next_week))

    def test_every_snow_stage_has_paid_call_governance(self):
        import llm_routing
        for task in ['billsnow','billsnow:draft','billsnow:council','billsnow:judge']:
            self.assertEqual(llm_routing.policy(task, {})['profile'],'research')

if __name__=='__main__': unittest.main()
