"""Fake pipeline through the actual session/workflow; no SDK/process/socket IO."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from dataclasses import replace
import threading,time,unittest
from unittest.mock import patch
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.presentation_contract import encode,validate
from backend.livecue.application.stt_workflow import SyntheticSTTWorkflow,STTHandoffDenied
from backend.livecue.domain.engines import EngineSettings,STTSettings,LLMEngine
from backend.livecue.providers.contracts import AudioSegment,Cancellation
from backend.livecue.providers.fakes import FakeLLMProvider
from backend.livecue.providers.persistent_session_stt import PersistentSessionSTTProvider
from backend.livecue.providers.stt_runtime import PipelineSTTRuntimeFactory
from backend.livecue.providers.synthetic_stt_process import SyntheticSTTUnavailable
from backend.livecue.workers.whisper_owner import PipelineLease
from backend.livecue.workers.stt_protocol import STTProcessOutcome
from tests.memory_asgi import run as run_memory_async

def worker(fn):
    with ThreadPoolExecutor(1) as pool:return pool.submit(fn).result(6)

class PipelineFactory:
    simulated=True
    def __init__(self):
        self.events=[];self.texts=['합성 발언'];self.create_hook=self.generate_hook=self.release_hook=None
        self.samples=None;self.options=None
    def create(self,settings,*,cancelled):
        self.events.append(('load',threading.current_thread()))
        if self.create_hook:self.create_hook()
        factory=self
        class Pipeline:
            def generate(self,samples,**options):
                factory.events.append(('generate',threading.current_thread()))
                factory.samples=list(samples);factory.options=options
                if factory.generate_hook:factory.generate_hook()
                return SimpleNamespace(texts=factory.texts)
        def release():
            self.events.append(('release',threading.current_thread()))
            if self.release_hook:self.release_hook()
        return PipelineLease(Pipeline(),release)

class ObservedRuntimeFactory(PipelineSTTRuntimeFactory):
    def __init__(self,pipeline):
        super().__init__(pipeline,synthetic_confirmed=True)
        self.clients=[];self.create_threads=[];self.cancel_views=[];self.original_tokens=[];self.hook=None;self.session=None
    def create(self,settings,*,mode):
        self.create_threads.append(threading.current_thread())
        if self.hook:self.hook()
        runtime=super().create(settings,mode=mode);self.clients.append(runtime)
        original=runtime.start;transcribe=runtime.transcribe
        def start(*,cancel):
            self.cancel_views.append(cancel);self.original_tokens.append(self.session._active['stt'][1])
            return original(cancel=cancel)
        def run(request,*,cancel):
            self.cancel_views.append(cancel);self.original_tokens.append(self.session._active['stt'][1])
            return transcribe(request,cancel=cancel)
        runtime.start=start;runtime.transcribe=run
        return runtime

class STTRuntimeCompositionTests(unittest.TestCase):
    def setUp(self):self.resources=[];self.flows=[]
    def tearDown(self):
        for flow in self.flows:flow.close()
        for p,s,cleanup in self.resources:
            s.stop();p.close();self.assertTrue(worker(lambda:p.wait_closed(2)))
            self.assertEqual(p.status()['native']['cleanup_verified'],cleanup,p.status())
            self.assertIsNone(p._pending);self.assertIsNone(p._active)
            self.assertIsNone(p._runtime_factory)
            self.assertTrue(p._thread is None or not p._thread.is_alive())
    def make(self,*,factory=None,pipeline=None,clock=time.monotonic,cleanup=True):
        f=pipeline or PipelineFactory();runtime=factory or ObservedRuntimeFactory(f)
        p=PersistentSessionSTTProvider(synthetic_confirmed=True,runtime_factory=runtime)
        llm=FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA)
        s=EngineSession('composition-session',SimulationRegistry((p,),(llm,)),
            EngineSettings(stt=STTSettings(device='CPU')),clock=clock)
        if isinstance(runtime,ObservedRuntimeFactory):runtime.session=s
        p.bind_session(s);s.resume();self.resources.append((p,s,cleanup))
        return p,s,f,runtime,llm
    def call(self,s,n=1):return s.transcribe('request'+str(n),AudioSegment('segment'+str(n),0,b'\x00\x80\xff\x7f'),snapshot=s.snapshot())
    def pending(self,action,*,clock=time.monotonic):
        p,s,f,r,llm=self.make(clock=clock);entered=threading.Event();go=threading.Event()
        def held():entered.set();self.assertTrue(go.wait(3))
        f.generate_hook=held
        with ThreadPoolExecutor(1) as pool:
            future=pool.submit(self.call,s)
            try:self.assertTrue(entered.wait(2));action(p,s,r)
            finally:go.set()
            result=future.result(6)
        self.assertEqual(result.status,'discarded');self.assertIsNone(result.output);self.assertEqual(llm.calls,0)
        self.assertTrue(worker(lambda:p.wait_closed(2)))
        self.assertEqual([e[0] for e in f.events],['load','generate','release'])
    def test_default_and_unconfirmed_factory_do_not_construct_runtime(self):
        f=PipelineFactory()
        for flag in (False,1,None,'yes'):
            with self.assertRaises(SyntheticSTTUnavailable):PersistentSessionSTTProvider(synthetic_confirmed=flag,runtime_factory=f)
            with self.assertRaises(SyntheticSTTUnavailable):PipelineSTTRuntimeFactory(f,synthetic_confirmed=flag)
        self.assertEqual(f.events,[])
    def test_actual_marker_and_malformed_factories_rejected_before_factory_calls(self):
        for flag in (False,1,None,'true'):
            f=PipelineFactory();f.simulated=flag
            with self.assertRaises(SyntheticSTTUnavailable):PersistentSessionSTTProvider(synthetic_confirmed=True,runtime_factory=f)
            with self.assertRaises(SyntheticSTTUnavailable):PipelineSTTRuntimeFactory(f,synthetic_confirmed=True)
            self.assertEqual(f.events,[])
        with self.assertRaises(SyntheticSTTUnavailable):PersistentSessionSTTProvider(synthetic_confirmed=True,runtime_factory=SimpleNamespace(simulated=True,create=None))
    def test_lazy_create_once_same_owner_for_pcm_calls_and_release(self):
        p,s,f,r,llm=self.make();self.assertEqual(f.events,[]);self.assertIsNone(p._thread)
        for n in (1,2):self.assertEqual(worker(lambda:self.call(s,n)).status,'completed')
        self.assertEqual(len(r.clients),1);self.assertEqual(r.create_threads,[p._thread])
        self.assertEqual(f.samples,[-1.0,32767/32768]);self.assertEqual(f.options['language'],'<|ko|>')
        self.assertEqual(f.options['task'],'transcribe');self.assertEqual(llm.calls,0)
        self.assertTrue(all(view.original is token for view,token in zip(r.cancel_views,r.original_tokens)))
        self.assertEqual(len(r.cancel_views),3)
        p.close();self.assertTrue(worker(lambda:p.wait_closed(2)))
        self.assertEqual([e[0] for e in f.events],['load','generate','generate','release'])
        self.assertTrue(all(e[1] is p._thread for e in f.events))
    def test_empty_pipeline_result_uses_distinct_no_speech_without_llm(self):
        f=PipelineFactory();f.texts=[];p,s,f,r,llm=self.make(pipeline=f)
        result=worker(lambda:self.call(s));self.assertEqual(result.status,'no_speech');self.assertEqual(llm.calls,0)
    def test_marker_revocation_before_owner_create_denies_without_pipeline(self):
        p,s,f,r,_=self.make();r.simulated=False
        self.assertEqual(worker(lambda:self.call(s)).code,'provider_failed')
        self.assertEqual(f.events,[]);self.assertEqual(r.clients,[])
    def test_revoked_binding_after_runtime_create_is_closed_without_load(self):
        p,s,f,r,_=self.make();r.hook=lambda:setattr(r,'simulated',False)
        self.assertEqual(worker(lambda:self.call(s)).code,'provider_failed');self.assertEqual(f.events,[])
        self.assertEqual(len(r.clients),1)
    def test_idle_stop_closes_without_explicit_provider_close(self):
        p,s,f,_,_=self.make();worker(lambda:self.call(s));s.stop()
        self.assertTrue(worker(lambda:p.wait_closed(2)));self.assertEqual(f.events[-1][0],'release')
    def test_idle_context_change_closes_and_does_not_resurrect(self):
        p,s,f,r,_=self.make();worker(lambda:self.call(s));s.update_context(expected_revision=s.snapshot().context_revision)
        self.assertTrue(worker(lambda:p.wait_closed(2)));s.resume()
        self.assertEqual(worker(lambda:self.call(s,2)).code,'provider_failed');self.assertEqual(len(r.clients),1)
    def test_active_stop_discards(self):self.pending(lambda p,s,r:s.stop())
    def test_active_pause_discards(self):self.pending(lambda p,s,r:s.pause())
    def test_active_context_change_discards(self):self.pending(lambda p,s,r:s.update_context(expected_revision=s.snapshot().context_revision))
    def test_active_original_cancel_discards(self):self.pending(lambda p,s,r:self.assertTrue(s.cancel('stt','request1')))
    def test_active_factory_revocation_discards_before_result_acceptance(self):
        p,s,f,r,llm=self.make()
        f.generate_hook=lambda:setattr(r,'simulated',False)
        result=worker(lambda:self.call(s));self.assertEqual(result.code,'provider_failed')
        self.assertIsNone(result.output);self.assertEqual(llm.calls,0)
    def test_original_deadline_not_reset_during_load_or_inference(self):
        now=[10.0];self.pending(lambda p,s,r:now.__setitem__(0,16),clock=lambda:now[0])
    def test_close_signal_does_not_join_or_release_from_caller(self):
        def close(p,s,r):
            started=time.monotonic();p.close();self.assertLess(time.monotonic()-started,.1)
        self.pending(close)
    def test_busy_has_no_additional_pending_input(self):
        def busy(p,s,r):
            result=worker(lambda:self.call(s,2));self.assertEqual((result.status,result.code),('rejected','busy'));s.stop()
        self.pending(busy)
    def test_late_stop_at_engine_commit_discards_without_generation(self):
        p,s,f,r,llm=self.make();original=p.transcribe
        def late(*args,**kwargs):reply=original(*args,**kwargs);s.stop();return reply
        with patch.object(p,'transcribe',late):result=worker(lambda:self.call(s))
        self.assertEqual(result.status,'discarded');self.assertIsNone(result.output);self.assertEqual(llm.calls,0)
    def test_factory_exception_is_sanitized_unverified_and_never_retried(self):
        r=SimpleNamespace(simulated=True,create=lambda *a,**k:(_ for _ in ()).throw(RuntimeError('private-synthetic-marker')))
        p,s,f,_,_=self.make(factory=r,cleanup=False)
        result=worker(lambda:self.call(s));self.assertEqual(result.code,'provider_failed')
        self.assertNotIn('private-synthetic-marker',repr(result));self.assertEqual(worker(lambda:self.call(s,2)).code,'provider_failed')
        self.assertTrue(worker(lambda:p.wait_closed(2)));self.assertEqual(p.status()['native']['reason'],'factory_failed')
    def test_release_failure_is_not_claimed_clean_and_prevents_reuse(self):
        p,s,f,r,_=self.make(cleanup=False);worker(lambda:self.call(s))
        f.release_hook=lambda:(_ for _ in ()).throw(RuntimeError('synthetic-release'))
        p.close();self.assertTrue(worker(lambda:p.wait_closed(2)))
        self.assertEqual(p.status()['native'],dict(reason='cleanup_failed',cleanup_verified=False))
        self.assertEqual(worker(lambda:self.call(s,2)).code,'provider_failed');self.assertEqual(len(r.clients),1)
    def test_main_thread_and_async_loop_never_create_runtime(self):
        p,s,f,r,_=self.make();self.assertEqual(self.call(s).code,'provider_failed')
        async def attempt():return self.call(s,2)
        result=worker(lambda:run_memory_async(attempt()));self.assertEqual(result.code,'provider_failed')
        self.assertEqual(r.clients,[]);self.assertEqual(f.events,[])
    def test_actual_outcome_is_rejected_instead_of_labelled_simulated(self):
        p,s,f,r,llm=self.make();original=r.create
        def create(*args,**kwargs):
            client=original(*args,**kwargs);client.transcribe=lambda *a,**k:STTProcessOutcome('completed','synthetic',False,'CPU');return client
        r.create=create
        result=worker(lambda:self.call(s));self.assertEqual(result.code,'provider_failed');self.assertIsNone(result.output)
        self.assertEqual(llm.calls,0)
    def test_same_existing_workflow_consumes_confirmed_text_once_and_reuses_runtime(self):
        p,s,f,r,llm=self.make();flow=MaterialPresentation(s,encoder=encode,validator=validate);self.flows.append(flow)
        bridge=SyntheticSTTWorkflow(flow,p,synthetic_confirmed=True)
        for n in (1,2):
            ticket=worker(lambda:bridge.begin('r'+str(n),AudioSegment('s'+str(n),0,b'\x00\x00'*4),s.snapshot(),user_confirmed=True))
            receipt=worker(lambda:bridge.consume(ticket,Cancellation(time.monotonic()+5,time.monotonic)))
            self.assertEqual(receipt.origin,'simulated_stt')
            with self.assertRaises(STTHandoffDenied):worker(lambda:bridge.consume(replace(ticket),Cancellation(time.monotonic()+5,time.monotonic)))
        self.assertEqual(len(r.clients),1);self.assertEqual(len(flow._speech),2);self.assertEqual(llm.calls,0)
        bridge.close()

if __name__=='__main__':unittest.main()
