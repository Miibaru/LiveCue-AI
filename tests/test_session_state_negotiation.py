"""Connection-scoped state versions: memory gates/fake cloud only, no IO."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
import json,time,unittest
from unittest.mock import patch
import test_remote_control as fixtures
from backend.livecue.application.api_control_worker import APIControlWorker,APIControlDenied
from backend.livecue.application.synthetic_session_publication import SyntheticSessionStatePublisher,SessionPublicationDenied
from backend.livecue.application.session_state_v2 import SessionStateVersion,CloudTransferSnapshot
from backend.livecue.application.mobile_probe_pipeline import MobileProbePipeline
from backend.livecue.application.remote_control import OfflineControlDispatcher
from backend.livecue.security.device_json import decode_device_json,encode_device_json,DeviceJSONError
from backend.livecue.security.device_messages import OfflineMessageGate,DeviceMessageDenied
from backend.livecue.security.device_audio import DeviceAudioFrame,encode_device_audio
from backend.livecue.security.pairing import DeviceScope
from backend.livecue.security.credentials import WindowsCredentialStore
from backend.livecue.providers.contracts import Cancellation


class FakeCloud:
    def __init__(self):self.value=True;self.revision=0;self.calls=0;self.lifetime=Cancellation(time.monotonic()+30,time.monotonic)
    def read(self,expected,cancellation,consume):
        self.calls+=1
        if cancellation.cancelled:raise ValueError('cancelled')
        return consume(CloudTransferSnapshot(self.value and not expected.paused and not expected.closed,self.revision,self.lifetime))
    def change(self):
        self.lifetime.cancel();self.revision+=1;self.lifetime=Cancellation(time.monotonic()+30,time.monotonic)


class StateNegotiationTests(unittest.TestCase):
    def setUp(self):
        for target in ('socket.socket','socket.create_connection','socket.getaddrinfo','subprocess.run'):
            guard=patch(target,side_effect=AssertionError('memory only'));guard.start();self.addCleanup(guard.stop)
        guard=patch.object(WindowsCredentialStore,'_api',side_effect=AssertionError('no key IO'))
        guard.start();self.addCleanup(guard.stop)
    def new(self,*,enabled=True,allow=True,scopes=None,pipeline=False,access=None):
        fx=fixtures.RemoteControlTests();fx.setUp()
        def cleanup_fx():fx.doCleanups();fx.tearDown()
        self.addCleanup(cleanup_fx)
        if pipeline:
            source=MobileProbePipeline(enabled=True,user_confirmed=True);self.addCleanup(source.close)
            fx.session=source.session;fx.dispatcher=OfflineControlDispatcher(fx.session,fx.fx.registry)
        else:source=None
        if access is not None:
            fx.session=access.session;fx.dispatcher=OfflineControlDispatcher(fx.session,fx.fx.registry)
        fx.fx.gate.close()
        if scopes is not None:
            fx.fx.registry.revoke_device(fx.fx.credential.device_id,user_confirmed=True)
            offer=fx.fx.registry.open_window(fx.fx.fingerprint,scopes,user_confirmed=True)
            pending=fx.fx.registry.request_pairing(offer.offer_id,offer.challenge,'synthetic-new',scopes,fx.fx.fingerprint)
            fx.fx.credential=fx.fx.registry.approve(pending,user_confirmed=True,token_ttl=10)
        with patch('backend.livecue.security.pairing.secrets.token_hex',return_value='a'*32):fx.fx.connection=fx.fx.open_connection()
        fx.fx.gate=OfflineMessageGate(fx.fx.registry,fx.fx.connection,fx.session.snapshot().session_id)
        self.addCleanup(fx.fx.gate.close)
        pub=SyntheticSessionStatePublisher(fx.session,fx.fx.registry,synthetic_mode=True,clock=lambda:100.)
        cloud=FakeCloud();worker=APIControlWorker(fx.dispatcher,fx.fx.gate,publication=pub,
            session_state_v2=enabled,cloud_transfer=cloud.read if access is None else access.with_cloud_transfer,mobile_pipeline=source)
        def cleanup():worker.close();self.assertTrue(worker.wait_stopped(3));pub.close()
        self.addCleanup(cleanup)
        if allow:pub.allow(user_confirmed=True)
        return fx,pub,worker,cloud,source
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('memory worker timeout')
    def outcome(self,worker,ticket):return self.until(lambda:worker.take(ticket))
    def start(self,worker):
        worker.start();self.assertEqual(self.outcome(worker,worker.authorize()).status,'authorized')
    def wire(self,fx,sequence=1,choice=None):
        payload={'events':['session.state']}
        if choice is not None:payload['session_state_version']=choice
        return json.dumps(dict(protocol_version=1,type='results.subscribe',connection_id=fx.fx.connection.connection_id,
            session_id=fx.session.snapshot().session_id,request_id='state-'+str(sequence),sequence=sequence,payload=payload)).encode()
    def deliver(self,worker):
        self.assertTrue(worker.request_state_delivery());self.until(lambda:worker.metadata()['state_ready'])
        delivery=worker.take_state_delivery();self.assertIsNotNone(delivery)
        return delivery.wire
    def test_off_and_unannounced_choice_remain_exact_fixed_v1_without_reading_cloud(self):
        expected=(b'{"closed":false,"config_revision":1,"connection_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
            b'"context_revision":1,"epoch":1,"paused":true,"policy_revision":1,"protocol_version":1,'
            b'"publication_sequence":1,"request_id":"state-1","request_sequence":1,"session_id":"synthetic-session",'
            b'"synthetic":true,"type":"session.state"}')
        for choice in (None,2,3):
            fx,pub,worker,cloud,_=self.new(enabled=False);self.start(worker)
            self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,choice=choice))).status,'completed')
            self.assertEqual(self.deliver(worker),expected);self.assertEqual(cloud.calls,0)
            self.assertIsNone(worker._state_negotiation)
    def test_first_sync_choices_and_late_hints_never_change_version(self):
        for first in (None,1,2,3,-1,0,2**63-1):
            fx,pub,worker,cloud,_=self.new();self.start(worker)
            for sequence,choice in enumerate((first,2,1,3),1):
                self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,sequence,choice))).status,'completed')
                result=json.loads(self.deliver(worker));version=2 if first==2 else 1
                self.assertEqual(result['protocol_version'],version);self.assertEqual(len(result),15 if version==2 else 14)
                self.assertLessEqual(len(json.dumps(result).encode()),1024)
                if version==2:self.assertIs(result['cloud_transfer'],False)
                self.assertEqual(worker._state_negotiation.state,'LOCKED_'+str(version))
            self.assertEqual(cloud.calls,8 if first==2 else 0)
    def test_first_control_locks_v1_without_double_execution(self):
        fx,pub,worker,cloud,_=self.new();self.start(worker)
        self.assertEqual(self.outcome(worker,worker.submit(fx.wire())).status,'completed')
        self.assertEqual(fx.session.snapshot().epoch,2)
        self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,2,2))).status,'completed')
        self.assertEqual(json.loads(self.deliver(worker))['protocol_version'],1);self.assertEqual(cloud.calls,0)
        self.assertEqual(fx.fx.gate.metadata()['last_sequence'],2)
    def test_first_audio_locks_v1_through_original_audio_scope_and_pipeline(self):
        scopes=frozenset({DeviceScope.CONTROL,DeviceScope.RESULTS,DeviceScope.AUDIO})
        fx,pub,worker,cloud,pipeline=self.new(scopes=scopes,pipeline=True);fx.session.resume();self.start(worker)
        state=fx.session.snapshot()
        frame=DeviceAudioFrame(connection_id=fx.fx.connection.connection_id,session_id=state.session_id,
            request_id='audio-1',stream_id='stream',sequence=1,config_revision=state.config_revision,
            context_revision=state.context_revision,epoch=state.epoch,start_sample=0,pcm16=b'\0'*3200)
        self.assertEqual(self.outcome(worker,worker.submit(encode_device_audio(frame))).status,'completed')
        self.assertEqual(pipeline.frames,1);self.assertEqual(pipeline.segments,0)
        self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,2,2))).status,'completed')
        self.assertEqual(json.loads(self.deliver(worker))['protocol_version'],1);self.assertEqual(cloud.calls,0)
    def test_canonical_choice_and_changed_replay_are_not_same_message(self):
        for original,target in ((1,2),(2,1),(3,2)):
            fx,pub,worker,cloud,_=self.new();self.start(worker)
            first=self.wire(fx,choice=original);changed=self.wire(fx,choice=target)
            for wire in (first,changed):self.assertEqual(decode_device_json(encode_device_json(decode_device_json(wire))),decode_device_json(wire))
            self.assertNotEqual(decode_device_json(first).message.payload,decode_device_json(changed).message.payload)
            self.assertEqual(self.outcome(worker,worker.submit(first)).status,'completed');self.deliver(worker)
            first_ack=fx.fx.gate.record(decode_device_json(first).message,fx.fx.token())
            self.assertIs(first_ack,fx.fx.gate.record(decode_device_json(first).message,fx.fx.token()))
            with self.assertRaises(DeviceMessageDenied):fx.fx.gate.record(decode_device_json(changed).message,fx.fx.token())
            self.assertEqual(fx.fx.gate.metadata()['last_sequence'],1)
            select=worker._state_negotiation.choose
            with patch.object(worker._state_negotiation,'choose',wraps=select) as choose:
                self.assertEqual(self.outcome(worker,worker.submit(changed)).status,'denied')
                self.assertEqual(choose.call_count,0)
            self.assertEqual(cloud.calls,2 if original==2 else 0)
    def test_schema_types_scope_and_extra_keys_stay_strict(self):
        fx,pub,worker,cloud,_=self.new()
        for choice in (True,False,'2',2.0,[],{},None):
            row=json.loads(self.wire(fx));row['payload']['session_state_version']=choice
            with self.assertRaises(DeviceJSONError):decode_device_json(json.dumps(row).encode())
        for events in (['question.result'],['interview.suggestion'],['session.state','question.result']):
            row=json.loads(self.wire(fx,choice=2));row['payload']['events']=events
            with self.assertRaises(DeviceJSONError):decode_device_json(json.dumps(row).encode())
        row=json.loads(self.wire(fx,choice=2));row['payload']['cloud_transfer']=True
        with self.assertRaises(DeviceJSONError):decode_device_json(json.dumps(row).encode())
        wire=self.wire(fx,choice=2).replace(b'"session_state_version": 2',b'"session_state_version":2,"session_state_version":1')
        with self.assertRaises(DeviceJSONError):decode_device_json(wire)
        self.assertEqual(worker._state_negotiation.state,'UNDECIDED');self.assertEqual(fx.fx.gate.metadata()['last_sequence'],0)
    def test_local_publisher_permission_and_results_scope_are_required_before_selection(self):
        for options in ({'allow':False},{'scopes':frozenset({DeviceScope.CONTROL})}):
            fx,pub,worker,cloud,_=self.new(**options);self.start(worker)
            select=worker._state_negotiation.choose
            with patch.object(worker._state_negotiation,'choose',wraps=select) as choose:
                self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,choice=2))).status,'denied')
                self.assertEqual(choose.call_count,0)
            self.assertIsNone(worker.take_state_delivery());self.assertEqual(cloud.calls,0)
            self.assertEqual(fx.fx.gate.metadata()['last_sequence'],0)
    def test_expired_revoked_foreign_connection_and_cancelled_frames_never_select(self):
        for kind in ('expired','revoked','foreign','cancelled'):
            fx,pub,worker,cloud,_=self.new();wire=self.wire(fx,choice=2)
            if kind=='expired':fx.fx.clock[0]+=11
            if kind=='revoked':fx.fx.registry.revoke_device(fx.fx.credential.device_id,user_confirmed=True)
            if kind=='foreign':
                row=json.loads(wire);row['connection_id']='b'*32;wire=json.dumps(row).encode()
            token=fx.fx.token()
            if kind=='cancelled':token.cancel()
            with ThreadPoolExecutor(1) as pool,patch.object(worker._state_negotiation,'choose',wraps=worker._state_negotiation.choose) as choose:
                with self.assertRaises(SessionPublicationDenied):pool.submit(pub.prepare,fx.fx.gate,wire,token,
                    negotiation=worker._state_negotiation,cloud_transfer=cloud.read).result(3)
                self.assertEqual(choose.call_count,0)
            self.assertEqual(worker._state_negotiation.state,'UNDECIDED');self.assertEqual(cloud.calls,0)
    def test_context_race_discards_only_request_and_selection_stays_locked(self):
        fx,pub,worker,cloud,_=self.new();self.start(worker);release=pub.release;changed=[False]
        def race(*a,**k):
            if not changed[0]:changed[0]=True;fx.session.update_context(expected_revision=fx.session.snapshot().context_revision)
            return release(*a,**k)
        with patch.object(pub,'release',side_effect=race):
            self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,choice=2))).status,'discarded')
        self.assertEqual(worker._state_negotiation.state,'LOCKED_2');self.assertIsNone(worker.take_state_delivery())
        self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,2,1))).status,'completed')
        self.assertEqual(json.loads(self.deliver(worker))['protocol_version'],2)

    def test_prepare_transient_cloud_snapshot_and_cancellation_races_do_not_close_link(self):
        from backend.livecue.application.session_state_v2 import CloudTransferChanged
        for kind in ('expired','snapshot','typed_reader','cancel'):
            with self.subTest(kind=kind):
                fx,pub,worker,cloud,_=self.new();read=cloud.read;once=[False]
                def race(expected,cancellation,consume):
                    if not once[0]:
                        once[0]=True
                        if kind=='expired':cloud.lifetime=Cancellation(100.,lambda:100.)
                        if kind=='snapshot':fx.session.update_context(expected_revision=expected.context_revision)
                        if kind=='typed_reader':raise CloudTransferChanged()
                        if kind=='cancel':
                            cancellation.cancel();return consume(CloudTransferSnapshot(False,0,cloud.lifetime))
                    return read(expected,cancellation,consume)
                worker._cloud_transfer=race;self.start(worker)
                self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,choice=2))).status,'discarded')
                self.assertFalse(worker.metadata()['state_failed']);self.assertFalse(worker.metadata()['closing'])
                self.assertEqual(pub.metadata()['issued_requests'],0);self.assertEqual(pub.metadata()['publication_sequence'],0)
                self.assertEqual(worker._state_negotiation.state,'LOCKED_2');cloud.change()
                self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,2,1))).status,'completed')
                self.assertEqual(json.loads(self.deliver(worker))['protocol_version'],2)

    def test_prepare_authority_policy_session_and_untyped_errors_remain_fatal(self):
        from backend.livecue.application.session_state_v2 import CloudTransferChanged
        from backend.livecue.security.policy import PolicyDenied
        for kind in ('policy','scope','session','snapshot_session','wrong_type','string_reason','policy_race','policy_replaced','revocation_race','stop_race'):
            with self.subTest(kind=kind):
                fx,pub,worker,cloud,_=self.new(allow=kind!='policy',scopes=frozenset({DeviceScope.CONTROL}) if kind=='scope' else None)
                wire=self.wire(fx,choice=2)
                if kind=='snapshot_session':
                    with fx.session._lock:fx.session._snapshot=replace(fx.session.snapshot(),session_id='foreign-session')
                if kind=='session':
                    row=json.loads(wire);row['session_id']='foreign-session';wire=json.dumps(row).encode()
                if kind in ('wrong_type','string_reason','policy_race','policy_replaced','revocation_race','stop_race'):
                    def bad(expected,cancellation,consume):
                        if kind=='wrong_type':return consume(SimpleNamespace(value=True,revision=0,lifetime=cloud.lifetime))
                        if kind=='string_reason':raise PolicyDenied('cloud_state_changed')
                        if kind=='policy_race':pub.disable()
                        if kind=='policy_replaced':pub.allow(user_confirmed=True)
                        if kind=='revocation_race':fx.fx.registry.revoke_device(fx.fx.credential.device_id,user_confirmed=True)
                        if kind=='stop_race':fx.session.stop()
                        raise CloudTransferChanged()
                    worker._cloud_transfer=bad
                self.start(worker)
                self.assertEqual(self.outcome(worker,worker.submit(wire)).status,'denied')
                self.assertTrue(worker.metadata()['state_failed']);self.assertTrue(worker.metadata()['closing'])
                self.assertEqual(pub.metadata()['issued_requests'],0);self.assertEqual(pub.metadata()['publication_sequence'],0)
    def test_stop_during_release_closes_selection_discards_wire_and_executes_stop(self):
        fx,pub,worker,cloud,_=self.new();self.start(worker);entered=Event();leave=Event();release=pub.release
        def hold(*a,**k):entered.set();leave.wait(2);return release(*a,**k)
        with patch.object(pub,'release',side_effect=hold):
            state=worker.submit(self.wire(fx,choice=2));self.assertTrue(entered.wait(1))
            try:
                stop=worker.submit(fx.wire('session.stop',sequence=2,request_id='stop'))
                self.assertEqual(worker._state_negotiation.state,'CLOSED')
            finally:leave.set()
            self.assertTrue(self.outcome(worker,stop).terminal);self.assertEqual(self.outcome(worker,state).status,'discarded')
        self.assertIsNone(worker.take_state_delivery());self.assertTrue(fx.session.snapshot().closed)
    def test_reconnect_gets_new_undecided_selection_and_does_not_reuse_old_lease(self):
        fx,pub,worker,cloud,_=self.new();self.start(worker)
        self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,choice=2))).status,'completed');self.deliver(worker)
        old=fx.fx.connection.connection_id;worker.close();self.assertTrue(worker.wait_stopped(3))
        self.assertEqual(worker._state_negotiation.state,'CLOSED')
        fx.reconnect();self.assertNotEqual(fx.fx.connection.connection_id,old)
        pub2=SyntheticSessionStatePublisher(fx.session,fx.fx.registry,synthetic_mode=True,clock=lambda:100.)
        new=APIControlWorker(fx.dispatcher,fx.fx.gate,publication=pub2,session_state_v2=True,cloud_transfer=cloud.read)
        def cleanup():new.close();self.assertTrue(new.wait_stopped(3));pub2.close()
        self.addCleanup(cleanup);self.assertEqual(new._state_negotiation.state,'UNDECIDED')
        pub2.allow(user_confirmed=True);self.start(new)
        self.assertEqual(self.outcome(new,new.submit(self.wire(fx))).status,'completed')
        self.assertEqual(json.loads(self.deliver(new))['protocol_version'],1)
    def test_cloud_consent_change_between_prepare_release_and_transport_handoff_is_blocked(self):
        for at in ('prepare','slot'):
            fx,pub,worker,cloud,_=self.new();self.start(worker);release=pub.release
            def change(*a,**k):cloud.change();return release(*a,**k)
            if at=='prepare':
                with patch.object(pub,'release',side_effect=change):
                    self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,choice=2))).status,'discarded')
                self.assertIsNone(worker.take_state_delivery())
            else:
                self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,choice=2))).status,'completed')
                self.assertTrue(worker.request_state_delivery());self.until(lambda:worker.metadata()['state_ready'])
                cloud.change();self.assertIsNone(worker.take_state_delivery())
                self.assertTrue(worker.metadata()['state_failed'])
    def test_cloud_bool_only_no_keys_usage_models_or_provider_calls(self):
        for value in (True,False):
            fx,pub,worker,cloud,_=self.new();cloud.value=value;fx.session.resume();self.start(worker)
            self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,choice=2))).status,'completed')
            wire=self.deliver(worker);row=json.loads(wire);self.assertIs(row['cloud_transfer'],value)
            for marker in (b'key',b'model',b'usage',b'tokens',b'remaining',b'Z9X8'):self.assertNotIn(marker,wire)
            self.assertEqual(fx.provider.calls,0)
    def test_constructor_flag_is_literal_and_needs_complete_explicit_reader_and_publisher(self):
        fx,pub,worker,cloud,_=self.new(enabled=False)
        for options in ({'session_state_v2':1},{'session_state_v2':'true'},
                {'session_state_v2':True,'publication':pub},
                {'session_state_v2':True,'cloud_transfer':cloud.read}):
            with self.assertRaises(APIControlDenied):APIControlWorker(fx.dispatcher,fx.fx.gate,**options)
        self.assertIsNone(worker._state_negotiation)
        with patch.dict('os.environ',{'LIVECUE_SESSION_STATE_V2':'true','SESSION_STATE_V2':'1'}):
            cold=APIControlWorker(fx.dispatcher,fx.fx.gate,publication=pub,cloud_transfer=cloud.read)
            self.addCleanup(cold.close);self.assertIsNone(cold._state_negotiation)
            self.assertFalse(cold.state_v2_advertisement_ready());self.assertEqual(cloud.calls,0)

    def assert_prepare_cloud_rejected_without_issuance(self, cloud_value):
        fx,pub,worker,_,_=self.new();token=fx.fx.token()
        counters=('issued_requests','publication_sequence','pending')
        before={key:pub.metadata()[key] for key in counters}
        self.assertEqual(before,dict(issued_requests=0,publication_sequence=0,pending=False))
        def invalid_cloud(expected,cancellation,issue):return issue(cloud_value)
        with ThreadPoolExecutor(1) as pool:
            with self.assertRaises(SessionPublicationDenied):
                pool.submit(pub.prepare,fx.fx.gate,self.wire(fx,choice=2),token,
                    negotiation=worker._state_negotiation,cloud_transfer=invalid_cloud).result(3)
        # The authenticated gate retains its replay receipt; publication must not issue anything.
        self.assertEqual({key:pub.metadata()[key] for key in counters},before)

    def test_prepare_rejects_non_cloud_snapshot_without_request_or_sequence_increase(self):
        # A duck-typed object would pass a lifetime-only check; require the actual DTO.
        lifetime=Cancellation(time.monotonic()+30,time.monotonic)
        self.assert_prepare_cloud_rejected_without_issuance(SimpleNamespace(value=True,revision=0,lifetime=lifetime))

    def test_prepare_rejects_cancelled_cloud_lifetime_without_request_or_sequence_increase(self):
        lifetime=Cancellation(time.monotonic()+30,time.monotonic);lifetime.cancel()
        self.assert_prepare_cloud_rejected_without_issuance(CloudTransferSnapshot(True,0,lifetime))

    def test_v2_publisher_rechecks_scope_policy_snapshot_and_cancellation_at_release(self):
        for kind in ('revoke','expire','policy','snapshot','cancel'):
            fx,pub,worker,cloud,_=self.new();token=fx.fx.token()
            with ThreadPoolExecutor(1) as pool:
                handle=pool.submit(pub.prepare,fx.fx.gate,self.wire(fx,choice=2),token,
                    negotiation=worker._state_negotiation,cloud_transfer=cloud.read).result(3)
                if kind=='revoke':fx.fx.registry.revoke_device(fx.fx.credential.device_id,user_confirmed=True)
                if kind=='expire':fx.fx.clock[0]+=11
                if kind=='policy':pub.disable()
                if kind=='snapshot':fx.session.update_context(expected_revision=fx.session.snapshot().context_revision)
                if kind=='cancel':token.cancel()
                with self.assertRaises(SessionPublicationDenied):pool.submit(pub.release,handle,token).result(3)
            self.assertFalse(pub.metadata()['pending']);self.assertIsNone(worker.take_state_delivery())

    def test_v2_does_not_bypass_queue_bound_or_reserved_stop(self):
        fx,pub,worker,cloud,_=self.new();self.start(worker)
        entered=Event();leave=Event();current=fx.fx.gate.with_current_access
        def hold(*a,**k):entered.set();leave.wait(2);return current(*a,**k)
        with patch.object(fx.fx.gate,'with_current_access',side_effect=hold):
            worker._wake.set();self.assertTrue(entered.wait(1))
            try:
                for seq in range(1,worker.MAX_PENDING+1):worker.submit(fx.wire('session.pause',sequence=seq,request_id='pause-'+str(seq)))
                with self.assertRaises(APIControlDenied):worker.submit(self.wire(fx,worker.MAX_PENDING+1,2))
                self.assertEqual(worker._state_negotiation.state,'UNDECIDED');self.assertEqual(cloud.calls,0)
                stop=worker.submit(fx.wire('session.stop',sequence=worker.MAX_PENDING+1,request_id='stop'))
                self.assertEqual(worker._state_negotiation.state,'CLOSED')
            finally:leave.set()
            self.assertTrue(self.outcome(worker,stop).terminal)
        self.assertTrue(fx.session.snapshot().closed);self.assertEqual(cloud.calls,0)

    def test_groq_bool_bridge_and_revocation_use_fake_store_without_provider_requests(self):
        import test_groq_session as groq
        access=groq.GroqSession(store=groq.FakeStore(),clock=lambda:100.)
        self.addCleanup(access.close);access.register_key(groq.SYNTHETIC_KEY)
        access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True);access.session.resume()
        fx,pub,worker,cloud,_=self.new(access=access);self.start(worker)
        self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,choice=2))).status,'completed')
        wire=self.deliver(worker);self.assertIs(json.loads(wire)['cloud_transfer'],True)
        for marker in (groq.SYNTHETIC_KEY.encode(),b'Z9X8',access.llm.settings.model.encode(),b'tokens',b'usage'):
            self.assertNotIn(marker,wire)
        self.assertEqual(self.outcome(worker,worker.submit(self.wire(fx,2,2))).status,'completed')
        self.assertTrue(worker.request_state_delivery());self.until(lambda:worker.metadata()['state_ready'])
        access.revoke();self.assertIsNone(worker.take_state_delivery())
        self.assertEqual((access.view().requests,access.view().tokens),(0,0))
