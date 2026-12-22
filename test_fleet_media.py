import json,tempfile,time,unittest
from pathlib import Path
from unittest.mock import patch
import fleet_media as f
import media_pipeline as m
from fleet_queue import Queue,Refused
from fleet_pilot import policy as live_policy
from learn_watch import INSTRUCTIONS

FIXTURE_EXPIRY=time.time()+3600
def policy():
 p=live_policy()
 for r in p['projects'].values():r['qualification_until']=FIXTURE_EXPIRY
 return p

class MediaAdmissionTests(unittest.TestCase):
 def test_admission_reserves_the_workers_largest_output(self):
  self.assertGreaterEqual(live_policy()['projects']['articles-infra']['max_output_tokens'],m.MAX_OUTPUT_TOKENS)
 def setUp(self):
  guard=patch.object(f,'policy',side_effect=policy);guard.start();self.addCleanup(guard.stop)
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  self.root=Path(self.tmp.name);self.state=self.root/'state';self.state.mkdir()
  (self.state/'status.json').write_text(json.dumps({'ok':True,'observed':time.time(),'workers':[{},{}]}))
  self.text='The sample included twelve participants and there was no control group.'
  self.payload={'domain':'articles-infra','claims':True,'instructions':INSTRUCTIONS,'text':self.text}
 def observe(self,_):return {'model':m.MODEL,'context':65536,'available_mib':60000,'busy':False,'observed':time.time()}
 def analyze(self,*args,**kwargs):
  return m.analyze(*args,**kwargs,caller=lambda *a:json.dumps({'claims':[]}),counter=len)
 def run_media(self,analyzer=None,payload=None):
  return f.run_analysis(payload or self.payload,root=self.root,state=self.state,observer=self.observe,analyzer=analyzer or self.analyze)
 def test_F04_F07_duplicate_uses_verified_result_without_reexecution(self):
  self.assertEqual(self.run_media(),[])
  self.assertEqual(self.run_media(analyzer=lambda *a,**kw:self.fail('duplicate analysis')),[])
  q=Queue(self.state/'queue.db',policy());self.assertEqual(len(q.status()['jobs']),1)
  self.assertEqual(q.status()['jobs'][0]['state'],'succeeded')
 def test_controller_outage_stops_admission(self):
  (self.state/'status.json').unlink()
  with self.assertRaises(Refused):self.run_media()
  self.assertFalse((self.state/'queue.db').exists())
 def test_A07_changed_prompt_refused(self):
  p=dict(self.payload);p['instructions']='different'
  with self.assertRaises(Refused):self.run_media(payload=p)
 def test_C06_F05_archive_damage_refuses_replay(self):
  self.run_media();p=next((self.root/'media').rglob('transcript.txt'));p.write_text('different')
  with self.assertRaises(Refused):self.run_media()
 def test_C06_gap_fails(self):
  self.run_media();p=next((self.root/'media').rglob('coverage.json'));d=json.loads(p.read_text());d['spans']=[[1,len(self.text)]];p.write_text(json.dumps(d))
  with self.assertRaises(Refused):self.run_media()
 def test_C07_zero_findings_valid(self):
  self.assertEqual(self.run_media(),[])
  result=Queue(self.state/'queue.db',policy()).status()['jobs'][0]
  self.assertEqual(result['state'],'succeeded');self.assertTrue(json.loads(result['result'])['source_verified'])
 def test_B13_exception_quarantines_slot(self):
  def fail(*a,**kw):raise TimeoutError('fixture')
  with self.assertRaises(TimeoutError):self.run_media(fail)
  q=Queue(self.state/'queue.db',policy());self.assertEqual(q.status()['jobs'][0]['state'],'unknown')
  with self.assertRaises(Refused):self.run_media()
 def test_bad_claim_format_retries_once_then_recovers(self):
  answers=iter(['{"claims":[{"claim":"missing fields"}]}','{"claims":[]}'])
  def analyze(*args,**kwargs):
   return m.analyze(*args,**kwargs,caller=lambda *a:next(answers),counter=len)
  self.assertEqual(self.run_media(analyze),[])
  self.assertEqual(Queue(self.state/'queue.db',policy()).status()['jobs'][0]['state'],'succeeded')
 def test_bad_claim_format_is_quarantined_and_next_item_runs(self):
  from fleet_queue import ResearchQuarantined
  calls=[]
  def bad(*args,**kwargs):
   return m.analyze(*args,**kwargs,caller=lambda *a:(calls.append(1) or '{"claims":[{}]}'),counter=len)
  with self.assertRaises(ResearchQuarantined):self.run_media(bad)
  self.assertEqual(len(calls),2)
  q=Queue(self.state/'queue.db',policy())
  self.assertEqual(q.status()['jobs'][0]['state'],'failed')
  with self.assertRaises(Refused):self.run_media()
  self.assertEqual(self.run_media(payload=dict(self.payload,text=self.text+' A second article.')),[])
  self.assertEqual([r['state'] for r in q.status()['jobs']],['failed','succeeded'])
 def controller_view(self):
  # This class's status.json fixture always reads ok, which hid that the real controller
  # stopped admission for a quarantined item. Ask the real controller.
  import fleet_controller as c
  (self.root/'logs').mkdir(exist_ok=True);(self.root/'logs/jobs-status.json').write_text('{}')
  def seen(w):return {'worker':w,'model':c.WORKERS[w]['model'],'context':65536,'available_mib':60000,'busy':False,'observed':time.time()}
  q=Queue(self.state/'queue.db',policy())
  with patch.object(c,'observe_worker',side_effect=seen),patch.object(c,'units',return_value=[]):return c.snapshot(q,self.root),q
 def test_quarantined_item_does_not_stop_the_controller_admitting(self):
  from fleet_queue import ResearchQuarantined
  def bad(*args,**kwargs):
   return m.analyze(*args,**kwargs,caller=lambda *a:'{"claims":[{}]}',counter=len)
  with self.assertRaises(ResearchQuarantined):self.run_media(bad)
  view,q=self.controller_view()
  self.assertEqual(view['unsettled'],[]);self.assertTrue(view['ok'])
  self.assertEqual(q.status()['jobs'][0]['state'],'failed')       # the record stays visible
 def test_failed_completion_validator_still_stops_admission(self):
  self.run_media()
  q=Queue(self.state/'queue.db',policy())
  with q.db() as c:c.execute("UPDATE jobs SET state='failed',stage='validated',reason='completion validator failed'")
  view,_=self.controller_view()
  self.assertFalse(view['ok']);self.assertEqual([r['state'] for r in view['unsettled']],['failed'])
 def test_retry_timeout_keeps_slot_for_reconciliation(self):
  calls=[]
  def uncertain(*args,**kwargs):
   calls.append(1)
   if len(calls)==1:raise m.ClaimFormatError('invalid_media_claim')
   raise TimeoutError('backend state unconfirmed')
  with self.assertRaises(TimeoutError):self.run_media(uncertain)
  self.assertEqual(len(calls),2)
  self.assertEqual(Queue(self.state/'queue.db',policy()).status()['jobs'][0]['state'],'unknown')
 def test_long_quote_from_a_page_with_extra_spaces_passes_the_recheck(self):
  words=('measured '*77).split();text='Intro. '+'  '.join(words)+' The end of the article.'
  payload=dict(self.payload,text=text);quote=' '.join(words)
  self.assertLessEqual(len(quote),700);self.assertGreater(len('  '.join(words)),700)
  answer=json.dumps({'claims':[{'claim':'c','why_it_applies':'w','how_to_test':'h','quote':quote}]})
  def analyze(*args,**kwargs):return m.analyze(*args,**kwargs,caller=lambda *a:answer,counter=len)
  self.assertEqual(self.run_media(analyze,payload=payload)[0]['quote'],'  '.join(words))
  self.assertEqual(Queue(self.state/'queue.db',policy()).status()['jobs'][0]['state'],'succeeded')
  with self.assertRaises(ValueError):m.source_quote('measured '*78,'measured '*90)       # the real limit stands
 def test_F05_unsupported_quote_refused(self):
  self.run_media();p=next((self.root/'media').rglob('result.json'));p.write_text(json.dumps({'result':[{'quote':'This unsupported quotation is entirely invented and must fail.'}]}))
  with self.assertRaises(ValueError):self.run_media()
 def test_F04_only_selected_domain_routes(self):
  with patch.object(m.socket,'gethostname',return_value='cumulus1'),patch.object(m,'ROOT',self.root),patch.object(m,'analyze',return_value='legacy') as old:
   (self.root/'config').mkdir();(self.root/'config/fleet-media.enabled').touch()
   p=dict(self.payload,action='analyze',domain='pedagogy');self.assertEqual(m.dispatch(p),'legacy');old.assert_called_once()
if __name__=='__main__':unittest.main()
