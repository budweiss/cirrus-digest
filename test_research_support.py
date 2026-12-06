import copy,json,unittest
from unittest.mock import patch
import research_support as S

URL='https://example.org/docs'
TEXT='The server supports local search. It requires MySQL or MariaDB.'
def draft(status='supported'):
 c={'text':'The server supports local search.','sources':[URL]}
 return {'comparison':[{'requirement':'Local search','option':'Server','status':status,'evidence':[c]}],
 'recommendation':[copy.deepcopy(c)],'counterargument':[copy.deepcopy(c)],
 'WHAT I DID NOT CHECK':[{'text':'Performance has not been checked.','sources':[]}]}
def state():return {'rounds':[{}]}
def verdict(units):
 return {'model':S.MODEL,'host':'cumulus2','policy_sha256':S.POLICY_HASH,'checks':[
 {'id':u['id'],'verdict':'pass','reason':'Explicitly established in source.','witnesses':[{'url':d['url'],'quote':'The server supports local search.'} for d in u['sources']]} for u in units]}

class SupportTests(unittest.TestCase):
 def run_gate(self,d=None,reviewer=verdict,s=None,findings=None):
  return json.loads(S.verify(json.dumps(d or draft()),findings or {'q':[{'url':URL,'text':TEXT}]},'Compare official documentation',[],s if s is not None else state(),reviewer))
 def test_valid_claim_survives_with_exact_witness(self):
  s=state();o=self.run_gate(s=s);self.assertEqual(o['comparison'][0]['status'],'supported');self.assertEqual(len(s['support_reviews'][0]['checks']),4)
 def test_rejected_compound_claim_removed_not_just_labelled(self):
  d=draft();d['comparison'][0]['evidence'][0]['text']='MySQL, MariaDB and PostgreSQL are supported.'
  def reject(us):
   r=verdict(us)
   for c in r['checks']:c.update(verdict='fail',reason='Invented PostgreSQL support.',witnesses=[])
   return r
  o=self.run_gate(d,reviewer=reject);self.assertEqual(o['comparison'][0]['status'],'UNCHECKED');self.assertNotIn('PostgreSQL',json.dumps(o));self.assertIn('No verified recommendation',o['recommendation'][0]['text'])
 def test_irrelevant_or_fabricated_witness_fails_closed(self):
  def forged(us):
   r=verdict(us);r['checks'][0]['witnesses'][0]['quote']='PostgreSQL is supported.';return r
  self.assertEqual(self.run_gate(reviewer=forged)['comparison'][0]['status'],'UNCHECKED')
 def test_missing_duplicate_or_extra_units_fail_closed(self):
  for change in [lambda r:r['checks'].pop(),lambda r:r['checks'].append(r['checks'][0]),lambda r:r['checks'][1].update(id=r['checks'][0]['id'])]:
   def bad(us):
    r=verdict(us);change(r);return r
   self.assertEqual(self.run_gate(reviewer=bad)['comparison'][0]['status'],'UNCHECKED')
 def test_wrong_model_host_or_policy_cannot_pass(self):
  for key in ('model','host','policy_sha256'):
   def bad(us):r=verdict(us);r[key]='wrong';return r
   self.assertEqual(self.run_gate(reviewer=bad)['comparison'][0]['status'],'UNCHECKED')
 def test_no_source_cannot_support_self_audit(self):
  d=draft();d['comparison'][0]['option']='This answer';d['comparison'][0]['evidence'][0]['sources']=[]
  o=self.run_gate(d)
  self.assertEqual(o['comparison'][0]['status'],'UNCHECKED')
  self.assertNotIn('This answer',json.dumps(o))
 def test_every_source_requires_its_own_witness(self):
  d=draft();d['comparison'][0]['evidence'][0]['sources'].append('https://example.org/other')
  def partial(us):
   r=verdict(us);r['checks'][0]['witnesses']=r['checks'][0]['witnesses'][:1];return r
  f={'q':[{'url':URL,'text':TEXT},{'url':'https://example.org/other','text':TEXT}]}
  self.assertEqual(self.run_gate(d,reviewer=partial,findings=f)['comparison'][0]['status'],'UNCHECKED')
 def test_one_real_citation_does_not_launder_unretrieved_citation(self):
  d=draft();d['comparison'][0]['evidence'][0]['sources'].append('https://example.org/not-fetched')
  o=self.run_gate(d)
  self.assertEqual(o['comparison'][0]['status'],'UNCHECKED')
  self.assertNotIn('not-fetched',json.dumps(o))
 def test_requirement_and_primary_constraint_reach_reviewer(self):
  def review(us):
   self.assertEqual(us[0]['requirement'],'Local search');self.assertTrue(us[0]['primary_only']);return verdict(us)
  self.run_gate(reviewer=review)
 def test_uncertain_or_transport_failure_withholds(self):
  def unsure(us):
   r=verdict(us)
   for c in r['checks']:c.update(verdict='unsure',witnesses=[])
   return r
  def unavailable(us):raise TimeoutError()
  for reviewer in (unsure,unavailable):self.assertEqual(self.run_gate(reviewer=reviewer)['comparison'][0]['status'],'UNCHECKED')
 def test_cache_binds_claim_source_and_policy(self):
  s=state()
  with patch.object(S,'local_batch'):
   calls=[]
   def counted(us):calls.append(us);return verdict(us)
   self.run_gate(s=s,reviewer=counted);self.run_gate(s=s,reviewer=counted);self.assertEqual(len(calls),1)
   self.run_gate(s=s,reviewer=counted,findings={'q':[{'url':URL,'text':TEXT+' Updated.'}]});self.assertEqual(len(calls),2)
 def test_task_constraints_reach_every_unit_and_invalidate_cache(self):
  seen=[];s=state()
  def review(us):seen.extend(copy.deepcopy(us));return verdict(us)
  args=(json.dumps(draft()),{'q':[{'url':URL,'text':TEXT}]})
  S.verify(*args,'Offline only',['No internet'],s,review)
  count=len(seen);self.assertGreater(count,0)
  self.assertTrue(all(u['task_context']=={'question':'Offline only','requirements':['No internet']} for u in seen))
  S.verify(*args,'Online allowed',['Internet available'],s,review)
  self.assertGreater(len(seen),count)
 def test_one_missing_compound_obligation_withholds_entire_row(self):
  d=draft();d['comparison'][0]['requirement']='Maintenance (updates, indexing, storage growth) documented'
  def review(us):
   r=verdict(us)
   for u,c in zip(us,r['checks']):
    if u['id'].endswith('-part-1'):c.update(verdict='fail',reason='Indexing instructions absent.',witnesses=[])
   return r
  o=self.run_gate(d,reviewer=review);self.assertEqual(o['comparison'][0]['status'],'UNCHECKED')
 def test_unknown_citation_is_withheld_never_aliased(self):
  d=draft();d['comparison'][0]['evidence'][0]={'text':'Invented claim.','sources':[URL+'/']}
  clean,removed=S.quarantine_unknown_sources(json.dumps(d),{'q':[{'url':URL,'text':TEXT}]})
  o=json.loads(clean);self.assertEqual(o['comparison'][0]['status'],'UNCHECKED')
  self.assertEqual(o['comparison'][0]['evidence'][0]['sources'],[])
  self.assertNotIn('Invented claim',clean);self.assertEqual(removed[0]['urls'],[URL+'/'])
 def test_planned_feature_witness_cannot_certify_current_feature(self):
  f={'q':[{'url':URL,'text':'Planned features include: The server supports local search.'}]}
  s=state();o=self.run_gate(s=s,findings=f)
  self.assertEqual(o['comparison'][0]['status'],'UNCHECKED');self.assertTrue(s['source_safeguards'])
  self.assertNotIn('The server supports local search.',json.dumps(o))
 def test_future_section_after_current_evidence_does_not_poison_it(self):
  f={'q':[{'url':URL,'text':TEXT+' Planned features include: extra plugins.'}]}
  self.assertEqual(self.run_gate(findings=f)['comparison'][0]['status'],'supported')
 def test_unsupported_risk_and_default_granularity_inferences_withheld(self):
  for claim in ('Backup commands require manual intervention.',
                'Backup commands exist, so a small team without disciplined manual habits risks data loss.',
                'A default admin account is shown, indicating auth with limited granularity.'):
   d=draft();d['counterargument'][0]['text']=claim;s=state();o=self.run_gate(d,s=s)
   self.assertNotIn(claim,json.dumps(o));self.assertTrue(s['source_safeguards'])
   self.assertEqual(o['comparison'][0]['status'],'supported')
 def test_argumentative_summary_needs_literal_support_without_keyword_cues(self):
  d=draft();claim='Outbound features conflict with offline use unless they are nonessential.'
  d['counterargument'][0]['text']=claim;o=self.run_gate(d)
  self.assertNotIn(claim,json.dumps(o));self.assertEqual(o['comparison'][0]['status'],'supported')
 def test_literal_risk_statement_still_requires_and_can_pass_semantic_review(self):
  claim='Disabling authentication risks unauthorized access.'
  u={'claim':claim};c={'witnesses':[{'url':URL,'quote':claim}]}
  self.assertFalse(S.inferred_claim_without_literal_witness(u,c))
  d=draft();d['counterargument'][0]['text']=claim
  def accept(us):
   r=verdict(us)
   for v in r['checks']:
    if v['id']=='counterargument-0':v['witnesses']=[{'url':URL,'quote':claim}]
   return r
  o=self.run_gate(d,reviewer=accept,findings={'q':[{'url':URL,'text':TEXT+' '+claim}]})
  self.assertEqual(o['counterargument'][0]['text'],claim)
 def test_qualified_negative_cannot_disprove_broader_requirement(self):
  for quote,req in [('No built-in backup tools are provided.','Automated backup mechanism documented'),
                    ('By default the server does not allow LAN access.','LAN access'),
                    ('The free edition has no AI search.','AI search')]:
   u={'id':'property-0','row_status':'contradicted','option':'Server','requirement':req}
   c={'witnesses':[{'quote':quote}]};self.assertTrue(S.narrowed_negative_witness(u,c))
  u={'id':'property-0','row_status':'contradicted','option':'Server','requirement':'Built-in backup tools'}
  self.assertFalse(S.narrowed_negative_witness(u,{'witnesses':[{'quote':'No built-in backup tools are provided.'}]}))
 def test_negative_scope_guard_preserves_valid_underlying_fact(self):
  d=draft('contradicted');d['comparison'][0]['requirement']='Automated backup mechanism documented'
  claim='No built-in backup tools are provided.';d['comparison'][0]['evidence'][0]['text']=claim
  def accept(us):
   r=verdict(us)
   for c in r['checks']:c['witnesses']=[{'url':URL,'quote':claim}]
   return r
  o=self.run_gate(d,reviewer=accept,findings={'q':[{'url':URL,'text':claim}]})
  self.assertEqual(o['comparison'][0]['status'],'UNCHECKED');self.assertEqual(o['comparison'][0]['evidence'][0]['text'],claim)
 def test_never_promotes_unchecked(self):
  self.assertEqual(self.run_gate(draft('UNCHECKED'))['comparison'][0]['status'],'UNCHECKED')
 def test_true_evidence_cannot_support_different_property(self):
  def review(us):
   r=verdict(us)
   for c in r['checks']:
    if c['id'].startswith('property-'):c.update(verdict='fail',reason='Claim is true but does not establish requirement.',witnesses=[])
   return r
  o=self.run_gate(reviewer=review)
  self.assertEqual(o['comparison'][0]['status'],'UNCHECKED')
  self.assertIn('local search',o['comparison'][0]['evidence'][0]['text'])
  self.assertIn('No verified recommendation',o['recommendation'][0]['text'])
 def test_draft_remains_intact(self):
  d=draft();original=copy.deepcopy(d);self.run_gate(d);self.assertEqual(d,original)

