"""Demo catalog composition and display from cache only; no Qt/SDK/process IO."""
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
import itertools,time,unittest
from unittest.mock import patch
from backend.livecue.application.runtime_catalog import RuntimeCatalog,RuntimeSelection,RuntimeMode,RuntimeSpec,RuntimeUnavailable
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.application.desktop_status import SessionPhase
from backend.livecue.application.engine_session import SessionControl
from backend.livecue.domain.engines import EngineSettings,STTSettings,STTEngine,LLMEngine
from backend.livecue.providers.fakes import FakeSTTProvider,FakeLLMProvider
from apps.windows.livecue_desktop.runtime import DemoRuntime
from apps.windows.livecue_desktop.runtime_view import runtime_text,validate_provenance

def worker(fn):
    with ThreadPoolExecutor(1) as pool:return pool.submit(fn).result(5)

class DesktopRuntimeTests(unittest.TestCase):
    def setUp(self):self.controllers=[];self.runtimes=[]
    def tearDown(self):
        for controller in self.controllers:
            if controller.read().worker_alive:
                controller.post(SessionControl.STOP,user_confirmed=True)
                self.assertTrue(worker(lambda:controller.wait_stopped(3)))
        for runtime in self.runtimes:runtime.composition.close()
    def make(self,stt=True,llm=True):
        a=FakeSTTProvider(STTEngine.OPENVINO_WHISPER) if stt else None
        b=FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA) if llm else None
        runtime=DemoRuntime(a,b,synthetic_confirmed=True);self.runtimes.append(runtime)
        controller=DesktopController(runtime.session,publish_interval=.05,runtime_composition=runtime.composition)
        runtime.attach_controller(controller);self.controllers.append(controller)
        return runtime,controller,a,b
    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('Demo runtime worker timeout')
    def start(self,controller):
        controller.start();return self.until(lambda:controller.read().status.phase is SessionPhase.PAUSED)
    def test_all_four_enabled_provider_combinations_are_explicit_and_lazy(self):
        with patch('threading.Thread.start',side_effect=AssertionError('No implicit worker')):
            for a,b in itertools.product((False,True),repeat=2):
                runtime,c,stt,llm=self.make(a,b)
                self.assertTrue(runtime.initial_paused);self.assertFalse(c.read().worker_alive)
                for index,(kind,enabled) in enumerate((('stt',a),('llm',b))):
                    self.assertEqual(runtime.provenance[index] is not None,enabled)
                    self.assertEqual(runtime.session._registry.resolve(kind,getattr(runtime.session.snapshot().settings,kind).provider) is not None,enabled)
                self.assertEqual(stt.calls if stt else 0,0);self.assertEqual(llm.calls if llm else 0,0)
    def test_no_confirmation_or_actual_provider_is_not_a_demo_activation(self):
        for flag in (False,1,None):
            with self.assertRaises(ValueError):DemoRuntime(synthetic_confirmed=flag)
        p=FakeSTTProvider(STTEngine.OPENVINO_WHISPER);p.simulated=False
        with self.assertRaises(RuntimeUnavailable):DemoRuntime(p,synthetic_confirmed=True)
        self.assertEqual(p.calls,0)
    def test_optional_enabled_set_is_strict_and_missing_metadata_is_not_configured(self):
        c=RuntimeCatalog()
        for enabled in ([],set(),True,frozenset({'unknown'})):
            with self.assertRaises(RuntimeUnavailable):c.compose('s',selection=RuntimeSelection(RuntimeMode.SIMULATION,RuntimeMode.SIMULATION),enabled=enabled)
        b=c.compose('s',selection=RuntimeSelection(RuntimeMode.SIMULATION,RuntimeMode.SIMULATION),enabled=frozenset())
        with self.assertRaises(RuntimeUnavailable):b.provenance('stt')
        self.assertTrue(b.close())
    def test_close_signal_uses_owner_dispatch_instead_of_provider_close(self):
        c=RuntimeCatalog();p=FakeSTTProvider(STTEngine.OPENVINO_WHISPER);calls=[]
        p.close=lambda:self.fail('Owner-bound provider close called from catalog')
        t=c.register_simulation(RuntimeSpec('stt',RuntimeMode.SIMULATION,STTSettings()),p,
            synthetic_confirmed=True,close_signal=lambda:calls.append('signal'))
        b=c.compose('s',selection=RuntimeSelection(RuntimeMode.SIMULATION,RuntimeMode.SIMULATION),enabled=frozenset({'stt'}))
        self.assertTrue(c.revoke(t));self.assertTrue(b.status()['close_signals_verified']);self.assertEqual(calls,['signal'])
    def test_noncallable_close_signal_rejected_before_any_provider_call(self):
        c=RuntimeCatalog();p=FakeSTTProvider(STTEngine.OPENVINO_WHISPER)
        for value in (True,{},'close'):
            with self.assertRaises(RuntimeUnavailable):c.register_simulation(RuntimeSpec('stt',RuntimeMode.SIMULATION,STTSettings()),p,synthetic_confirmed=True,close_signal=value)
        self.assertEqual(p.calls,0)
    def test_runtime_text_uses_cache_and_metadata_without_backend_queries(self):
        runtime,c,_,_=self.make();self.start(c);view=c.read()
        with patch.object(runtime.session,'snapshot',side_effect=AssertionError('GUI backend query')),patch.object(runtime.composition,'provenance',side_effect=AssertionError('GUI catalog query')):
            text=runtime_text(runtime.provenance,view)
        self.assertIn('STT: 합성 등록',text);self.assertIn('LLM: 합성 등록',text)
        self.assertNotIn('GPU.0',text);self.assertIn('실제 AI 아님',text)
    def test_unconfigured_single_provider_label_remains_unconnected(self):
        runtime,c,_,_=self.make(False,True);self.start(c)
        self.assertIn('STT: 미연결',runtime_text(runtime.provenance,c.read()))
        self.assertIn('LLM: 합성 등록',runtime_text(runtime.provenance,c.read()))
    def test_default_unpublished_and_expired_status_never_show_active_registration(self):
        runtime,c,_,_=self.make();self.assertNotIn('합성 등록',runtime_text(runtime.provenance,c.read()))
        self.start(c);view=c.read();stale=replace(view,status=replace(view.status,fresh=False))
        self.assertNotIn('합성 등록',runtime_text(runtime.provenance,stale))
    def test_cached_config_change_masks_only_changed_registration(self):
        runtime,c,_,_=self.make();self.start(c)
        c.post(SessionControl.SET_STT,settings=STTSettings(device='CPU'),user_confirmed=True)
        self.until(lambda:c.read().status.configured_stt.device=='CPU')
        text=runtime_text(runtime.provenance,c.read());self.assertIn('STT: 설정과 등록 불일치',text);self.assertIn('LLM: 합성 등록',text)
    def test_stop_request_masks_metadata_before_worker_observation(self):
        runtime,c,_,_=self.make();self.start(c)
        c.post(SessionControl.STOP,user_confirmed=True)
        self.assertNotIn('합성 등록',runtime_text(runtime.provenance,c.read()))
        self.assertTrue(worker(lambda:c.wait_stopped(3)));self.assertTrue(runtime.composition.status()['closed'])
    def test_revocation_is_observed_as_closed_and_closes_catalog(self):
        runtime,c,_,_=self.make();self.start(c)
        worker(lambda:runtime.catalog.revoke(runtime.registrations['stt']))
        self.assertTrue(worker(lambda:c.wait_stopped(3)))
        self.assertTrue(c.read().session_closed_observed);self.assertNotIn('합성 등록',runtime_text(runtime.provenance,c.read()))
        self.assertTrue(runtime.composition.status()['close_signals_verified'])
    def test_display_metadata_cannot_claim_actual_execution(self):
        runtime,_,_,_=self.make();value=runtime.provenance[0]
        for changed in (replace(value,simulated=False),replace(value,actual_device='CPU'),replace(value,mode=RuntimeMode.LOCAL)):
            with self.assertRaises(ValueError):validate_provenance((changed,None))

if __name__=='__main__':unittest.main()
