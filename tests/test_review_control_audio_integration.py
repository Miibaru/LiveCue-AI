"""Same-session review dismissal, control, synthetic PCM and worker lifecycle."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
import time
import unittest
from unittest.mock import patch

import test_device_audio as audio_fixtures
import test_material_presentation as review_fixtures
from backend.livecue.application.desktop_controller import DesktopController,DesktopControllerDenied,WorkerPhase
from backend.livecue.application.desktop_status import SessionPhase,RuntimeActivity
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.remote_control import OfflineControlDispatcher,RemoteDispatchDenied
from backend.livecue.application.offline_audio_ingress import OfflineAudioIngress
from backend.livecue.application.engine_session import SessionControl
from backend.livecue.security.device_audio import DeviceAudioFrame,encode_device_audio,PCM_BYTES
from backend.livecue.security.device_messages import OfflineMessageGate
from backend.livecue.security.pairing import DeviceScope


class ReviewControlAudioIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.review=review_fixtures.MaterialPresentationTests();self.review.setUp();self.addCleanup(self.review.doCleanups)
        self.review.seed();self.assertEqual(self.review.flow.run(self.review.ticket(),self.review.token()).status,'completed')
        self.fx=audio_fixtures.DeviceAudioGateTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.fx.connect(frozenset({DeviceScope.CONTROL,DeviceScope.AUDIO}));self.session=self.review.session;self.counter=0
        self.audio=OfflineAudioIngress(self.session,self.fx.registry,clock=lambda:100.0)
        self.remote=OfflineControlDispatcher(self.session,self.fx.registry);self.executor=ThreadPoolExecutor(max_workers=1)
        self.controller=DesktopController(self.session,publish_interval=.05,audio_ingress=self.audio,
            review_projectors=(PresentationCardProjector(self.review.flow),));self.addCleanup(self.cleanup)
        self.controller.start();self.fresh();self.queue_audio();self.until(lambda:self.controller.read().synthetic_audio.active)
        self.expected_calls=self.review.provider.calls
    def cleanup(self):
        self.session.stop()
        if self.controller._thread.is_alive():self.controller._thread.join(3)
        self.assertFalse(self.controller._thread.is_alive());self.audio.close();self.executor.shutdown()
    def tearDown(self):
        self.fx.tearDown();self.review.tearDown();self.assertEqual(self.review.provider.calls,self.expected_calls)
    def execute(self,call,*args,**kwargs):return self.executor.submit(call,*args,**kwargs).result(4)
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            value=predicate()
            if value:return value
            time.sleep(.002)
        self.fail('Synthetic review/control/audio timeout')
    def fresh(self):return self.until(lambda:(v if (v:=self.controller.read().review_cards[0]).fresh else None))
    def queue_audio(self):
        state=self.execute(self.session.snapshot);self.counter+=1
        frame=DeviceAudioFrame(self.fx.connection.connection_id,'synthetic-session',f'audio-{self.counter}',f'stream-{self.counter}',
            self.counter,0,state.config_revision,state.context_revision,state.epoch,b'\0'*PCM_BYTES)
        self.execute(self.audio.start_synthetic,self.fx.gate,frame,state,self.fx.token(),user_confirmed=True)
        self.execute(self.audio.push_synthetic,self.fx.gate,encode_device_audio(frame),self.fx.token())
    def wire(self,action,settings=None):
        state=self.execute(self.session.snapshot);self.counter+=1
        payload=dict(action=action,expected={k:getattr(state,k) for k in ('config_revision','context_revision','epoch')})
        if settings is not None:payload['settings']=settings
        return json.dumps(dict(protocol_version=1,type='control.command',connection_id=self.fx.connection.connection_id,
            session_id='synthetic-session',request_id=f'control-{self.counter}',sequence=self.counter,payload=payload)).encode()
    def dispatch(self,wire):return self.execute(self.remote.dispatch,self.fx.gate,wire,self.fx.token())
    def dismiss(self):return self.controller.post_review_dismiss('presentation',self.fresh().card.identity,user_confirmed=True)
    def dismiss_results(self):return self.until(self.controller.drain_review_dismiss_results)
    def empty_audio(self):
        self.until(lambda:not self.audio.status().active);self.assertEqual(self.audio.status().buffer.queued_frames,0)
    def exited(self):
        self.assertTrue(self.execute(self.controller.wait_stopped,3));view=self.controller.read()
        self.assertEqual(view.worker_phase,WorkerPhase.EXITED);self.assertTrue(view.session_closed_observed)
        self.assertTrue(view.synthetic_audio_cleanup_confirmed);self.assertTrue(view.review_cleanup_confirmed)
        self.assertIsNone(view.review_cards[0].card);self.empty_audio()

    def test_local_stop_cleans_pcm_cards_and_worker(self):
        self.controller.post(SessionControl.STOP,user_confirmed=True);self.exited()
    def test_remote_stop_cleans_pcm_cards_and_worker(self):
        self.assertEqual(self.dispatch(self.wire('session.stop')).status,'completed');self.exited()
    def test_local_dismiss_does_not_stop_active_synthetic_audio(self):
        self.dismiss();self.assertEqual(self.dismiss_results()[0].status,'completed')
        self.assertTrue(self.audio.status().active);self.assertEqual(self.audio.status().buffer.queued_frames,1)
        self.assertEqual(self.review.flow.drafts(),());self.assertEqual(self.controller.read().status.microphone,RuntimeActivity.UNAVAILABLE)
    def test_revoked_remote_scope_drops_pcm_but_does_not_revoke_local_review(self):
        self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True);self.empty_audio()
        with self.assertRaises(RemoteDispatchDenied):self.dispatch(self.wire('session.stop'))
        self.dismiss();self.assertEqual(self.dismiss_results()[0].status,'completed')
        self.controller.post(SessionControl.STOP,user_confirmed=True);self.exited()
    def test_remote_stt_setting_preserves_llm_and_invalidates_audio_and_card(self):
        before=self.controller.read().status.configured_llm
        setting=dict(provider='openvino_whisper',model='whisper-base',revision='fixed',device='CPU')
        self.assertEqual(self.dispatch(self.wire('stt.set',setting)).status,'completed')
        self.until(lambda:self.controller.read().status.configured_stt.device=='CPU');self.empty_audio()
        self.assertEqual(self.controller.read().status.configured_llm,before);self.assertIsNone(self.controller.read().review_cards[0].card)
    def test_reconnect_duplicate_pause_does_not_restore_old_pcm_or_review(self):
        wire=self.wire('session.pause');first=self.dispatch(wire);self.empty_audio();self.fx.gate.close();c=self.fx.credential
        self.fx.connection=self.fx.registry.open_connection(c.token_id,c.token,c.device_id,self.fx.fingerprint)
        self.fx.gate=OfflineMessageGate(self.fx.registry,self.fx.connection,'synthetic-session');self.addCleanup(self.fx.gate.close)
        retry=json.loads(wire);retry.update(connection_id=self.fx.connection.connection_id,sequence=1)
        self.assertIs(self.dispatch(json.dumps(retry).encode()),first);self.assertFalse(self.audio.status().active)
        self.until(lambda:self.controller.read().status.phase is SessionPhase.PAUSED)
        self.assertIsNone(self.controller.read().review_cards[0].card)
    def test_active_dismiss_remote_stop_is_rejected_by_final_session_fence(self):
        entered=Event();release=Event();original=self.review.flow.dismiss_review
        def slow(*args,**kwargs):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args,**kwargs)
        with patch.object(self.review.flow,'dismiss_review',side_effect=slow):
            try:
                self.dismiss();self.assertTrue(entered.wait(2));self.assertEqual(self.dispatch(self.wire('session.stop')).status,'completed')
            finally:release.set()
            self.exited()
        self.assertEqual(self.dismiss_results()[0].status,'rejected');self.assertEqual(len(self.review.flow._drafts),1)
    def test_remote_pause_during_active_dismiss_clears_on_following_poll(self):
        entered=Event();release=Event();original=self.review.flow.dismiss_review
        def slow(*args,**kwargs):
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return original(*args,**kwargs)
        with patch.object(self.review.flow,'dismiss_review',side_effect=slow):
            try:
                self.dismiss();self.assertTrue(entered.wait(2));self.dispatch(self.wire('session.pause'))
            finally:release.set()
            self.assertEqual(self.dismiss_results()[0].status,'rejected')
        self.empty_audio();self.assertIsNone(self.controller.read().review_cards[0].card)
    def test_control_queued_after_command_drain_cannot_republish_card(self):
        entered=Event();release=Event();published=Event();allow_next=Event()
        execute=self.controller._execute_review_dismissals;publish=self.controller._status.publish_current
        def blocked():
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return execute()
        def hold_status():
            result=publish();published.set()
            if not allow_next.wait(3):raise AssertionError('Test release timeout')
            return result
        with (patch.object(self.controller,'_execute_review_dismissals',side_effect=blocked),
                patch.object(self.controller._status,'publish_current',side_effect=hold_status)):
            try:
                self.controller._wake.set();self.assertTrue(entered.wait(2));self.controller.post(SessionControl.PAUSE,user_confirmed=True)
                release.set();self.assertTrue(published.wait(2))
                self.assertIsNone(self.controller.read().review_cards[0].card)
            finally:release.set();allow_next.set()
    def test_remote_state_change_cannot_label_prior_audio_observation_fresh(self):
        entered=Event();release=Event();published=Event();allow_next=Event()
        execute=self.controller._execute_review_dismissals;publish=self.controller._status.publish_current
        def blocked():
            entered.set()
            if not release.wait(3):raise AssertionError('Test release timeout')
            return execute()
        def hold_status():
            result=publish();published.set()
            if not allow_next.wait(3):raise AssertionError('Test release timeout')
            return result
        with (patch.object(self.controller,'_execute_review_dismissals',side_effect=blocked),
                patch.object(self.controller._status,'publish_current',side_effect=hold_status)):
            try:
                self.controller._wake.set();self.assertTrue(entered.wait(2));self.dispatch(self.wire('session.pause'))
                release.set();self.assertTrue(published.wait(2));view=self.controller.read()
                self.assertEqual(view.status.phase,SessionPhase.PAUSED);self.assertFalse(view.synthetic_audio_fresh)
            finally:release.set();allow_next.set()


if __name__=='__main__':unittest.main()