class AuthorityTests(unittest.TestCase):
 def test_secondary_and_unknown_sources_never_reach_entailment(self):
  u={'id':'u','claim':'Accurate ACL claim','requirement':'Access control','option':'DokuWiki',
     'row_status':'supported','primary_only':True,'sources':[{'url':'https://en.wikipedia.org/wiki/DokuWiki','text':TEXT}]}
  for role in ('secondary','unknown'):
   with patch.dict(S._AUTHORITY_CACHE,{},clear=True),patch.object(S.socket,'gethostname',return_value='cumulus1'), \
        patch.object(S,'model_json',return_value={'sources':[{'id':'0','role':role,'reason':'Not developer documentation.'}]}) as model:
    result=S.local_batch([u])
    self.assertEqual(result['checks'][0]['verdict'],'fail');self.assertEqual(model.call_count,1)
 def test_primary_source_still_needs_semantic_pass(self):
  u={'id':'u','claim':'Local search works','requirement':'Local search','option':'Server',
     'row_status':'supported','primary_only':True,'sources':[{'url':URL,'text':TEXT}]}
  checks={'checks':[{'id':'u','relation':'insufficient','reason':'Fact not established.','witnesses_by_source':{}}]}
  with patch.dict(S._AUTHORITY_CACHE,{},clear=True),patch.object(S.socket,'gethostname',return_value='cumulus1'), \
       patch.object(S,'model_json',side_effect=[{'sources':[{'id':'0','role':'primary','reason':'Official project docs.'}]},checks]) as model:
   result=S.local_batch([u]);self.assertEqual(result['checks'][0]['verdict'],'unsure');self.assertEqual(model.call_count,2)
   payload=model.call_args.args[1]['units'][0];self.assertNotIn('row_status',payload);self.assertNotIn('claim',payload);self.assertIn('hypothesis',payload)
   witness=model.call_args.args[2]['properties']['checks']['items']['anyOf'][0]['properties']['witnesses_by_source']
   self.assertEqual(witness['required'],[URL]);self.assertEqual(witness['properties'][URL]['minItems'],1)
 def test_neutral_relation_is_compared_to_hidden_author_status(self):
  u={'id':'property-0','claim':'Server does not satisfy local search','requirement':'Local search',
     'option':'Server','row_status':'contradicted','primary_only':False,'sources':[{'url':URL,'text':TEXT}]}
  for relation,expected in [('entails','fail'),('contradicts','pass'),('insufficient','unsure')]:
   reply={'checks':[{'id':'property-0','relation':relation,'reason':'Evidence relationship.',
       'witnesses_by_source':{} if relation=='insufficient' else {URL:['The server supports local search.']}}]}
   with patch.object(S.socket,'gethostname',return_value='cumulus1'),patch.object(S,'classify_authority',return_value=[]),patch.object(S,'model_json',return_value=reply) as model,patch.object(S,'witness_relations',return_value={'property-0':[{'relation':relation,'reason':'Independent witness verdict.'}]}):
    result=S.local_batch([u]);self.assertEqual(result['checks'][0]['verdict'],expected)
    shown=model.call_args.args[1]['units'][0]
    self.assertNotIn('row_status',shown);self.assertNotIn('claim',shown)
    self.assertEqual(shown['hypothesis'],'Server satisfies this requirement: Local search')
 def test_pass_requires_independent_selected_passage_support(self):
  u={'id':'property-0','claim':'Hidden negative','requirement':'Local AI availability',
     'option':'Outline self-hosted','row_status':'contradicted','primary_only':False,
     'sources':[{'url':URL,'text':TEXT}]}
  first={'checks':[{'id':'property-0','relation':'contradicts','reason':'Bad inference.',
      'witnesses_by_source':{URL:[TEXT]}}]}
  second={'checks':[{'id':'0','relation':'insufficient','reason':'No licensing or hosting evidence.'}]}
  with patch.object(S.socket,'gethostname',return_value='cumulus1'),patch.object(S,'classify_authority',return_value=[]),patch.object(S,'model_json',side_effect=[first,second]) as model:
   result=S.local_batch([u]);self.assertEqual(result['checks'][0]['verdict'],'unsure')
   packet=model.call_args.args[1]['items'][0]
   self.assertNotIn('reason',packet);self.assertNotIn('row_status',packet)
   self.assertEqual(packet['passages'],[TEXT]);self.assertEqual(result['checks'][0]['witnesses'],[])
 def test_missing_witness_vote_fails_closed(self):
  with patch.object(S,'model_json',return_value={'checks':[]}):
   with self.assertRaises(ValueError):S.witness_relations([{'id':'u','hypothesis':'H'}],[{'id':'u','verdict':'pass','witnesses':[{'url':URL,'quote':TEXT}]}])
 def test_missing_authority_result_cannot_pass(self):
  u={'id':'u','claim':'Claim','requirement':'R','option':'Server','row_status':'supported','primary_only':True,'sources':[{'url':URL,'text':TEXT}]}
  with patch.dict(S._AUTHORITY_CACHE,{},clear=True),patch.object(S.socket,'gethostname',return_value='cumulus1'), \
       patch.object(S,'model_json',return_value={'sources':[]}):
   with self.assertRaises(ValueError):S.local_batch([u])

