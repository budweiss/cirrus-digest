import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import shore_schedule as S

TEXT='123 Example Street, Wildwood — asking sale price $300,000; active 2026-10-14.'
SOURCE={'text':TEXT,'url':'https://example.com/listing','title':'Synthetic fixture'}
ROW={'town':'Wildwood','address':'123 Example Street','price':300000,'price_kind':'asking','status':'Active 2026-10-14','quote':TEXT,'summary':'Synthetic property with no confirmed rental or condition evidence.'}

class ShoreChecks(unittest.TestCase):
    def test_blocked_subscription_excerpt_is_an_access_gap(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        fetch=Mock(return_value=('Blocked subscription excerpt '*40,True))
        module=SimpleNamespace(search_web=lambda *a,**k:['https://example.com/blocked'],fetch_article_content=fetch)
        with patch.dict('sys.modules',{'cirrus_daily':module}),patch.object(S,'COUNTIES',()):
            with self.assertRaisesRegex(RuntimeError,'shore_sources_unavailable'):S.gather()
        self.assertEqual(fetch.call_args.kwargs['max_chars'],16000)

    def test_pdf_amounts_cannot_cross_case_boundaries(self):
        layout='OCEAN COUNTY UPSET\nREAL ESTATE LISTING FOR 10/20/2026 AMOUNT\n CH 100\n PLAINTIFF $850,000.00\n SEQ 001 1 EXAMPLE ST TOMS RIVER NJ\n CH 200\n PLAINTIFF $350,000.00 ADJOURNED UNTIL 11/17/2026\n SEQ 001 2 EXAMPLE ST SEASIDE PARK NJ\n'
        blocks,total=S.ocean_blocks(layout)
        self.assertEqual(total,2);self.assertEqual(len(blocks),1)
        self.assertIn('$350,000.00',blocks[0]);self.assertNotIn('$850,000.00',blocks[0])
        self.assertIn('ADJOURNED UNTIL',blocks[0]);self.assertIn('UPSET AMOUNT',blocks[0])
        with self.assertRaisesRegex(ValueError,'amount_alignment'):
            S.ocean_blocks(layout.replace('$850,000.00',''))

    def test_county_form_table_and_details_use_one_session(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        index='<h2>Cape May County, NJ</h2><form><table><tr><td><a href="/Sales/SaleDetails?PropertyId=1">Details</a></td><td>10/20/2026</td><td>123 Example Street Wildwood NJ</td></tr></table></form>'
        detail='<form>Sales Listing Detail (Cape May County, NJ) Property Address: 123 Example Street Wildwood NJ Minimum Bid: $300,000.00</form>'
        response=lambda text,url:SimpleNamespace(text=text,url=url,raise_for_status=lambda:None)
        session=Mock();session.get.side_effect=[response(index,'https://salesweb.civilview.com/Sales/SalesSearch?countyId=52'),response(detail,'https://salesweb.civilview.com/Sales/SaleDetails?PropertyId=1')]
        with patch('requests.Session',return_value=session):sources,gaps=S.county_sources('Cape May','https://salesweb.civilview.com/Sales/SalesSearch?countyId=52')
        self.assertEqual(session.get.call_count,2)
        self.assertIn('$300,000.00',sources[0]['text']);self.assertIn('read 1 index rows',gaps[-1])
        self.assertIn('attempted 1 detail pages',gaps[-1])
        session.get.side_effect=[response(index.replace('Cape May','Monmouth'),'https://salesweb.civilview.com/Sales/SalesSearch?countyId=8'),response(detail.replace('Cape May','Monmouth').replace('Property Address:','Address:'),'https://salesweb.civilview.com/Sales/SaleDetails?PropertyId=1')]
        with patch('requests.Session',return_value=session):sources,gaps=S.county_sources('Monmouth','https://salesweb.civilview.com/Sales/SalesSearch?countyId=8')
        self.assertIn('$300,000.00',sources[0]['text'])

    def test_twice_covered_unchanged_property_waits_for_a_change(self):
        history=S.record_coverage([ROW],ROW['address'],'2026-10-10',{})
        history=S.record_coverage([ROW],ROW['address'],'2026-10-13',history)
        self.assertEqual(S.new_or_changed([ROW],history),[])
        changed=dict(ROW,price=280000)
        self.assertEqual(S.new_or_changed([changed],history),[changed])

    def test_newsletter_links_drop_tracking_and_other_mail(self):
        from datetime import date
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td)
            (folder/'20261014-example.md').write_text('> From: `news@news.pressofatlanticcity.com`\nPrivate synthetic subject/body\nhttps://pressofatlanticcity.com/news/example.html?tracking=private#part\nhttps://unrelated.example/mail')
            (folder/'20261014-unrelated.md').write_text('> From: `other@example.com`\nhttps://pressofatlanticcity.com/news/other.html')
            result=S.newsletter_links(folder,date(2026,10,14))
            self.assertEqual(result['issues'],1)
            self.assertEqual(result['urls'],['https://pressofatlanticcity.com/news/example.html'])
            self.assertNotIn('private',json.dumps(result).lower())

    def test_atlantic_city_excluded(self):
        row=dict(ROW,town='Atlantic City')
        with self.assertRaisesRegex(ValueError,'town_out_of_scope'):S.validate_candidates({'properties':[row]},SOURCE)

    def test_budget_and_upset_are_distinct(self):
        with self.assertRaisesRegex(ValueError,'outside_price_scope'):S.validate_candidates({'properties':[dict(ROW,price=550000)]},SOURCE)
        self.assertEqual(len(S.validate_candidates({'properties':[dict(ROW,town='Villas',price=550000,price_kind='upset')]},SOURCE)),1)

    def test_exact_source_required(self):
        with self.assertRaisesRegex(ValueError,'unmatched_property_evidence'):
            S.validate_candidates({'properties':[dict(ROW,quote='This source never said anything about this property.')]},SOURCE)

    def test_empty_page_is_not_invented_inventory(self):
        responses=iter([json.dumps({'properties':[],'coverage':'Page shell; inventory not available.'}),'{"approved":true,"problems":[]}'])
        rows,coverage=S.extract(SOURCE,lambda _:next(responses))
        self.assertEqual(rows,[]);self.assertIn('not available',coverage)

    def test_independent_rejection_withholds(self):
        responses=iter([json.dumps({'properties':[ROW]}),'{"approved":false,"problems":["wrong price"]}'])
        with self.assertRaisesRegex(ValueError,'property_review_failed'):S.extract(SOURCE,lambda _:next(responses))

    def test_rejected_digest_gets_one_revision_then_the_same_bar(self):
        # S624: 11-14 preview was rejected on two problems with no chance to fix them.
        head='# Jersey Shore Deal Digest — 2026-11-17\n'
        reject='{"approved":false,"problems":["price type wrong"]}';approve='{"approved":true,"problems":[]}'
        for replies,expect,calls in [([head+'a',approve],head+'a',2),
                                     ([head+'a',reject,head+'b',approve],head+'b',4),
                                     ([head+'a',reject,head+'b',reject],None,4)]:
            sent=[];it=iter(replies)
            def call(action,prompt):sent.append(prompt);return next(it)
            with self.subTest(calls=calls),tempfile.TemporaryDirectory() as td,patch.object(S,'STATE',Path(td)),patch.object(S.media,'call',side_effect=call):
                if expect is None:
                    with self.assertRaisesRegex(ValueError,'shore_digest_review_failed'):S.render([SOURCE],[],[],[],'',[],'2026-11-17')
                else:self.assertEqual(S.render([SOURCE],[],[],[],'',[],'2026-11-17'),expect)
                self.assertEqual(len(sent),calls)
                if calls==4:self.assertIn('price type wrong',sent[2])
                self.assertIn('at most 5 problems',sent[1])

    def test_amount_from_coverage_or_prior_report_is_revised_not_sent(self):
        # S702: 11-30 preview had 0 candidates; every amount in the draft came from
        # coverage notes or prior reports, and the review rejected it twice.
        head='# Jersey Shore Deal Digest — 2026-11-30\n'
        coverage=[{'url':SOURCE['url'],'coverage':'Detail page: 9 Synthetic Ave, Ventnor, upset $412,000.00.'}]
        prior='# Jersey Shore Deal Digest — 2026-11-20\n9 Synthetic Ave, Ventnor: upset $412,000.'
        approve='{"approved":true,"problems":[]}'
        for replies,expect in [([head+'Ventnor upset $412,000 (sheriff).',approve,head+'No property qualified; Ventnor was previously reported, not re-verified.',approve],'revised'),
                               ([head+'Ventnor upset $412,000.',approve,head+'Still $412,000.',approve],None)]:
            sent=[];it=iter(replies)
            def call(action,prompt):sent.append(prompt);return next(it)
            with self.subTest(expect=expect),tempfile.TemporaryDirectory() as td,patch.object(S,'STATE',Path(td)),patch.object(S.media,'call',side_effect=call):
                if expect:
                    self.assertIn('previously reported',S.render([SOURCE],[],[],coverage,prior,[],'2026-11-30'))
                    self.assertIn('$412,000',sent[2]);self.assertIn('no dollar amounts',sent[0])
                    # Context amounts never reach either model; omission is not concealment.
                    self.assertNotIn('$412,000',sent[0]);self.assertNotIn('$412,000',sent[1].split('"draft"')[0])
                    self.assertIn('not concealment',sent[1])
                else:
                    with self.assertRaisesRegex(ValueError,'shore_digest_review_failed'):S.render([SOURCE],[],[],coverage,prior,[],'2026-11-30')
                    saved=Path(td)/'2026-11-30.review-rejected.json'
                    self.assertEqual(saved.stat().st_mode&0o777,0o600)
                    self.assertEqual(len(json.loads(saved.read_text())['rounds']),2)
                self.assertEqual(len(sent),4)
        # A verified candidate's own price, supplied source text and the budget lines stay allowed.
        rent={'url':'https://example.com/rent','text':'Synthetic weekly rent $2,500 in season.'}
        self.assertEqual(S.unverified_amounts('Wildwood $300,000 asking; rent $2,500; budget under $500,000; $412,000 elsewhere.',[SOURCE,rent],[ROW],None),['$412,000'])

    def test_unchecked_property_narratives_never_reach_digest_models(self):
        # Dec 1: price redaction left unchecked property identities/statuses in
        # the packet. The writer repeated them; its revision failed review.
        coverage=[{'url':SOURCE['url'],'coverage':'9 Unchecked Avenue is an active sheriff lead.'}]
        prior='Old digest: 8 Historical Lane is distressed.'
        sent=[]
        def call(action,prompt):
            sent.append(prompt)
            return ('# Jersey Shore Deal Digest — 2026-12-01\nNo qualified property; prior comparison unverified.'
                    if len(sent)==1 else '{"approved":true,"problems":[]}')
        with tempfile.TemporaryDirectory() as td,patch.object(S,'STATE',Path(td)),patch.object(S.media,'call',side_effect=call):
            (Path(td)/'legacy-tax-lien-notes.md').write_text('7 Legacy Road has an old lien lead.')
            context={'url':'https://example.com/context','kind':'listing_or_rent_context','text':'6 Context Road rents for $12,345 weekly.'}
            S.render([SOURCE,context],[],['Synthetic source unavailable'],coverage,prior,[],'2026-12-01')
            for prompt in sent:
                for unchecked in ('9 Unchecked Avenue','8 Historical Lane','7 Legacy Road','6 Context Road','$12,345'):
                    self.assertNotIn(unchecked,prompt)
                self.assertIn('Synthetic source unavailable',prompt)
                self.assertIn('"accepted_candidates": 0',prompt)
                self.assertIn('"prior_reports_available": true',prompt)
            saved=Path(td)/'2026-12-01.render-input.json'
            self.assertEqual(saved.stat().st_mode&0o777,0o600)
            self.assertEqual(json.loads(saved.read_text())['coverage'],coverage)
            self.assertEqual(json.loads(saved.read_text())['sources'][1],context)

    def test_short_tax_quote_withholds_that_notice_not_all(self):
        # S702: 11-30 had 6 notices, 2 with quotes under 30 characters, and the
        # whole step raised tax_notice_evidence, so no notice ever reached the digest.
        lines=['Synthetic Borough of Wildwood notice of tax sale number %d to be held 2026-12-1%d at borough hall.'%(i,i) for i in range(6)]
        source={'url':'https://example.com/tax','title':'Synthetic tax sale','text':' '.join(lines)}
        notices=[{'url':source['url'],'quote':line,'summary':'Synthetic Wildwood tax sale; lien amounts unverified.'} for line in lines]
        notices[1]['quote']='notice of tax sale';notices[4]['quote']='Wildwood notice of tax sale'
        approve='{"approved":true,"problems":[]}'
        def run(replies):
            sent=[];it=iter(replies)
            def call(action,prompt):sent.append(prompt);return next(it)
            with patch.object(S.media,'call',side_effect=call):return S.tax_notices([source],as_of='2026-11-30'),sent
        taxes,sent=run([json.dumps({'notices':notices,'coverage':'Synthetic coverage.'}),approve])
        self.assertEqual([n['quote'] for n in taxes['notices']],[lines[i] for i in (0,2,3,5)])
        self.assertEqual(taxes['withheld'],2);self.assertEqual(len(sent),2)
        # Only the kept notices go to the independent review.
        self.assertNotIn('"notice of tax sale"',sent[1]);self.assertIn(lines[5],sent[1].split('"candidate"')[1])
        # A malformed packet, or a review that rejects every notice, still withholds the whole step.
        reject='{"approved":false,"problems":["past sale called upcoming"]}'
        with self.assertRaisesRegex(ValueError,'tax_notice_schema'):run([json.dumps({'notices':notices+[notices[0]]})])
        with self.assertRaisesRegex(ValueError,'tax_notice_review_failed'):run([json.dumps({'notices':notices}),reject]+[reject]*4)
        # S703: 11-30 the joint review rejected 4 kept notices; alone, 2 passed and 2
        # failed on town. A joint rejection reviews each notice alone and keeps the approved.
        taxes,sent=run([json.dumps({'notices':notices}),reject,approve,reject,'not json',approve])
        self.assertEqual([n['quote'] for n in taxes['notices']],[lines[0],lines[5]])
        self.assertEqual((taxes['withheld'],taxes['rejected'],len(sent)),(2,2,6))
        for prompt,line in zip(sent[2:],[lines[i] for i in (0,2,3,5)]):
            candidate=prompt.split('"candidate"')[1]
            self.assertIn(line,candidate);self.assertEqual(sum(l in candidate for l in lines),1)

    def test_tax_packet_skips_sheriff_listings_with_lien_wording(self):
        # S703: 11-30 all 6 offered pages were sheriff foreclosure listings matched on
        # lien wording; the review approved 2 alone, so they would have reached the
        # digest as verified tax-sale notices. Only pages announcing a tax sale go in.
        sheriff={'url':'https://example.com/sheriff/1','title':'Synthetic sheriff sale',
                 'text':'Sheriff sale of 12 Synthetic Ave, Wildwood. Upset amount on file. Sold subject to municipal liens and tax liens of record.'}
        tax={'url':'https://example.com/tax','title':'Synthetic tax sale',
             'text':'Borough of Wildwood notice of tax sale to be held December 10, 2026 at borough hall.'}
        with patch.object(S.media,'call',side_effect=AssertionError('no model call')):
            self.assertEqual(S.tax_notices([sheriff])['notices'],[])
        sent=[]
        def call(action,prompt):
            sent.append(prompt);return '{"notices":[],"coverage":"Synthetic."}' if len(sent)==1 else '{"approved":true,"problems":[]}'
        with patch.object(S.media,'call',side_effect=call):S.tax_notices([sheriff,tax])
        self.assertIn(tax['url'],sent[0]);self.assertNotIn(sheriff['url'],sent[0])
        self.assertIn('sheriff or mortgage foreclosure sales presented as tax-lien sales',sent[1])

    def test_tax_review_does_not_treat_rejected_source_material_as_candidate_claims(self):
        source={'url':'https://example.com/archive','text':
                'Archived tax sale November 10, 2025. Sheriff foreclosure listings in an out-of-scope town.'}
        replies=[json.dumps({'notices':[]}),'{"approved":true,"problems":[]}']
        with patch.object(S.media,'call',side_effect=replies) as call:
            result=S.tax_notices([source],as_of='2026-12-03')
        review=call.call_args.kwargs['prompt']
        self.assertIn('sources are reference evidence, not candidate observations',review)
        self.assertIn('empty notices list is a valid abstention',review)
        candidate=json.loads(review[review.index('\n{"sources"')+1:])['candidate']
        self.assertEqual(candidate['notices'],[])
        self.assertNotIn('foreclosure',json.dumps(candidate))
        self.assertEqual(result['review_status'],'passed')
        # Scoped instructions still require an actual independent approval.
        with patch.object(S.media,'call',side_effect=[replies[0],'{"approved":false,"problems":["Unsupported claim"]}']):
            with self.assertRaisesRegex(ValueError,'tax_notice_review_failed'):
                S.tax_notices([source],as_of='2026-12-03')

    def test_tax_date_gate_rejects_past_missing_and_ambiguous_dates_despite_model_approval(self):
        phrases=['November 10, 2026','December 10 with no confirmed year',
                 'December 10, 2026 with redemption deadline December 20, 2026',
                 'December 10, 2026']
        lines=['Wildwood municipal tax sale scheduled '+phrase+' at borough hall.' for phrase in phrases]
        source={'url':'https://example.com/tax','text':' '.join(lines)}
        notices=[{'url':source['url'],'quote':q,'summary':'Synthetic sale.'} for q in lines]
        with patch.object(S.media,'call',side_effect=[json.dumps({'notices':notices}),'{"approved":true,"problems":[]}']):
            result=S.tax_notices([source],as_of='2026-12-03')
        self.assertEqual(result['notices'],[notices[-1]])
        self.assertEqual(result['withheld'],3)
        for q in ('2026-12-10','12/10/2026','Dec. 10th, 2026'):
            self.assertTrue(S.current_tax_quote(q,'2026-12-03'))
        self.assertFalse(S.current_tax_quote('February 30, 2026','2026-12-03'))
        self.assertFalse(S.current_tax_quote('11/10/2026','2026-12-03'))

    def test_tax_quote_must_establish_notice_and_unchecked_coverage_is_dropped(self):
        text='Wildwood and North Wildwood property market information with no sale notice in this excerpt.'
        genuine='Borough of Wildwood municipal tax sale scheduled December 10, 2026 at borough hall.'
        source={'url':'https://example.com/tax','text':text+' '+genuine}
        notices=[{'url':source['url'],'quote':q,'summary':'Wildwood sale December 10, 2026.'} for q in (text,genuine)]
        replies=[json.dumps({'notices':notices,'coverage':'Unsupported tax amount $123,456 and a fabricated sale.'}),
                 '{"approved":true,"problems":[]}']
        with patch.object(S.media,'call',side_effect=replies) as call:
            result=S.tax_notices([source],as_of='2026-12-01')
        self.assertEqual(result['notices'],[notices[1]]);self.assertEqual(result['withheld'],1)
        self.assertNotIn('123,456',call.call_args.kwargs['prompt'])
        self.assertNotIn('fabricated sale',json.dumps(result))
        self.assertEqual(result['review_status'],'passed')

    def test_tax_review_uses_explicit_date_and_distinguishes_no_sources(self):
        source={'url':'https://example.com/tax','text':
                'Wildwood municipal tax sale will be held December 10, 2026 at borough hall.'}
        notice={'url':source['url'],'quote':source['text'],'summary':'Wildwood sale December 10, 2026.'}
        sent=[]
        def call(action,prompt):
            sent.append(prompt)
            return json.dumps({'notices':[notice]}) if len(sent)==1 else '{"approved":true,"problems":[]}'
        with patch.object(S.media,'call',side_effect=call):
            result=S.tax_notices([source],as_of='2026-12-01')
        self.assertEqual(result['review_status'],'passed');self.assertEqual(len(result['notices']),1)
        self.assertEqual(result['checked_sources'],1)
        for prompt in sent:self.assertIn('Assessment date (America/New_York): 2026-12-01',prompt)
        with patch.object(S.media,'call',side_effect=AssertionError('no evidence')):
            self.assertEqual(S.tax_notices([],as_of='2026-12-01')['review_status'],'no_sources')

    def test_tax_gate_record_survives_digest_failure_and_preview_is_separate(self):
        import contextlib
        from types import SimpleNamespace
        source={'url':'https://example.com/tax','text':'Wildwood municipal tax sale archive with no current notice verified.'}
        # The same zero count has two meanings: an approved empty extraction and
        # a rejected tax review. Preserve that distinction even if render fails.
        with tempfile.TemporaryDirectory() as td,patch.object(S,'STATE',Path(td)), \
             patch.dict('sys.modules',{'vendor_mail_watch':SimpleNamespace(telegram=lambda _:True),
                                      'job_status':SimpleNamespace(record=lambda *a:None)}), \
             patch.object(S.media,'lease',return_value=contextlib.nullcontext()), \
             patch.object(S,'call_c1',side_effect=lambda mode,*a:{'issues':0,'replies':[]}), \
             patch.object(S,'gather',return_value=([source],[])), \
             patch.object(S,'extract',return_value=([],'')), \
             patch.object(S,'detail_sources',return_value=[]), \
             patch.object(S,'render',side_effect=ValueError('shore_digest_review_failed')):
            for live,approved in ((True,True),(False,False)):
                replies=[json.dumps({'notices':[],'coverage':'Bounded check.'}),
                         json.dumps({'approved':approved,'problems':[] if approved else ['Unsupported coverage']})]
                with patch.object(S.media,'call',side_effect=replies):
                    with self.assertRaisesRegex(ValueError,'shore_digest_review_failed'):S.run(live=live)
            day=S.datetime.now(S.NY).date().isoformat()
            for suffix,status in (('', 'passed'),('-preview','failed')):
                path=Path(td)/(day+'.tax-review'+suffix+'.json')
                saved=json.loads(path.read_text())
                self.assertEqual(saved['review_status'],status);self.assertEqual(saved['notices'],[])
                self.assertEqual(len(saved['model_calls']),2)
                self.assertIn('response',saved['model_calls'][1])
                self.assertEqual(path.stat().st_mode&0o777,0o600)
                if status=='failed':self.assertEqual(saved['error_code'],'tax_notice_review_failed')

    def test_uncertain_delivery_never_sends_again(self):
        import io,shore_digest_send as sender
        date=S.datetime.now(S.NY).date().isoformat()
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td);creds=folder/'credentials.json';creds.write_text(json.dumps({'outlook_email':'synthetic@example.com','outlook_password':'not-a-real-credential'}))
            (folder/(date+'.receipt.json')).write_text(json.dumps({'status':'sending'}))
            with patch.object(S,'STATE',folder),patch.object(S.sys,'stdin',io.StringIO(json.dumps({'date':date,'markdown':'# Jersey Shore Deal Digest — '+date+'\nSynthetic preview'}))),patch.object(sender,'CREDS_PATH',creds),patch.object(sender,'send_live') as send:
                with self.assertRaisesRegex(ValueError,'shore_delivery_outcome_uncertain'):S.worker('live-send')
            send.assert_not_called()

    def test_failure_note_names_the_gate_but_never_free_text(self):
        # S533: the 10-27 run recorded only "ValueError".
        for error,note in [(ValueError('shore_header'),'ValueError: shore_header'),
                           (ValueError('county_pdf_amount_alignment'),'ValueError: county_pdf_amount_alignment'),
                           (ValueError('Expecting value: line 1 column 1 (char 0)'),'ValueError'),
                           (KeyError('price'),'KeyError'),(RuntimeError('Private Street 12 sold'),'RuntimeError'),
                           # S624: the 11-13 run kept only RuntimeError for this.
                           (RuntimeError('Cumulus_media_worker_failed (exit 1): TimeoutError'),'RuntimeError: Cumulus_media_worker_failed')]:
            with self.subTest(note=note),patch.object(S,'run',side_effect=error),patch.object(S.sys,'argv',['shore_schedule.py','--live']), \
                 patch('job_status.record') as record,patch('vendor_mail_watch.telegram',return_value=True),patch('builtins.print'):
                self.assertEqual(S.main(),1)
                record.assert_called_once_with('shoredigest',False,note)

if __name__=='__main__':unittest.main()
