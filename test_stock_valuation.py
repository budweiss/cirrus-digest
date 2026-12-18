import copy
import json
import unittest
from unittest.mock import patch
import stock_valuation as v
import stock_research as r
from test_stock_research import COMPANY, document, draft, AT


def facts(value=4):
    return {'cik':123,'facts':{'us-gaap':{'EarningsPerShareDiluted':{'units':{'USD/shares':[
        {'start':'2025-01-01','end':'2025-12-31','filed':'2026-02-15','form':'10-K','accn':'000-26-1','val':value}]}}}}}


def quote():
    return {'symbol':'ACME','currency':'USD','price':80,'quoted_at':AT,'fresh_for_research':True,
            'split_history_verified':True,'split_dates':[], 'url':'https://query1.finance.yahoo.com/synthetic'}


class ValuationTests(unittest.TestCase):
    def test_dated_calculation_is_not_ttm_or_forward(self):
        x=v.calculate(v.annual_eps(COMPANY,facts(),AT),quote(),AT)
        self.assertEqual(x['annual_pe'],'20.00')
        self.assertEqual(x['annual_earnings_yield_percent'],'5.00')
        self.assertIn('not TTM',v.text(x));self.assertIn('2025-12-31',v.text(x))

    def test_bad_or_missing_inputs_cannot_enable_recommendations(self):
        for value in (0,-1,True,float('nan')):
            with self.assertRaises(ValueError):v.annual_eps(COMPANY,facts(value),AT)
        for override in ({'fresh_for_research':False},{'split_history_verified':False},
                         {'split_dates':['2026-08-01']},{'quoted_at':'2026-09-01T00:00:00Z'}, {'currency':'CAD'}):
            with self.assertRaises(ValueError):v.calculate(v.annual_eps(COMPANY,facts(),AT),dict(quote(),**override),AT)
        wrong=facts();wrong['cik']=999
        with self.assertRaises(ValueError):v.annual_eps(COMPANY,wrong,AT)

    def test_future_quarter_conflict_and_stale_annual_refused(self):
        for override in ({'filed':'2027-01-01'},{'start':'2025-10-01','form':'10-Q'},
                         {'end':'2024-12-31','start':'2024-01-01'}):
            f=facts();f['facts']['us-gaap']['EarningsPerShareDiluted']['units']['USD/shares'][0].update(override)
            with self.assertRaises(ValueError):v.annual_eps(COMPANY,f,AT)
        f=facts();rows=f['facts']['us-gaap']['EarningsPerShareDiluted']['units']['USD/shares'];rows.append(dict(rows[0],val=8))
        with self.assertRaisesRegex(ValueError,'conflicting'):v.annual_eps(COMPANY,f,AT)

    def test_supported_research_add_passes_but_missing_valuation_still_fails(self):
        inputs=v.annual_eps(COMPANY,facts(),AT);value=v.calculate(inputs,quote(),AT)
        doc=dict(document(),kind='valuation_analysis',valuation_inputs=inputs,text=v.text(value))
        proposal=draft();proposal['consider']='research_add'
        for p in proposal['paragraphs']:p['evidence']=[{'id':1,'quote':doc['text'][:200]}]
        calls=[]
        def caller(system,text,task):
            calls.append(json.loads(text))
            return json.dumps(proposal) if task.endswith('draft') else json.dumps({'passed':True,'issues':[]})
        result=r.make_draft(dict(COMPANY,role='watchlist'),[doc,dict(document(),id=2)],quote(),None,AT,caller)
        self.assertEqual(result['consider'],'research_add');self.assertTrue(calls[0]['valuation_available'])
        with self.assertRaisesRegex(ValueError,'valuation_missing'):
            r.make_draft(COMPANY,[document()],None,None,AT,lambda *a:json.dumps(dict(draft(),consider='research_add')))

    def test_calculation_does_not_refresh_old_primary_evidence(self):
        doc=dict(document(),kind='valuation_analysis')
        with self.assertRaisesRegex(ValueError,'older_than_120'):
            r.evidence_ready([doc,dict(document(),published='2025-01-01')],AT)

    def test_valuation_evidence_reaches_selector_and_new_position_fills_once(self):
        from datetime import datetime, timezone
        from pathlib import Path
        import tempfile
        import stock_schedule as schedule
        import stock_paper as paper
        from stock_paper_ledger import Ledger
        from test_stock_paper_ledger import quote as execution_quote, stamp
        from test_stock_schedule import CHECKS
        inputs=v.annual_eps(COMPANY,facts(),AT)
        doc=dict(document(),kind='valuation_analysis',valuation_inputs=inputs,
                 text=v.text(v.calculate(inputs,quote(),AT)))
        evidence={'companies':[{'ticker':'ACME','recorded_at':datetime.now(timezone.utc).isoformat(),
                               'documents':[doc],'draft':{'paragraphs':[]}}]}
        key=next(iter(schedule.decision_excerpts(evidence['companies'])))
        proposal={'research_checks':CHECKS,'decisions':[{
            'ticker':'ACME','action':'BUY','reason':'Synthetic supported candidate.',
            'valuation':'Synthetic dated annual earnings calculation.',
            'counterargument':'Synthetic business results may deteriorate.',
            'exit_trigger':'Review verified deterioration in operating results.',
            'evidence':[{'excerpt':key}],'order':{'budget':'1000.00','limit_price':'101.00'}}],
            'explanation':'Synthetic selection verifies that the supported candidate can reach the paper ledger.'}
        at=stamp('2026-10-08T15:00:00Z');q=execution_quote(at,ticker='ACME')
        with tempfile.TemporaryDirectory() as td:
            home=Path(td)
            with patch.object(schedule,'ROOT',home),patch.object(schedule,'policy',return_value='Synthetic policy'), \
                 patch.object(schedule.media,'token_count',return_value=100), \
                 patch.object(schedule.research,'structured_review',return_value='{"passed":true,"issues":[]}'):
                request,_=schedule.choose(evidence,{'quotes':{'ACME':q}},{},'2026-10-08','pm',
                    caller=lambda *a:json.dumps(proposal))
            with Ledger(home/'ledger.sqlite3',now=lambda:at) as ledger, \
                 patch.object(paper,'now',return_value=at),patch.object(paper,'get_quote',return_value=q):
                ledger.initialize()
                result=paper.apply(home,ledger,request)
                self.assertEqual(result['outcomes'][0]['status'],'filled')
                self.assertEqual(paper.apply(home,ledger,request),result)
                snap=ledger.snapshot({'ACME':q})
                self.assertEqual(snap['trade_count'],1)
                self.assertEqual(snap['positions'][0]['shares'],9)
                self.assertTrue(snap['valuation_complete'])