class IntegrationTests(unittest.TestCase):
 def test_live_adapter_withholds_unknown_url_without_paid_format_retry(self):
  import sys,types,research_deep as D,research_task as R,llm_budget as B
  raw=draft();raw['comparison'][0]['evidence'][0]={'text':'Invented claim.','sources':[URL+'/']}
  s=D.new_state('Compare official documentation',['Local search']);s['rounds']=[{}]
  with patch.dict(sys.modules,{'cirrus_daily':types.ModuleType('cirrus_daily')}),patch.object(R,'_creds',return_value={}),patch.object(B,'resolve',return_value=({'caps_usd':{'per_session':50}},'test','/tmp/ledger')),patch.object(R,'_council',return_value=({},json.dumps(raw))) as call,patch.object(S,'local_batch',side_effect=verdict):
   with D.live_adapters(s) as adapters:report=adapters[2](s['question'],s['requirements'],{'q':[{'url':URL,'text':TEXT}]})
  self.assertEqual(call.call_count,1);self.assertNotIn('Invented claim',report)
  self.assertIn('| UNCHECKED |',report);self.assertFalse(s['synthesis_receipts'][0]['format_valid'])
  self.assertEqual(s['synthesis_receipts'][1]['quarantined_from'],s['synthesis_receipts'][0]['sha256'])
 def test_real_renderer_and_deep_adapter_never_publish_rejected_claim(self):
  import sys,types,research_deep as D,research_task as R,llm_budget as B
  raw=draft();raw['comparison'][0]['evidence'][0]['text']='PostgreSQL is supported.'
  def reject(us):
   r=verdict(us)
   for c in r['checks']:c.update(verdict='fail',reason='Not established by provided source.',witnesses=[])
   return r
  s=D.new_state('Compare official documentation',['Local search']);s['rounds']=[{}]
  with patch.dict(sys.modules,{'cirrus_daily':types.ModuleType('cirrus_daily')}), \
       patch.object(R,'_creds',return_value={}),patch.object(B,'resolve',return_value=({'caps_usd':{'per_session':50}},'test','/tmp/ledger')), \
       patch.object(R,'_council',return_value=({},json.dumps(raw))),patch.object(S,'local_batch',side_effect=reject):
   with D.live_adapters(s) as adapters:
    report=adapters[2](s['question'],s['requirements'],{'q':[{'url':URL,'text':TEXT}]})
  self.assertNotIn('PostgreSQL',report);self.assertIn('| UNCHECKED |',report)
  self.assertIn('No verified recommendation',report)
  self.assertFalse(D.requirements_assessed(report,['Local search']))
  self.assertFalse(D.comparison_keys(report,{'supported','contradicted'}))
  self.assertIn('PostgreSQL',s['synthesis_receipts'][0]['raw'])
  self.assertEqual(len(s['support_reviews']),1)

if __name__=='__main__':unittest.main()
