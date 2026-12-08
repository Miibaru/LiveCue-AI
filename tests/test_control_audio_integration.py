"""Same-session desktop worker, remote control and synthetic audio regression."""
from concurrent.futures import ThreadPoolExecutor
import json
import time
import unittest

import test_device_audio as fixtures
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry,SessionControl
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.application.desktop_status import SessionPhase,RuntimeActivity
from backend.livecue.application.remote_control import OfflineControlDispatcher,RemoteDispatchDenied
from backend.livecue.application.offline_audio_ingress import OfflineAudioIngress,OfflineAudioDenied
from backend.livecue.security.device_audio import DeviceAudioFrame,encode_device_audio,PCM_BYTES
from backend.livecue.security.device_messages import OfflineMessageGate
from backend.livecue.security.pairing import DeviceScope
from backend.livecue.domain.engines import LLMEngine
from backend.livecue.providers.fakes import FakeLLMProvider


class ControlAudioIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.DeviceAudioGateTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.fx.connect(frozenset({DeviceScope.CONTROL,DeviceScope.AUDIO}))
        self.provider=FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA)
        self.session=EngineSession('synthetic-session',SimulationRegistry(llm=(self.provider,)))
        self.controller=DesktopController(self.session,publish_interval=.05)
        self.executor=ThreadPoolExecutor(max_workers=1);self.counter=0
        self.remote=OfflineControlDispatcher(self.session,self.fx.registry)
        self.audio=OfflineAudioIngress(self.session,self.fx.registry,clock=lambda:100.0)
        self.addCleanup(self.cleanup);self.controller.start()
        self.until(lambda:self.controller.read().worker_phase is WorkerPhase.RUNNING)
        self.local(SessionControl.RESUME);self.until(lambda:self.controller.read().status.phase is SessionPhase.RUNNING)
    def cleanup(self):
        self.audio.close();self.session.stop()
        if self.controller._thread is not None:self.controller._thread.join(3)
        self.executor.shutdown();self.assertFalse(self.controller._thread.is_alive())
    def tearDown(self):self.fx.tearDown();self.assertEqual(self.provider.calls,0)
    def until(self,predicate):
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            result=predicate()
            if result:return result
            time.sleep(.002)
        self.fail('Synthetic integration timeout')
    def local(self,action,**kwargs):
        ticket=self.controller.post(action,user_confirmed=True,**kwargs);found=[]
        def result():
            found.extend(self.controller.drain_results());return next((r for r in found if r.ticket==ticket),None)
        return self.until(result)
    def execute(self,call,*args,**kwargs):return self.executor.submit(call,*args,**kwargs).result(4)
    def wire(self,action,settings=None,expected=None):
        state=expected or self.execute(self.session.snapshot);self.counter+=1
        payload=dict(action=action,expected={k:getattr(state,k) for k in ('config_revision','context_revision','epoch')})
        if settings is not None:payload['settings']=settings
        return json.dumps(dict(protocol_version=1,type='control.command',connection_id=self.fx.connection.connection_id,
            session_id='synthetic-session',request_id=f'control-{self.counter}',sequence=self.counter,payload=payload)).encode()
    def dispatch(self,wire):return self.execute(self.remote.dispatch,self.fx.gate,wire,self.fx.token())
    def queue_audio(self):
        state=self.execute(self.session.snapshot);self.counter+=1
        frame=DeviceAudioFrame(self.fx.connection.connection_id,'synthetic-session',f'audio-{self.counter}',f'stream-{self.counter}',
            self.counter,0,state.config_revision,state.context_revision,state.epoch,b'\0'*PCM_BYTES)
        self.execute(self.audio.start_synthetic,self.fx.gate,frame,state,self.fx.token(),user_confirmed=True)
        self.execute(self.audio.push_synthetic,self.fx.gate,encode_device_audio(frame),self.fx.token())
        return frame
    def poll_empty(self):
        status=self.execute(self.audio.poll_synthetic,self.fx.token());self.assertFalse(status.active)
        self.assertEqual(status.buffer.queued_frames,0)
    def exited(self):
        self.assertTrue(self.execute(self.controller.wait_stopped,3));view=self.controller.read()
        self.assertEqual(view.worker_phase,WorkerPhase.EXITED);self.assertTrue(view.session_closed_observed)

    def test_local_pause_status_and_audio_discard_are_separate(self):
        self.queue_audio();self.assertEqual(self.local(SessionControl.PAUSE).status,'completed')
        self.until(lambda:self.controller.read().status.phase is SessionPhase.PAUSED)
        self.assertTrue(self.audio.status().active)  # No automatic poll worker yet.
        self.poll_empty()

    def test_remote_pause_is_observed_by_desktop_worker_and_blocks_pcm(self):
        self.queue_audio();self.assertEqual(self.dispatch(self.wire('session.pause')).status,'completed')
        self.until(lambda:self.controller.read().status.phase is SessionPhase.PAUSED)
        with self.assertRaises(OfflineAudioDenied):self.execute(self.audio.pop_synthetic,self.fx.gate,self.fx.token())
        self.poll_empty()

    def test_remote_stt_setting_preserves_llm_and_discards_old_audio(self):
        self.queue_audio();old=self.controller.read().status.configured_llm
        setting=dict(provider='openvino_whisper',model='whisper-base',revision='fixed',device='CPU')
        self.assertEqual(self.dispatch(self.wire('stt.set',setting)).status,'completed')
        self.until(lambda:self.controller.read().status.configured_stt.device=='CPU')
        self.assertEqual(self.controller.read().status.configured_llm,old);self.poll_empty()

    def test_remote_cloud_setting_is_not_capture_or_provider_permission(self):
        self.queue_audio();old=self.controller.read().status.configured_stt
        setting=dict(provider='gemini',model='synthetic-model',revision='fixed',device='cloud')
        self.dispatch(self.wire('llm.set',setting));self.until(lambda:self.controller.read().status.configured_llm.provider is LLMEngine.GEMINI)
        self.assertEqual(self.controller.read().status.configured_stt,old);self.poll_empty()
        self.assertEqual(self.controller.read().status.microphone,RuntimeActivity.UNAVAILABLE)

    def test_remote_stop_closes_session_and_exits_desktop_worker(self):
        self.queue_audio();self.dispatch(self.wire('session.stop'));self.exited();self.poll_empty()

    def test_local_stop_does_not_claim_audio_poll_already_ran(self):
        self.queue_audio();self.local(SessionControl.STOP);self.exited()
        self.assertEqual(self.audio.status().buffer.queued_frames,1);self.poll_empty()

    def test_stale_remote_resume_cannot_override_local_pause(self):
        self.queue_audio();stale=self.execute(self.session.snapshot);self.local(SessionControl.PAUSE)
        self.assertEqual(self.dispatch(self.wire('session.resume',expected=stale)).status,'rejected')
        self.until(lambda:self.controller.read().status.phase is SessionPhase.PAUSED);self.poll_empty()

    def test_reconnect_control_retry_does_not_restart_old_audio(self):
        self.queue_audio();wire=self.wire('session.pause');result=self.dispatch(wire);self.fx.gate.close()
        self.poll_empty();c=self.fx.credential
        self.fx.connection=self.fx.registry.open_connection(c.token_id,c.token,c.device_id,self.fx.fingerprint)
        self.fx.gate=OfflineMessageGate(self.fx.registry,self.fx.connection,'synthetic-session');self.addCleanup(self.fx.gate.close)
        retry=json.loads(wire);retry.update(connection_id=self.fx.connection.connection_id,sequence=1)
        self.assertIs(self.dispatch(json.dumps(retry).encode()),result);self.assertFalse(self.audio.status().active)

    def test_revoked_device_does_not_disable_local_terminal_stop(self):
        self.queue_audio();self.fx.registry.revoke_device(self.fx.credential.device_id,user_confirmed=True)
        with self.assertRaises(RemoteDispatchDenied):self.dispatch(self.wire('session.stop'))
        self.poll_empty();self.assertEqual(self.local(SessionControl.STOP).status,'completed');self.exited()

    def test_metadata_count_does_not_imply_pcm_delivery_or_model_call(self):
        self.queue_audio();self.dispatch(self.wire('session.pause'))
        self.assertEqual(self.fx.gate.metadata()['recorded_count'],2);self.poll_empty()
        self.assertEqual(self.provider.calls,0);self.assertFalse(self.execute(self.session.snapshot).closed)


if __name__=='__main__':unittest.main()
