import copy
import sqlite3
import unittest
from datetime import timedelta
import test_stock_paper_ledger as fixtures
from test_stock_paper_ledger import quote, stamp
from stock_paper_ledger import Ledger, LedgerError, IdempotencyConflict
import stock_dividends as d


class DividendTests(unittest.TestCase):
    setUp=fixtures.LedgerTests.setUp
    tearDown=fixtures.LedgerTests.tearDown
    request=fixtures.LedgerTests.request
    trade=fixtures.LedgerTests.trade

    def setup_dividend(self):
        self.trade(shares=10)
        self.before_trades=self.ledger.list_trades()
        self.now=stamp('2026-10-09T15:00:00Z')
        q=quote(self.now);q['corporate_actions']=[{'kind':'dividend','at':self.now.isoformat(),'amount':'0.50'}]
        event=self.ledger.observe_quotes({'SYN':q})[0]
        doc={'url':'https://issuer.example/news/dividend','published':'2026-10-01',
             'text':'Synthetic Company declared a regular quarterly cash dividend of $0.50 per share of common stock, payable on October 15, 2026 to shareholders of record on October 9, 2026.'}
        return event,doc

    def test_receivable_then_payment_exactly_once_and_originals_immutable(self):
        event,doc=self.setup_dividend();before=self.ledger.snapshot({'SYN':quote(self.now)})
        self.assertFalse(before['valuation_complete'])
        payload={'event_id':event['event_id'],'document':doc}
        x=self.ledger.reconcile_dividend(payload,['issuer.example'])
        self.assertEqual(x['amount_cents'],500)
        snap=self.ledger.snapshot({'SYN':quote(self.now)})
        self.assertTrue(snap['valuation_complete']);self.assertEqual(snap['dividend_receivable_cents'],500)
        self.assertEqual(snap['cash_cents'],before['cash_cents'])
        self.assertEqual(snap['equity_cents'],snap['cash_cents']+snap['priced_market_value_cents']+500)
        self.assertEqual(self.ledger.reconcile_dividend(payload,['issuer.example']),x)
        self.now=stamp('2026-10-16T15:00:00Z')
        paid=self.ledger.snapshot({'SYN':quote(self.now)})
        self.assertEqual(paid['dividend_paid_cents'],500);self.assertEqual(paid['dividend_receivable_cents'],0)
        self.assertEqual(paid['cash_cents'],before['cash_cents']+500)
        self.assertEqual(self.ledger.list_trades(),self.before_trades)
        self.assertEqual(self.ledger.export_tax(2026)['dividend_income_cents'],500)
        self.assertTrue(self.ledger.export_tax(2026)['tax_review_required'])
        for table in ('events','dividends'):
            with self.assertRaises(sqlite3.IntegrityError):self.ledger._conn.execute('DELETE FROM '+table)
        self.ledger.close();self.ledger=Ledger(self.path,now=lambda:self.now)
        self.assertEqual(self.ledger.snapshot()['dividend_paid_cents'],500)

    def test_sec_table_distinguishes_payment_date_from_total_amount_paid(self):
        event,doc=self.setup_dividend()
        html='<table><tr><th>Declaration Date</th><th>Record Date</th><th>Payment Date</th><th>Dividend per Share</th><th>Total Amount Paid</th></tr><tr><td>October 1, 2026</td><td>October 9, 2026</td><td>October 15, 2026</td><td>0.50</td><td>99999</td></tr></table>'
        doc=dict(doc,text='Issuer ordinary common dividends table.',html=html)
        x=self.ledger.reconcile_dividend({'event_id':event['event_id'],'document':doc},['issuer.example'])
        self.assertEqual(x['amount_cents'],500)
        self.assertEqual(x['payment_date'],'2026-10-15')

    def test_sec_filing_for_another_issuer_cannot_release_hold(self):
        event,doc=self.setup_dividend()
        doc=dict(doc,url='https://www.sec.gov/Archives/edgar/data/999/123/ex.htm')
        with self.assertRaisesRegex(LedgerError,'issuer_mismatch'):
            self.ledger.reconcile_dividend({'event_id':event['event_id'],'document':doc},['www.sec.gov'],issuer_cik='123')

    def test_conflicting_payment_never_double_credits(self):
        event,doc=self.setup_dividend();self.ledger.reconcile_dividend({'event_id':event['event_id'],'document':doc},['issuer.example'])
        changed=dict(doc,text=doc['text'].replace('October 15','October 16'))
        with self.assertRaises(IdempotencyConflict):self.ledger.reconcile_dividend({'event_id':event['event_id'],'document':changed},['issuer.example'])

    def test_missing_wrong_special_or_untrusted_evidence_keeps_hold(self):
        event,doc=self.setup_dividend()
        for text in (doc['text'].replace('$0.50','$0.60'),doc['text'].replace('October 9','October 12'),
                     doc['text'].replace('regular quarterly','special'),doc['text'].replace('payable','unknown'),
                     doc['text'].replace('October 15','October 1')):
            with self.assertRaises(ValueError):self.ledger.reconcile_dividend({'event_id':event['event_id'],'document':dict(doc,text=text)},['issuer.example'])
        with self.assertRaises(ValueError):self.ledger.reconcile_dividend({'event_id':event['event_id'],'document':doc},['other.example'])
        self.assertFalse(self.ledger.snapshot()['valuation_complete'])
        self.assertEqual(self.ledger.snapshot()['dividend_income_cents'],0)

    def test_ex_date_buy_not_entitled_and_later_sale_does_not_erase_entitlement(self):
        event,doc=self.setup_dividend()
        # Additional ex-date purchases are not included in this distribution.
        self.ledger.reconcile_dividend({'event_id':event['event_id'],'document':doc},['issuer.example'])
        self.trade(shares=5)
        self.assertEqual(self.ledger.snapshot()['dividend_income_cents'],500)
        self.trade(side='SELL',shares=15)
        self.assertEqual(self.ledger.snapshot()['dividend_receivable_cents'],500)

    def test_sec_inline_viewer_links_stay_inside_issuer_accession(self):
        from types import SimpleNamespace
        base='https://www.sec.gov/Archives/edgar/data/123/000123/'
        page=SimpleNamespace(links=['/ix?doc=/Archives/edgar/data/123/000123/ex99.htm',
                                   '/ix?doc=/Archives/edgar/data/999/000999/ex99.htm',
                                   'https://evil.example/ex99.htm','ex99.htm'])
        self.assertEqual(d.sec_exhibits(page,base),[base+'ex99.htm'])

    def test_automatic_recovery_applies_once_from_archived_evidence(self):
        import json
        from unittest.mock import patch
        from test_stock_research import COMPANY
        event,doc=self.setup_dividend()
        home=self.path.parent;(home/'research').mkdir()
        company=dict(COMPANY,ticker='SYN',hosts=['issuer.example'])
        (home/'research/universe.json').write_text(json.dumps({'companies':[company]}))
        with patch('stock_research.validate_manifest',side_effect=lambda x:x),patch.object(d,'collect_evidence',return_value=({},doc)) as collect:
            self.assertEqual(d.reconcile_pending(home,self.ledger)['resolved'],1)
            self.assertEqual(d.reconcile_pending(home,self.ledger)['resolved'],0)
            self.assertEqual(collect.call_count,1)

    def test_evidence_deadline_preserves_hold(self):
        import json
        from unittest.mock import patch
        import stock_research as r
        from test_stock_research import COMPANY
        event,doc=self.setup_dividend();home=self.path.parent;(home/'research').mkdir()
        (home/'research/universe.json').write_text(json.dumps({'companies':[dict(COMPANY,ticker='SYN')]}))
        with patch.object(r,'validate_manifest',side_effect=lambda x:x),patch.object(d,'collect_evidence',side_effect=r.ResearchDeadline):
            result=d.reconcile_pending(home,self.ledger)
        self.assertEqual(result['errors'],['dividend_evidence_deadline'])
        self.assertEqual(len(self.ledger.snapshot()['corporate_action_holds']),1)

    def test_pending_cash_dividend_does_not_blank_independent_share_value(self):
        event,doc=self.setup_dividend()
        snap=self.ledger.snapshot({'SYN':quote(self.now)})
        self.assertIsNotNone(snap['positions'][0]['market_value_cents'])
        self.assertTrue(snap['positions'][0]['dividend_accounting_pending'])
        self.assertFalse(snap['valuation_complete']);self.assertIsNone(snap['equity_cents'])
        with self.assertRaisesRegex(LedgerError,'accounting hold'):self.trade(side='SELL')
        self.ledger.record_event({'idempotency_key':'synthetic-split','kind':'CORPORATE_ACTION_HOLD',
            'ticker':'SYN','effective_at':self.now.isoformat(),'source':'Synthetic source',
            'url':'https://example.com/split','reason':'Synthetic unresolved split'})
        self.assertIsNone(self.ledger.snapshot({'SYN':quote(self.now)})['positions'][0]['market_value_cents'])
