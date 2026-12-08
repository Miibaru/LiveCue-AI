from dataclasses import replace
from threading import Event,Thread
import unittest
from unittest.mock import patch

import test_device_audio as fixtures
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.offline_audio_ingress import OfflineAudioIngress,OfflineAudioDenied
from backend.livecue.security.device_audio import DeviceAudioFrame,encode_device_audio,PCM_BYTES
from backend.livecue.security.pairing import DeviceScope,PairingRegistry
from backend.livecue.domain.engines import LLMEngine
from backend.livecue.providers.fakes import FakeLLMProvider


class OfflineAudioIngressTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.DeviceAudioGateTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups);self.fx.connect()
        self.provider=FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA)
        self.session=EngineSession('synthetic-session',SimulationRegistry(llm=(self.provider,)));self.addCleanup(self.session.stop)
        self.session.resume();self.clock=[100.0];self.ingress=OfflineAudioIngress(self.session,self.fx.registry,clock=lambda:self.clock[0])
        self.addCleanup(self.ingress.close)
    def tearDown(self):self.fx.tearDown();self.assertEqual(self.provider.calls,0)
    def frame(self,index=0,**changes):
        snapshot=self.session.snapshot()
        return replace(DeviceAudioFrame(self.fx.connection.connection_id,'synthetic-session',f'frame-{index}','stream-1',index+1,index*1600,
            snapshot.config_revision,snapshot.context_revision,snapshot.epoch,b'\0'*PCM_BYTES),**changes)
    def start(self,frame=None,expected=None,**kwargs):
        return self.ingress.start_synthetic(self.fx.gate,frame or self.frame(),expected or self.session.snapshot(),self.fx.token(),user_confirmed=True,**kwargs)
    def push(self,frame=None,token=None):
        return self.ingress.push_synthetic(self.fx.gate,encode_device_audio(frame or self.frame()),token or self.fx.token())
    def pop(self,token=None):return self.ingress.pop_synthetic(self.fx.gate,token or self.fx.token())
    def assert_empty_inactive(self):
        status=self.ingress.status();self.assertFalse(status.active);self.assertEqual(status.buffer.queued_frames,0)

    def test_default_no_admission_and_explicit_local_start_required(self):
        self.assert_empty_inactive()
        with self.assertRaises(OfflineAudioDenied):self.push()
        with self.assertRaises(OfflineAudioDenied):self.ingress.start_synthetic(self.fx.gate,self.frame(),self.session.snapshot(),self.fx.token())
        self.start();self.push();self.assertEqual(self.pop(),self.frame());self.assertIsNone(self.pop())

    def test_stale_paused_and_closed_sessions_cannot_start(self):
        initial=self.session.snapshot();frame=self.frame();self.session.update_context(expected_revision=1)
        with self.assertRaises(OfflineAudioDenied):self.start(frame,initial)
        with self.assertRaises(OfflineAudioDenied):self.start()
        self.session.stop()
        with self.assertRaises(OfflineAudioDenied):self.start()
        self.assert_empty_inactive()

    def test_frame_revision_must_match_trusted_expected_snapshot(self):
        for changes in ({'epoch':1},{'config_revision':2},{'session_id':'other-session'},{'connection_id':'b'*32}):
            with self.assertRaises(OfflineAudioDenied):self.start(self.frame(**changes))
        self.assert_empty_inactive()

    def test_control_only_scope_cannot_start_audio(self):
        other=fixtures.DeviceAudioGateTests();other.setUp();self.addCleanup(other.doCleanups);other.connect(frozenset({DeviceScope.CONTROL}))
        ingress=OfflineAudioIngress(self.session,other.registry,clock=lambda:100.0);self.addCleanup(ingress.close)
        frame=self.frame(connection_id=other.connection.connection_id)
        with self.assertRaises(OfflineAudioDenied):ingress.start_synthetic(other.gate,frame,self.session.snapshot(),other.token(),user_confirmed=True)

    def test_foreign_registry_cannot_start(self):
        other=PairingRegistry(clock=lambda:100.0);self.addCleanup(other.close)
        ingress=OfflineAudioIngress(self.session,other);self.addCleanup(ingress.close)
        with self.assertRaises(OfflineAudioDenied):ingress.start_synthetic(self.fx.gate,self.frame(),self.session.snapshot(),self.fx.token(),user_confirmed=True)

    def test_start_does_not_enqueue_and_status_is_not_live_capture_proof(self):
        status=self.start();self.assertTrue(status.active);self.assertEqual(status.buffer.queued_frames,0)
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],0);self.assertFalse(hasattr(status,'microphone_active'))

    def test_exact_retry_after_pop_is_not_requeued_or_heartbeat(self):
        frame=self.frame();self.start(frame);receipt=self.push(frame);self.pop();self.clock[0]=109
        self.assertIs(self.push(frame),receipt);self.assertEqual(self.ingress.status().buffer.queued_frames,0)
        self.clock[0]=110;self.ingress.poll_synthetic(self.fx.token());self.assert_empty_inactive()
        self.assertEqual(self.ingress.status().reason,'input_timeout')

    def test_new_audio_refreshes_timeout_and_pop_does_not(self):
        self.start();self.push();self.clock[0]=109;self.push(self.frame(1));self.clock[0]=118;self.pop()
        self.assertTrue(self.ingress.poll_synthetic(self.fx.token()).active)
        self.clock[0]=119;self.ingress.poll_synthetic(self.fx.token());self.assert_empty_inactive()

    def test_revoke_blocks_pop_and_discards_pending_pcm(self):
        self.start();self.push();self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True)
        with self.assertRaises(OfflineAudioDenied):self.pop()
        self.assert_empty_inactive()

    def test_expiry_blocks_pop_and_discards_pending_pcm(self):
        self.start();self.push();self.fx.clock[0]=110
        with self.assertRaises(OfflineAudioDenied):self.pop()
        self.assert_empty_inactive()

    def test_lan_off_poll_discards_even_without_new_frame(self):
        self.start();self.push();self.fx.registry.set_lan_permission(False,user_confirmed=True)
        self.assertFalse(self.ingress.poll_synthetic(self.fx.token()).active);self.assert_empty_inactive()

    def test_gate_close_poll_discards_pending_pcm(self):
        self.start();self.push();self.fx.gate.close();self.ingress.poll_synthetic(self.fx.token());self.assert_empty_inactive()

    def test_pause_context_and_stop_changes_block_delivery(self):
        for mutation in ('pause','context','stop'):
            session=EngineSession('synthetic-session',SimulationRegistry());self.addCleanup(session.stop);session.resume()
            ingress=OfflineAudioIngress(session,self.fx.registry,clock=lambda:100.0);self.addCleanup(ingress.close)
            seed=self.frame(stream_id=f'stream-{mutation}',request_id=f'frame-{mutation}',sequence={'pause':1,'context':2,'stop':3}[mutation])
            ingress.start_synthetic(self.fx.gate,seed,session.snapshot(),self.fx.token(),user_confirmed=True)
            ingress.push_synthetic(self.fx.gate,encode_device_audio(seed),self.fx.token())
            if mutation=='context':session.update_context(expected_revision=1)
            else:getattr(session,mutation)()
            with self.assertRaises(OfflineAudioDenied):ingress.pop_synthetic(self.fx.gate,self.fx.token())
            self.assertFalse(ingress.status().active);self.assertEqual(ingress.status().buffer.queued_frames,0)

    def test_cancelled_push_and_pop_discard_pending_pcm(self):
        self.start();self.push();cancel=self.fx.token();cancel.cancel()
        with self.assertRaises(OfflineAudioDenied):self.pop(cancel)
        self.assert_empty_inactive()

    def test_final_registry_guard_is_rechecked_inside_session_fence(self):
        self.start();original=self.session.commit_local_if_current
        def revoke(*args):
            self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True)
            return original(*args)
        with patch.object(self.session,'commit_local_if_current',side_effect=revoke):
            with self.assertRaises(OfflineAudioDenied):self.push()
        self.assert_empty_inactive();self.assertEqual(self.fx.gate.metadata()['recorded_count'],1)

    def test_session_change_between_metadata_and_mutation_discards(self):
        self.start();original=self.fx.gate.record
        def change(*args):
            ack=original(*args);self.session.pause();return ack
        with patch.object(self.fx.gate,'record',side_effect=change):
            with self.assertRaises(OfflineAudioDenied):self.push()
        self.assert_empty_inactive()

    def test_heartbeat_at_exact_ten_seconds_discards(self):
        self.start();self.push();self.clock[0]=110
        with self.assertRaises(OfflineAudioDenied):self.pop()
        self.assert_empty_inactive();self.assertEqual(self.ingress.status().reason,'input_timeout')

    def test_broken_backward_and_nonfinite_clock_fail_closed(self):
        for value in (99,float('nan'),float('inf'),True):
            ingress=OfflineAudioIngress(self.session,self.fx.registry,clock=lambda:self.clock[0]);self.addCleanup(ingress.close)
            self.clock[0]=100;ingress.start_synthetic(self.fx.gate,self.frame(),self.session.snapshot(),self.fx.token(),user_confirmed=True)
            self.clock[0]=value;self.assertFalse(ingress.poll_synthetic(self.fx.token()).active)
            self.assertEqual(ingress.status().reason,'clock_invalid')

    def test_sample_gap_and_overflow_fail_closed(self):
        self.start();self.push()
        with self.assertRaises(OfflineAudioDenied):self.push(self.frame(2,sequence=2))
        self.assert_empty_inactive()
        self.start(self.frame(stream_id='stream-2',sequence=3))
        for i in range(50):self.push(self.frame(i,stream_id='stream-2',sequence=i+3,request_id=f'new-{i}'))
        with self.assertRaises(OfflineAudioDenied):self.push(self.frame(50,stream_id='stream-2',sequence=53,request_id='new-50'))
        self.assert_empty_inactive()

    def test_bad_syntax_alone_does_not_discard_authenticated_stream(self):
        self.start();self.push()
        with self.assertRaises(OfflineAudioDenied):self.ingress.push_synthetic(self.fx.gate,b'bad',self.fx.token())
        self.assertEqual(self.ingress.status().buffer.queued_frames,1)

    def test_stop_requires_new_stream_and_close_is_terminal(self):
        self.start();self.push();self.ingress.stop_synthetic();self.assert_empty_inactive()
        with self.assertRaises(OfflineAudioDenied):self.start()
        self.start(self.frame(stream_id='stream-2',sequence=2,request_id='new-start'));self.ingress.close()
        with self.assertRaises(OfflineAudioDenied):self.start(self.frame(stream_id='stream-3'))

    def test_revoke_waits_for_pop_already_inside_registry_fence(self):
        self.start();self.push();entered=Event();release=Event();revoked=Event();results=[];errors=[]
        original=self.ingress._buffer.pop_synthetic
        def blocked(*args):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args)
        def pop():
            try:results.append(self.pop())
            except Exception as exc:errors.append(type(exc).__name__)
        def revoke():self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True);revoked.set()
        with patch.object(self.ingress._buffer,'pop_synthetic',side_effect=blocked):
            worker=Thread(target=pop);worker.start();revoker=None
            try:
                self.assertTrue(entered.wait(2));revoker=Thread(target=revoke);revoker.start()
                self.assertFalse(revoked.wait(.03));release.set()
            finally:
                release.set();worker.join(4)
                if revoker is not None:revoker.join(4)
        self.assertFalse(worker.is_alive());self.assertFalse(revoker.is_alive());self.assertEqual(errors,[])
        self.assertEqual(len(results),1);self.assertTrue(revoked.is_set())
        self.ingress.poll_synthetic(self.fx.token());self.assert_empty_inactive()


if __name__=='__main__':unittest.main()
