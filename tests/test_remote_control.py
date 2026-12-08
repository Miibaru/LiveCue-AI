from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from threading import Event,Thread
import unittest
from unittest.mock import patch

import test_device_messages as fixtures
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.remote_control import OfflineControlDispatcher,RemoteDispatchDenied
from backend.livecue.domain.engines import LLMEngine
from backend.livecue.providers.fakes import FakeLLMProvider
from backend.livecue.security.device_messages import OfflineMessageGate
from backend.livecue.security.pairing import PairingRegistry


class RemoteControlTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.DeviceMessageTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.provider=FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA)
        self.session=EngineSession('synthetic-session',SimulationRegistry(llm=(self.provider,)))
        self.addCleanup(self.session.stop);self.dispatcher=OfflineControlDispatcher(self.session,self.fx.registry)
    def tearDown(self):
        self.assertEqual(self.provider.calls,0);self.fx.tearDown()
    def wire(self,action='session.resume',*,sequence=1,request_id='request-1',expected=None,settings=None):
        state=expected or self.session.snapshot()
        payload=dict(action=action,expected={key:getattr(state,key) for key in ('config_revision','context_revision','epoch')})
        if settings is not None:payload['settings']=settings
        return json.dumps(dict(protocol_version=1,type='control.command',connection_id=self.fx.connection.connection_id,
            session_id='synthetic-session',request_id=request_id,sequence=sequence,payload=payload)).encode()
    def dispatch(self,wire=None,token=None):return self.dispatcher.dispatch(self.fx.gate,wire or self.wire(),token or self.fx.token())
    def reconnect(self):
        self.fx.gate.close();self.fx.connection=self.fx.open_connection()
        self.fx.gate=OfflineMessageGate(self.fx.registry,self.fx.connection,'synthetic-session');self.addCleanup(self.fx.gate.close)
    def final_interruption(self,mutation):
        original=self.session.apply_remote_control
        def wrapped(*args,**kwargs):
            guard=kwargs['before_commit'];calls=[]
            def interrupted():
                calls.append(True)
                if len(calls)==2:mutation()
                return guard()
            kwargs['before_commit']=interrupted
            return original(*args,**kwargs)
        return patch.object(self.session,'apply_remote_control',side_effect=wrapped)

    def test_resume_changes_simulation_without_provider_admission(self):
        result=self.dispatch();self.assertEqual(result.status,'completed');self.assertFalse(result.snapshot.paused)
        self.assertEqual(self.session.snapshot(),result.snapshot)

    def test_exact_retry_executes_only_once(self):
        wire=self.wire()
        with patch.object(self.session,'apply_control',wraps=self.session.apply_control) as apply:
            result=self.dispatch(wire);self.assertIs(self.dispatch(wire),result);self.assertEqual(apply.call_count,1)

    def test_reconnect_and_new_dispatcher_reuse_session_outcome(self):
        expected=self.session.snapshot();wire=self.wire(expected=expected)
        with patch.object(self.session,'apply_control',wraps=self.session.apply_control) as apply:
            result=self.dispatch(wire);self.reconnect();self.dispatcher=OfflineControlDispatcher(self.session,self.fx.registry)
            retry=self.wire(expected=expected);self.assertNotEqual(wire,retry)
            self.assertIs(self.dispatch(retry),result);self.assertEqual(apply.call_count,1)

    def test_reconnect_same_request_changed_payload_is_denied(self):
        result=self.dispatch();self.reconnect();current=self.session.snapshot()
        with self.assertRaises(RemoteDispatchDenied):self.dispatch(self.wire('session.pause'))
        self.assertEqual(self.session.snapshot(),current);self.assertEqual(result.status,'completed')

    def test_old_ack_is_historical_and_does_not_republish_current_state(self):
        wire=self.wire();result=self.dispatch(wire);self.session.update_context(expected_revision=1)
        current=self.session.snapshot();self.assertIs(self.dispatch(wire),result)
        self.assertNotEqual(result.snapshot,current);self.assertEqual(self.session.snapshot(),current)

    def test_stale_command_is_rejected_and_never_retried(self):
        wire=self.wire();self.session.update_context(expected_revision=1);current=self.session.snapshot()
        with patch.object(self.session,'apply_control',wraps=self.session.apply_control) as apply:
            result=self.dispatch(wire);self.assertEqual(result.status,'rejected');self.assertIs(self.dispatch(wire),result)
            self.assertEqual(apply.call_count,0);self.assertEqual(self.session.snapshot(),current)

    def test_authenticated_stale_stop_closes_bound_session(self):
        wire=self.wire('session.stop');self.session.update_context(expected_revision=1)
        self.assertEqual(self.dispatch(wire).status,'completed');self.assertTrue(self.session.snapshot().closed)

    def test_closed_session_rejects_resume_but_preserves_prior_outcome(self):
        wire=self.wire();result=self.dispatch(wire);self.session.stop()
        self.assertIs(self.dispatch(wire),result)
        self.assertEqual(self.dispatch(self.wire(sequence=2,request_id='request-2')).status,'rejected')
        self.assertTrue(self.session.snapshot().closed)

    def test_stt_and_cloud_llm_settings_are_independent_and_not_call_permission(self):
        stt=self.session.snapshot().settings.stt
        llm=dict(provider='gemini',model='synthetic-model',revision='fixed',device='cloud')
        result=self.dispatch(self.wire('llm.set',settings=llm));self.assertEqual(result.status,'completed')
        self.assertEqual(result.snapshot.settings.stt,stt);self.assertEqual(result.snapshot.settings.llm.provider,LLMEngine.GEMINI)
        stt_wire=dict(provider='openvino_whisper',model='whisper-base',revision='fixed',device='CPU')
        result2=self.dispatch(self.wire('stt.set',sequence=2,request_id='request-2',settings=stt_wire))
        self.assertEqual(result2.snapshot.settings.llm,result.snapshot.settings.llm)
        self.assertEqual(result2.snapshot.settings.stt.device,'CPU');self.assertTrue(result2.snapshot.paused)

    def test_invalid_json_and_noncontrol_message_do_not_record(self):
        subscription=json.loads(self.wire());subscription.update(type='results.subscribe',payload=dict(events=['session.state']))
        for wire in (b'bad json',json.dumps(subscription).encode()):
            with self.assertRaises(RemoteDispatchDenied):self.dispatch(wire)
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],0);self.assertTrue(self.session.snapshot().paused)

    def test_same_named_foreign_registry_cannot_dispatch(self):
        other=PairingRegistry(clock=lambda:100.0);self.addCleanup(other.close)
        dispatcher=OfflineControlDispatcher(self.session,other)
        with self.assertRaises(RemoteDispatchDenied):dispatcher.dispatch(self.fx.gate,self.wire(),self.fx.token())
        self.assertTrue(self.session.snapshot().paused)

    def test_other_session_and_connection_claims_are_denied(self):
        for key,value in (('session_id','other-session'),('connection_id','0'*32)):
            body=json.loads(self.wire());body[key]=value
            with self.assertRaises(RemoteDispatchDenied):self.dispatch(json.dumps(body).encode())
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],0)

    def test_cancel_before_admission_leaves_no_execution_record(self):
        token=self.fx.token();token.cancel()
        with self.assertRaises(RemoteDispatchDenied):self.dispatch(token=token)
        self.assertEqual(len(self.session._remote_controls),0);self.assertEqual(self.fx.gate.metadata()['recorded_count'],0)

    def test_revoke_after_metadata_cannot_reuse_ack_as_permission(self):
        original=self.fx.gate.record
        def record(*args):
            ack=original(*args);self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True);return ack
        with patch.object(self.fx.gate,'record',side_effect=record):
            with self.assertRaises(RemoteDispatchDenied):self.dispatch()
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],1)
        self.assertEqual(len(self.session._remote_controls),0);self.assertTrue(self.session.snapshot().paused)

    def test_final_cancel_discards_without_applying(self):
        token=self.fx.token()
        with self.final_interruption(token.cancel):result=self.dispatch(token=token)
        self.assertEqual(result.status,'discarded');self.assertTrue(self.session.snapshot().paused)

    def test_final_revoke_discards_without_applying(self):
        with self.final_interruption(lambda:self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True)):
            result=self.dispatch()
        self.assertEqual(result.status,'discarded');self.assertTrue(self.session.snapshot().paused)

    def test_final_expiry_discards_without_applying(self):
        with self.final_interruption(lambda:self.fx.clock.__setitem__(0,110.0)):result=self.dispatch()
        self.assertEqual(result.status,'discarded');self.assertTrue(self.session.snapshot().paused)

    def test_final_lan_off_discards_without_applying(self):
        with self.final_interruption(lambda:self.fx.registry.set_lan_permission(False,user_confirmed=True)):result=self.dispatch()
        self.assertEqual(result.status,'discarded');self.assertTrue(self.session.snapshot().paused)

    def test_failure_before_mutation_is_unconfirmed_and_not_automatically_retried(self):
        wire=self.wire()
        with patch.object(self.session,'apply_control',side_effect=OSError('synthetic sensitive error')) as apply:
            result=self.dispatch(wire);self.assertIs(self.dispatch(wire),result);self.assertEqual(apply.call_count,1)
        self.assertEqual(result.status,'unconfirmed');self.assertTrue(self.session.snapshot().paused)
        self.assertNotIn('sensitive',repr(result))

    def test_failure_after_mutation_is_unconfirmed_and_not_reexecuted(self):
        wire=self.wire();original=self.session.apply_control
        def failed(*args,**kwargs):original(*args,**kwargs);raise OSError('synthetic sensitive error')
        with patch.object(self.session,'apply_control',side_effect=failed) as apply:
            result=self.dispatch(wire);self.assertIs(self.dispatch(wire),result);self.assertEqual(apply.call_count,1)
        self.assertEqual(result.status,'unconfirmed');self.assertFalse(self.session.snapshot().paused)
        self.assertIsNone(result.snapshot)

    def test_ledger_capacity_has_reserved_terminal_stop(self):
        self.session.MAX_REMOTE_CONTROLS=2
        self.dispatch();self.dispatch(self.wire('session.pause',sequence=2,request_id='request-2'))
        with self.assertRaises(RemoteDispatchDenied):self.dispatch(self.wire(sequence=3,request_id='request-3'))
        # Metadata for the rejected command exists; next sequence is four.
        self.assertEqual(self.dispatch(self.wire('session.stop',sequence=4,request_id='request-4')).status,'completed')
        self.assertEqual(len(self.session._remote_controls),3);self.assertTrue(self.session.snapshot().closed)

    def test_parallel_exact_retry_applies_once(self):
        wire=self.wire()
        with patch.object(self.session,'apply_control',wraps=self.session.apply_control) as apply,ThreadPoolExecutor(max_workers=8) as executor:
            results=list(executor.map(lambda _:self.dispatch(wire),range(8)))
        self.assertEqual(apply.call_count,1);self.assertTrue(all(result is results[0] for result in results))

    def test_revoke_waits_for_control_already_inside_registry_fence(self):
        entered=Event();release=Event();revoked=Event();result=[];errors=[];original=self.session.apply_control
        def blocked(*args,**kwargs):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args,**kwargs)
        def execute():
            try:result.append(self.dispatch())
            except Exception as exc:errors.append(type(exc).__name__)
        def revoke():
            self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True);revoked.set()
        with patch.object(self.session,'apply_control',side_effect=blocked):
            worker=Thread(target=execute);worker.start();revoker=None
            try:
                self.assertTrue(entered.wait(2));revoker=Thread(target=revoke);revoker.start()
                self.assertFalse(revoked.wait(.03));release.set()
            finally:
                release.set();worker.join(4)
                if revoker is not None:revoker.join(4)
        self.assertFalse(worker.is_alive());self.assertFalse(revoker.is_alive());self.assertEqual(errors,[])
        self.assertEqual(result[0].status,'completed');self.assertTrue(revoked.is_set())
        self.assertFalse(self.session.snapshot().paused)
        with self.assertRaises(RemoteDispatchDenied):self.dispatch(self.wire('session.pause',sequence=2,request_id='request-2'))

    def test_cached_outcome_still_requires_current_permission(self):
        wire=self.wire();self.dispatch(wire);self.fx.clock[0]=110
        with self.assertRaises(RemoteDispatchDenied):self.dispatch(wire)


if __name__=='__main__':unittest.main()
