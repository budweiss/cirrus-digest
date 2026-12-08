"""Synthetic fixtures only: local-only opt-in, provenance, failures and qualification."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from alopecia_agent import semantic_memory as sm, notebook as n, research as r

MODEL_SHA='a'*64

class SemanticTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.folder=Path(self.tmp.name)
        self.reranker=patch.object(sm,'reranker_digest',return_value='c'*64);self.reranker.start();self.addCleanup(self.reranker.stop)
        self.record={'step_id':'step-one','hypothesis':'Synthetic offline hypothesis',
                     'comparison':'Prior saved observation','created':'2026-12-08'}
        self.index={'version':1,'model_digest':MODEL_SHA,'dimension':2,
                    'collection':'alopecia_notebook_v1_'+MODEL_SHA[:16]+'_2',
                    'hashes':{'step-one':sm.digest(self.record)}}
    def qualify(self):
        report={'passed':True,'split':'heldout','threshold':0.8,'model_digest':MODEL_SHA,
                'implementation_sha256':sm.implementation_digest(),'reranker_sha256':'c'*64}
        sm.write_json(self.folder/'benchmark.json',report)
        sm.write_json(self.folder/'qualification.json',{'enabled':True,'version':1,'threshold':0.8,
                      'model_digest':MODEL_SHA,'reranker_sha256':'c'*64,'benchmark_sha256':sm.digest(report)})
    def test_disabled_never_contacts_any_model(self):
        with patch.object(sm,'call') as call:
            self.assertEqual(sm.lookup([self.record],'query',0,self.folder)[1]['status'],'disabled')
            call.assert_not_called()
    def test_unknown_and_modified_records_are_rejected(self):
        good={'payload':{'step_id':'step-one','sha256':sm.digest(self.record)},'score':0.9}
        unknown={'payload':{'step_id':'missing','sha256':'x'},'score':1.0}
        stale={'payload':{'step_id':'step-one','sha256':'old'},'score':1.0}
        with patch.object(sm,'model_digest',return_value=MODEL_SHA),patch.object(sm,'embed',return_value=[[1.,0.]]),patch.object(sm,'call',return_value={'result':{'points':[unknown,stale,good,good]}}):
            self.assertEqual(sm.candidates([self.record],'query',self.index),[{'step_id':'step-one','score':0.9}])
            changed=dict(self.record,hypothesis='Modified since indexing')
            self.assertEqual(sm.candidates([changed],'query',self.index),[])
    def test_threshold_abstention_and_service_failure(self):
        self.qualify()
        with patch.object(sm,'model_digest',return_value=MODEL_SHA),patch.object(sm,'refresh',return_value=self.index),patch.object(sm,'ranked_candidates',return_value=[{'step_id':'step-one','score':0.79}]) as candidates:
            self.assertEqual(sm.lookup([self.record],'query',0,self.folder)[1]['status'],'abstained')
            candidates.return_value=[{'step_id':'step-one','score':0.9}]
            records,meta=sm.lookup([self.record],'query',0,self.folder)
            self.assertEqual(records,[self.record]);self.assertEqual(meta['status'],'matched')
            candidates.side_effect=TimeoutError('PRIVATE CONTENT MUST NOT ESCAPE')
            records,meta=sm.lookup([self.record],'query',0,self.folder)
            self.assertEqual(records,[]);self.assertEqual(meta['reason'],'local_service_unavailable')
            self.assertNotIn('PRIVATE',json.dumps(meta))
    def test_model_and_evidence_drift_fail_closed(self):
        self.qualify()
        with patch.object(sm,'model_digest',return_value='b'*64),patch.object(sm,'refresh') as refresh:
            self.assertEqual(sm.lookup([self.record],'query',0,self.folder)[1]['status'],'unavailable')
            refresh.assert_not_called()
        with patch.object(sm,'implementation_digest',return_value='changed'),patch.object(sm,'call') as call:
            self.assertEqual(sm.lookup([self.record],'query',0,self.folder)[1]['reason'],'qualification_evidence_mismatch')
            call.assert_not_called()
    def test_incremental_index_sends_no_notebook_text_to_qdrant(self):
        sm.write_json(self.folder/'index.json',self.index)
        changed=dict(self.record,hypothesis='Private updated text')
        with patch.object(sm,'model_digest',return_value=MODEL_SHA),patch.object(sm,'embed',return_value=[[1.,0.]]) as embed,patch.object(sm,'call',return_value={}) as call:
            index=sm.refresh([changed],self.folder)
            payload=call.call_args.args[2]
            self.assertEqual(set(payload['points'][0]['payload']),{'step_id','sha256'})
            self.assertNotIn('Private updated text',json.dumps(payload))
            self.assertEqual(index['hashes']['step-one'],sm.digest(changed))
            sm.refresh([changed],self.folder);embed.assert_called_once()
    def test_large_refresh_and_duplicate_ids_refused(self):
        with patch.object(sm,'model_digest',return_value=MODEL_SHA),patch.object(sm,'embed') as embed:
            with self.assertRaises(sm.Unavailable):sm.refresh([self.record]*2,self.folder)
            with self.assertRaises(sm.Unavailable):sm.refresh([dict(self.record,step_id='s%d'%i) for i in range(9)],self.folder)
            embed.assert_not_called()
    def test_tampered_collection_never_receives_a_write(self):
        index=dict(self.index, collection='unrelated_collection')
        sm.write_json(self.folder/'index.json', index)
        with patch.object(sm,'model_digest',return_value=MODEL_SHA),patch.object(sm,'embed') as embed,patch.object(sm,'call') as call:
            with self.assertRaises(sm.Unavailable):sm.refresh([dict(self.record,hypothesis='changed')],self.folder)
            call.assert_not_called();embed.assert_not_called()
    def test_removed_step_deletes_only_its_owned_point(self):
        index=copy.deepcopy(self.index);index['hashes']['old-step']='b'*64
        sm.write_json(self.folder/'index.json',index)
        with patch.object(sm,'model_digest',return_value=MODEL_SHA),patch.object(sm,'call',return_value={}) as call:
            updated=sm.refresh([self.record],self.folder)
            self.assertEqual(set(updated['hashes']),{'step-one'})
            self.assertEqual(len(call.call_args.args[2]['points']),1)
            self.assertEqual(call.call_args.args[1],'/collections/'+self.index['collection']+'/points/delete?wait=true')
    def test_invalid_embeddings_cannot_be_indexed(self):
        for vectors in ([[float('nan'),0]], [[1,0],[1]], []):
            with patch.object(sm,'call',return_value={'embeddings':vectors}):
                with self.assertRaises(sm.Unavailable):sm.embed(['query'],'search_query: ')
    def test_calibration_alone_cannot_enable_search(self):
        self.qualify()
        report=json.loads((self.folder/'benchmark.json').read_text());report['split']='calibration'
        sm.write_json(self.folder/'benchmark.json',report)
        policy=json.loads((self.folder/'qualification.json').read_text());policy['benchmark_sha256']=sm.digest(report)
        sm.write_json(self.folder/'qualification.json',policy)
        with patch.object(sm,'call') as call:
            self.assertEqual(sm.lookup([self.record],'query',0,self.folder)[1]['status'],'unavailable')
            call.assert_not_called()

    def test_reranker_requires_verified_offline_output(self):
        from types import SimpleNamespace
        row={'step_id':'step-one','score':.9}
        valid={'scores':[.8],'network_disabled':True,'model_sha256':'c'*64}
        with patch.object(sm,'candidates',return_value=[row]),patch.object(sm.subprocess,'run') as run:
            run.return_value=SimpleNamespace(returncode=0,stdout=json.dumps(valid))
            self.assertEqual(sm.ranked_candidates([self.record],'query',self.index),[dict(row,score=.8)])
            self.assertEqual(run.call_args.kwargs['timeout'],15)
            for changes in ({'network_disabled':False},{'model_sha256':'wrong'},{'scores':[]},{'scores':[float('nan')]},{'scores':[True]}):
                run.return_value=SimpleNamespace(returncode=0,stdout=json.dumps(dict(valid,**changes)))
                with self.assertRaises(sm.Unavailable):sm.ranked_candidates([self.record],'query',self.index)
            run.return_value=SimpleNamespace(returncode=1,stdout='private failure')
            with self.assertRaisesRegex(sm.Unavailable,'^local_reranker_failed$'):
                sm.ranked_candidates([self.record],'query',self.index)

    def test_no_external_endpoints_or_redirects(self):
        with self.assertRaises(sm.Unavailable):sm.call('https://example.com','/x',{'text':'private'})
        with self.assertRaises(sm.Unavailable):sm.NoRedirect().redirect_request(None,None,302,None,None,'https://example.com')
        with patch.object(sm.socket,'gethostname',return_value='other'),patch.object(sm,'call') as call:
            with self.assertRaises(sm.Unavailable):sm.model_digest()
            call.assert_not_called()
    def test_memory_requires_local_optin_and_preserves_keyword_and_empty(self):
        with patch.object(r,'STATE',self.folder),patch.object(n,'config',return_value={'concepts':{},'source_sites':[]}),patch.object(n,'avenue_index',return_value={}),patch.object(n,'steps',return_value=[self.record]),patch.object(sm,'lookup',return_value=([self.record],{'status':'matched'})) as lookup:
            self.assertEqual(n.memory('no literal match')['steps'],[])
            lookup.assert_not_called()
            baseline=n.memory('Synthetic');local=n.memory('Synthetic',local_semantic=True)
            self.assertEqual(baseline,local);lookup.assert_not_called()
            n.memory('',local_semantic=True);lookup.assert_not_called()
            result=n.memory('no literal match',local_semantic=True)
            self.assertEqual(result['steps'][0]['step_id'],'step-one')
            self.assertEqual(result['retrieval']['status'],'matched')
            self.assertLessEqual(len(json.dumps(result)),n.MEMORY_CHAR_CAP)
            self.assertEqual(n.memory('no literal match',offset=10,local_semantic=True)['steps'],[])

if __name__=='__main__':unittest.main()
