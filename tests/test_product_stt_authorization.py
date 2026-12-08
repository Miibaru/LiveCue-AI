"""Counterfeit reviewed records, temporary metadata ledger and fake callbacks."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3,tempfile,threading,unittest
from unittest.mock import patch
from backend.livecue.security.product_stt_authorization import (ProductSTTSpec,ReviewedProductSTTGrant,
    ProductSTTUseLedger,ProductSTTExecutionBroker,ProductSTTDenied,RESOURCE_SHA256,LIMITS,PURPOSE)
from backend.livecue.security.cpu_probe_authorization import ReviewedCPUApproval,CPUExecutionSpec,CPU_RESOURCE_SHA256
from backend.livecue.providers.product_stt_contract import PreparedLocalSTTRequest
from backend.livecue.providers.contracts import Identity,AudioSegment,Cancellation
from backend.livecue.domain.engines import STTSettings
from backend.livecue.workers.whisper_cpu_fence import PROBE_PCM
ROOT=Path(__file__).resolve().parents[1]

class Clock:
    def __init__(self,value):self.value=value
    def __call__(self):return self.value

class ProductSTTAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='product-stt-auth-',dir=ROOT/'.work');self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name).resolve()/'product.sqlite3';self.ledger=ProductSTTUseLedger(self.path)
        self.wall=Clock(1000);self.mono=Clock(100);self.runtime=object();self.current=True;self.request_current=True
        self.spec=ProductSTTSpec('a'*64,'b'*64,'d'*64,'synthetic-registration')
        self.record=ReviewedProductSTTGrant('product-stt-synthetic',self.spec,990,1400,True)
        self.available=self.record;self.owner=ThreadPoolExecutor(1);self.addCleanup(self.owner.shutdown)
    def call(self,fn,*args):return self.owner.submit(fn,*args).result(4)
    def broker(self,**values):
        options=dict(resolve_grant=lambda key:self.available,is_runtime_current=lambda identity:self.current and identity is self.runtime,
            is_request_current=lambda identity:self.request_current,clock=self.wall,monotonic_clock=self.mono)
        options.update(values);return ProductSTTExecutionBroker(self.ledger,**options)
    def reserve(self,b=None):
        b=b or self.broker();token=Cancellation(160,self.mono)
        permit=self.call(b.reserve,self.record.grant_id,self.spec,self.runtime,token);return b,permit,token
    def start(self):
        b,p,t=self.reserve();self.call(b.begin_session,p,self.spec.model_binding_sha256,lambda:'fake-start');return b,p,t
    def scope(self,n=1,pcm=PROBE_PCM,**values):
        options=dict(source_sha256=self.spec.source_sha256,inputs_sha256=self.spec.inputs_sha256,
            resources_sha256=RESOURCE_SHA256,registration_id=self.spec.registration_id);options.update(values)
        return PreparedLocalSTTRequest(Identity('product-session',1,1,1,'r'+str(n)),STTSettings(device='CPU'),
            AudioSegment('s'+str(n),0,pcm),Cancellation(self.mono.value+5,self.mono),**options)
    def rows(self):
        with closing(sqlite3.connect(str(self.path))) as db:
            self.assertEqual(db.execute('PRAGMA quick_check').fetchone()[0],'ok')
            return db.execute('SELECT requests,pcm_bytes FROM product_stt_grants').fetchall(),db.execute('SELECT request_sha,pcm_bytes FROM product_stt_requests').fetchall()
    def denied(self,code,fn,*args):
        with self.assertRaises(ProductSTTDenied) as error:self.call(fn,*args)
        if code is not None:self.assertEqual(error.exception.code,code)
        return error.exception
    def test_default_no_resolver_or_current_callbacks_never_opens_database(self):
        for broker in (ProductSTTExecutionBroker(),ProductSTTExecutionBroker(self.ledger)):
            self.denied('not_authorized',broker.reserve,self.record.grant_id,self.spec,self.runtime,Cancellation(160,self.mono))
        self.assertFalse(self.path.exists())
        for value in (True,{},'approved'):
            with self.assertRaises(ProductSTTDenied):ProductSTTExecutionBroker(resolve_grant=value)
    def test_cpu_probe_record_and_wrong_purpose_do_not_authorize_product_session(self):
        self.available=ReviewedCPUApproval('cpu-old',CPUExecutionSpec('a'*64,'b'*64,CPU_RESOURCE_SHA256,'d'*64),990,1400,True)
        self.denied('not_authorized',self.broker().reserve,self.record.grant_id,self.spec,self.runtime,Cancellation(160,self.mono))
        for change in ({'purpose':'one-observed-local-cpu-probe'},{'grant_id':'cpu-old'},{'user_confirmed':1}):
            with self.assertRaises(ProductSTTDenied):replace(self.record,**change)
        self.assertFalse(self.path.exists())
    def test_resource_budget_is_fixed_immutable_and_not_an_actual_trial(self):
        self.assertEqual((LIMITS['root_launches'],LIMITS['model_loads'],LIMITS['requests']),(1,1,2))
        self.assertEqual((LIMITS['session_seconds'],LIMITS['request_seconds']),(60,5))
        with self.assertRaises(TypeError):LIMITS['requests']=3
        with self.assertRaises(ProductSTTDenied):replace(self.spec,resource_sha256='0'*64)
    def test_session_consumed_before_starter_and_start_can_happen_once(self):
        b,p,t=self.reserve();self.assertEqual(self.rows(),([(0,0)],[]));calls=[]
        def start():
            self.assertTrue(b.status['durable_consumption']);self.assertEqual(self.rows()[0],[(0,0)]);calls.append(1);return 'fake'
        self.assertEqual(self.call(b.begin_session,p,self.spec.model_binding_sha256,start),'fake')
        self.denied('state',b.begin_session,p,self.spec.model_binding_sha256,start);self.assertEqual(calls,[1])
    def test_duplicate_grant_new_broker_is_spent_even_if_no_starter_ran(self):
        self.reserve();self.denied('spent',self.broker().reserve,self.record.grant_id,self.spec,self.runtime,Cancellation(160,self.mono))
        self.assertEqual(self.rows(),([(0,0)],[]))
    def test_wrong_spec_runtime_token_or_grant_confirmation_rejected_without_consumption(self):
        for field in ('source_sha256','inputs_sha256','model_binding_sha256','registration_id'):
            spec=replace(self.spec,**{field:'e'*64 if field!='registration_id' else 'other'})
            self.denied('invalid',self.broker().reserve,self.record.grant_id,spec,self.runtime,Cancellation(160,self.mono))
        self.denied('stale',self.broker().reserve,self.record.grant_id,self.spec,object(),Cancellation(160,self.mono))
        self.denied('invalid',self.broker().reserve,self.record.grant_id,self.spec,self.runtime,Cancellation(160,Clock(100)))
        self.available=replace(self.record,user_confirmed=False)
        self.denied('not_authorized',self.broker().reserve,self.record.grant_id,self.spec,self.runtime,Cancellation(160,self.mono))
        self.assertFalse(self.path.exists())
    def test_unstarted_expired_short_approval_or_extended_session_budget_denied(self):
        for start,end in ((1001,1400),(990,1000),(990,1059)):
            self.available=replace(self.record,starts_at=start,expires_at=end)
            self.denied(None,self.broker().reserve,self.record.grant_id,self.spec,self.runtime,Cancellation(160,self.mono))
        self.available=self.record
        self.denied('invalid',self.broker().reserve,self.record.grant_id,self.spec,self.runtime,Cancellation(161,self.mono))
        self.assertFalse(self.path.exists())
    def test_original_permit_model_binding_and_owner_thread_required(self):
        b,p,t=self.reserve();calls=[]
        self.denied('state',b.begin_session,replace(p),self.spec.model_binding_sha256,lambda:calls.append(1))
        self.denied('state',b.begin_session,p,'e'*64,lambda:calls.append(1))
        with self.assertRaises(ProductSTTDenied):b.begin_session(p,self.spec.model_binding_sha256,lambda:calls.append(1))
        with ThreadPoolExecutor(1) as other:
            with self.assertRaises(ProductSTTDenied):other.submit(b.begin_session,p,self.spec.model_binding_sha256,lambda:calls.append(1)).result(3)
        self.assertEqual(calls,[])
    def test_two_original_requests_charge_before_callback_and_third_is_denied(self):
        b,p,t=self.start();calls=[]
        for n in (1,2):
            scope=self.scope(n)
            def request():self.assertEqual(self.rows()[0],[(n,n*32000)]);calls.append(n);return 'fake-result'
            self.assertEqual(self.call(b.begin_request,p,scope,request),'fake-result')
            self.assertTrue(self.call(b.finish_request,p,scope))
        self.denied('budget',b.begin_request,p,self.scope(3),lambda:calls.append(3))
        self.assertEqual(calls,[1,2]);self.assertEqual(self.rows()[0],[(2,64000)]);self.assertTrue(t._event.is_set())
    def test_duplicate_request_and_failure_never_refund_consumed_budget(self):
        b,p,t=self.start();scope=self.scope();self.call(b.begin_request,p,scope,lambda:None);self.call(b.finish_request,p,scope)
        self.denied('spent',b.begin_request,p,scope,lambda:self.fail('replayed starter'))
        self.assertEqual(self.rows()[0],[(1,32000)])
    def test_bad_pcm_or_source_metadata_denied_before_request_charge(self):
        b,p,t=self.start()
        for scope in (self.scope(pcm=b'\0\0'*16000),self.scope(source_sha256='e'*64),self.scope(registration_id='other')):
            self.denied(None,b.begin_request,p,scope,lambda:self.fail('bad starter'))
        self.assertEqual(self.rows(),([(0,0)],[]))
    def test_one_active_request_has_no_pending_queue_or_nested_reentry(self):
        b,p,t=self.start();scope=self.scope();self.call(b.begin_request,p,scope,lambda:None)
        self.denied('state',b.begin_request,p,self.scope(2),lambda:self.fail('second active request'))
        self.assertFalse(self.call(b.finish_request,p,self.scope()))
        self.assertTrue(self.call(b.finish_request,p,scope));self.assertEqual(self.rows()[0],[(1,32000)])
    def test_request_cancellation_after_callback_blocks_finish_but_keeps_charge(self):
        b,p,t=self.start();scope=self.scope();self.call(b.begin_request,p,scope,lambda:scope._token.cancel())
        self.assertFalse(self.call(b.finish_request,p,scope));self.assertTrue(t._event.is_set());self.assertEqual(self.rows()[0],[(1,32000)])
    def test_exact_request_deadline_discards_at_finish(self):
        b,p,t=self.start();scope=self.scope();self.call(b.begin_request,p,scope,lambda:None);self.mono.value=105
        self.assertFalse(self.call(b.finish_request,p,scope));self.assertEqual(self.rows()[0],[(1,32000)])
    def test_changed_request_context_discards_at_finish_without_refund(self):
        b,p,t=self.start();scope=self.scope();self.call(b.begin_request,p,scope,lambda:None)
        self.request_current=False;self.assertFalse(self.call(b.finish_request,p,scope));self.assertEqual(self.rows()[0],[(1,32000)])
    def test_revocation_runtime_invalidation_and_exact_session_expiry_block_start(self):
        for kind in ('revoke','runtime','deadline'):
            self.available=replace(self.record,grant_id='product-stt-'+kind);self.record=self.available
            self.current=True;self.mono.value=100;b,p,t=self.reserve()
            if kind=='revoke':self.available=None
            elif kind=='runtime':self.current=False
            else:self.mono.value=160
            self.denied(None,b.begin_session,p,self.spec.model_binding_sha256,lambda:self.fail('late start'))
            self.assertTrue(t._event.is_set())
    def test_request_current_callback_cancellation_rechecked_before_starter(self):
        b,p,t=self.start();scope=self.scope()
        def changed(identity):scope._token.cancel();return True
        b._request_current=changed
        self.denied('stale',b.begin_request,p,scope,lambda:self.fail('cancelled request started'))
        self.assertEqual(self.rows()[0],[(0,0)])
    def test_starter_errors_are_sanitized_and_no_automatic_retry(self):
        b,p,t=self.reserve()
        def fail():raise RuntimeError('synthetic-private-marker')
        error=self.denied('starter_failed',b.begin_session,p,self.spec.model_binding_sha256,fail)
        self.assertNotIn('synthetic-private-marker',str(error));self.assertEqual(self.rows()[0],[(0,0)])
        self.denied('state',b.begin_session,p,self.spec.model_binding_sha256,lambda:self.fail('retry'))
    def test_request_starter_error_is_charged_and_cancels_session(self):
        b,p,t=self.start()
        def fail():raise RuntimeError('synthetic-private-marker')
        self.denied('starter_failed',b.begin_request,p,self.scope(),fail)
        self.assertEqual(self.rows()[0],[(1,32000)]);self.assertTrue(t._event.is_set())
    def test_close_is_terminal_signal_only_without_budget_refund(self):
        b,p,t=self.start();self.assertTrue(self.call(b.close,p));self.assertFalse(self.call(b.close,p))
        self.assertTrue(t._event.is_set());self.assertEqual(self.rows()[0],[(0,0)])
    def test_independent_connections_cannot_overcharge_two_request_budget(self):
        self.ledger.consume(self.record,1000)
        def charge(n):
            try:ProductSTTUseLedger(self.path).charge(self.record,str(n)*64,32000);return 'charged'
            except ProductSTTDenied as error:return error.code
        with ThreadPoolExecutor(3) as threads:results=list(threads.map(charge,(1,2,3)))
        self.assertEqual(sorted(results),['budget','charged','charged']);self.assertEqual(self.rows()[0],[(2,64000)])
    def test_session_commit_then_lost_reply_is_spent_and_unconfirmed(self):
        b=self.broker();original=self.ledger.consume
        def lost(record,now):original(record,now);raise ProductSTTDenied('storage')
        with patch.object(self.ledger,'consume',lost):
            self.denied('storage',b.reserve,self.record.grant_id,self.spec,self.runtime,Cancellation(160,self.mono))
        self.assertIsNone(b.status['durable_consumption']);self.assertEqual(self.rows()[0],[(0,0)])
        self.denied('spent',self.broker().reserve,self.record.grant_id,self.spec,self.runtime,Cancellation(160,self.mono))
    def test_request_commit_then_lost_reply_keeps_charge_and_never_calls_starter(self):
        b,p,t=self.start();original=self.ledger.charge
        def lost(record,key,size):original(record,key,size);raise ProductSTTDenied('storage')
        with patch.object(self.ledger,'charge',lost):self.denied('storage',b.begin_request,p,self.scope(),lambda:self.fail('ambiguous charge started'))
        self.assertIsNone(b.status['confirmed_requests']);self.assertEqual(self.rows()[0],[(1,32000)]);self.assertTrue(t._event.is_set())
    def test_session_cancel_during_commit_cannot_issue_permit(self):
        b=self.broker();token=Cancellation(160,self.mono);original=self.ledger.consume
        def cancel(record,now):original(record,now);token.cancel()
        with patch.object(self.ledger,'consume',cancel):self.denied('expired',b.reserve,self.record.grant_id,self.spec,self.runtime,token)
        self.assertEqual(self.rows()[0],[(0,0)]);self.assertIsNone(b._permit)
    def test_context_revoked_during_request_charge_prevents_starter(self):
        b,p,t=self.start();original=self.ledger.charge
        def revoke(record,key,size):original(record,key,size);self.request_current=False
        with patch.object(self.ledger,'charge',revoke):self.denied('stale',b.begin_request,p,self.scope(),lambda:self.fail('revoked request started'))
        self.assertEqual(self.rows()[0],[(1,32000)])
    def test_starter_reentry_cannot_create_or_finalize_nested_operations(self):
        b,p,t=self.reserve();calls=[]
        def starter():
            try:b.begin_session(p,self.spec.model_binding_sha256,lambda:calls.append('nested'))
            except ProductSTTDenied as error:self.assertEqual(error.code,'owner')
            else:self.fail('Nested session starter allowed')
            calls.append('outer')
        self.call(b.begin_session,p,self.spec.model_binding_sha256,starter);self.assertEqual(calls,['outer'])
        scope=self.scope()
        def request():
            try:b.finish_request(p,scope)
            except ProductSTTDenied as error:self.assertEqual(error.code,'owner')
            else:self.fail('Callback finalized its own request')
        self.call(b.begin_request,p,scope,request);self.assertTrue(self.call(b.finish_request,p,scope))
    def test_event_loop_owner_is_rejected_without_native_wakeup_socket(self):
        from tests.memory_asgi import run
        b=self.broker()
        async def reserve():return b.reserve(self.record.grant_id,self.spec,self.runtime,Cancellation(160,self.mono))
        with self.assertRaises(ProductSTTDenied) as error:self.call(lambda:run(reserve()))
        self.assertEqual(error.exception.code,'owner');self.assertFalse(self.path.exists())
    def test_spec_mutated_inside_current_callback_cannot_reach_ledger_or_starter(self):
        def current(identity):object.__setattr__(self.spec,'source_sha256','e'*64);return True
        b=self.broker(is_runtime_current=current)
        self.denied('stale',b.reserve,self.record.grant_id,self.spec,self.runtime,Cancellation(160,self.mono))
        self.assertFalse(self.path.exists())
    def test_wrong_request_clock_domain_is_not_rewrapped_to_broker_clock(self):
        b,p,t=self.start();clock=Clock(100)
        scope=PreparedLocalSTTRequest(Identity('s',1,1,1,'r'),STTSettings(device='CPU'),AudioSegment('s',0,PROBE_PCM),
            Cancellation(105,clock),source_sha256=self.spec.source_sha256,inputs_sha256=self.spec.inputs_sha256,
            resources_sha256=RESOURCE_SHA256,registration_id=self.spec.registration_id)
        self.denied('invalid',b.begin_request,p,scope,lambda:self.fail('Clock domain replaced'))
        self.assertEqual(self.rows()[0],[(0,0)])
    def test_storage_error_is_sanitized_and_stays_fail_closed(self):
        b=self.broker();token=Cancellation(160,self.mono)
        with patch('sqlite3.connect',side_effect=OSError('synthetic-private-db-marker')):
            error=self.denied('storage',b.reserve,self.record.grant_id,self.spec,self.runtime,token)
        self.assertNotIn('synthetic-private-db-marker',str(error));self.assertTrue(token._event.is_set());self.assertIsNone(b.status['durable_consumption'])
    def test_ledger_capacity_does_not_evict_or_refund_previous_grant(self):
        self.ledger.MAX_GRANTS=1;self.ledger.consume(self.record,1000)
        with self.assertRaises(ProductSTTDenied) as error:self.ledger.consume(replace(self.record,grant_id='product-stt-other'),1000)
        self.assertEqual(error.exception.code,'budget');self.assertEqual(self.rows()[0],[(0,0)])

if __name__=='__main__':unittest.main()
