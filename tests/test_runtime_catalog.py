"""Explicit registration and non-executing actual modes, synthetic inputs only."""
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
import itertools,threading,time,unittest
from unittest.mock import patch
from backend.livecue.application.runtime_catalog import (RuntimeCatalog,RuntimeMode,RuntimeSelection,
    RuntimeSpec,RuntimeUnavailable,SimulationComposition)
from backend.livecue.application.engine_session import EngineSession,SimulationRegistry
from backend.livecue.domain.engines import EngineSettings,STTSettings,LLMSettings,STTEngine,LLMEngine
from backend.livecue.providers.fakes import FakeSTTProvider,FakeLLMProvider
from backend.livecue.providers.contracts import AudioSegment,ProviderInfo,STTReply,TranscriptEvent,Cancellation
from backend.livecue.providers.persistent_session_stt import PersistentSessionSTTProvider
from backend.livecue.providers.stt_runtime import PipelineSTTRuntimeFactory
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.presentation_contract import encode,validate
from backend.livecue.application.stt_workflow import SyntheticSTTWorkflow,STTHandoffDenied
from tests.test_stt_runtime_composition import PipelineFactory

SIM=RuntimeMode.SIMULATION
def worker(fn):
    with ThreadPoolExecutor(1) as owner:return owner.submit(fn).result(6)

class RuntimeCatalogTests(unittest.TestCase):
    def setUp(self):self.bindings=[];self.providers=[]
    def tearDown(self):
        for binding in self.bindings:binding.close()
        for provider in self.providers:
            provider.close();self.assertTrue(worker(lambda:provider.wait_closed(2)))
            self.assertTrue(provider.status()['native']['cleanup_verified'])
    def setup_catalog(self,settings=None,stt=None,llm=None):
        settings=settings or EngineSettings(STTSettings(),LLMSettings())
        catalog=RuntimeCatalog();stt=stt or FakeSTTProvider(settings.stt.provider);llm=llm or FakeLLMProvider(settings.llm.provider)
        a=catalog.register_simulation(RuntimeSpec('stt',SIM,settings.stt),stt,synthetic_confirmed=True)
        b=catalog.register_simulation(RuntimeSpec('llm',SIM,settings.llm),llm,synthetic_confirmed=True)
        return catalog,settings,stt,llm,a,b
    def compose(self,values):
        c,s,*_=values;b=c.compose('catalog-session',s,RuntimeSelection(SIM,SIM));self.bindings.append(b);return b
    def call(self,b,n=1):return b.session.transcribe('r'+str(n),AudioSegment('s'+str(n),0,b'\x00\x00'*4),snapshot=b.session.snapshot())
    def denied(self,code,fn):
        with self.assertRaises(RuntimeUnavailable) as error:fn()
        self.assertEqual(error.exception.code,code)
    def test_default_local_selection_does_not_activate_registered_simulations(self):
        values=self.setup_catalog();c,s,stt,llm,*_=values
        self.assertEqual(RuntimeSelection().to_dict(),dict(v=1,stt='local',llm='local'))
        self.denied('actual_disabled',lambda:c.compose('session',s));self.assertEqual((stt.calls,llm.calls),(0,0))
    def test_selection_strict_roundtrip_and_independence(self):
        for a,b in itertools.product(RuntimeMode,repeat=2):
            value=RuntimeSelection(a,b);self.assertEqual(RuntimeSelection.from_dict(value.to_dict()),value)
        for value in ({'v':True,'stt':'local','llm':'local'}, {'v':1,'stt':'local','llm':'local','approved':True},
                {'v':1,'stt':'local','llm':'cloud','api_key':'synthetic'}, {'v':1,'stt':1,'llm':'local'},
                {'v':1,'stt':'real','llm':'local'}):
            self.denied('invalid',lambda:RuntimeSelection.from_dict(value))
        self.denied('invalid',lambda:RuntimeSelection('simulation',SIM))
        self.assertEqual(replace(RuntimeSelection(),stt=SIM).llm,RuntimeMode.LOCAL)
    def test_spec_rejects_wrong_family_or_local_cloud_mismatch(self):
        cloud_stt=STTSettings(STTEngine.GEMINI_LIVE,'gemini','rev','cloud')
        for kind,mode,settings in [('stt',RuntimeMode.CLOUD,STTSettings()),('stt',RuntimeMode.LOCAL,cloud_stt),
                ('llm',SIM,STTSettings()),('stt',SIM,LLMSettings()),('bad',SIM,STTSettings())]:
            self.denied('invalid',lambda:RuntimeSpec(kind,mode,settings))
    def test_actual_spec_is_metadata_only_and_cannot_register_even_with_confirmation(self):
        c=RuntimeCatalog();p=FakeSTTProvider(STTEngine.OPENVINO_WHISPER)
        for mode,settings in [(RuntimeMode.LOCAL,STTSettings()),
                (RuntimeMode.CLOUD,STTSettings(STTEngine.GEMINI_LIVE,'gemini','rev','cloud'))]:
            spec=RuntimeSpec('stt',mode,settings)
            self.assertEqual(c.availability(spec),dict(kind='stt',mode=mode.value,executable=False,reason='actual_disabled'))
            self.denied('actual_disabled',lambda:c.register_simulation(spec,p,synthetic_confirmed=True))
        self.assertEqual(p.calls,0)
    def test_registration_requires_exact_confirmation_and_provider_marker(self):
        c=RuntimeCatalog();p=FakeSTTProvider(STTEngine.OPENVINO_WHISPER);spec=RuntimeSpec('stt',SIM,STTSettings())
        for value in (False,1,None,'yes'):
            self.denied('registration',lambda:c.register_simulation(spec,p,synthetic_confirmed=value))
        for value in (False,1,None,'true'):
            p.simulated=value;self.denied('registration',lambda:c.register_simulation(spec,p,synthetic_confirmed=True))
        self.assertEqual(p.calls,0)
    def test_registration_kind_and_callable_binding_are_exact(self):
        c=RuntimeCatalog();p=FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA)
        self.denied('registration',lambda:c.register_simulation(RuntimeSpec('stt',SIM,STTSettings()),p,synthetic_confirmed=True))
        stt=FakeSTTProvider(STTEngine.OPENVINO_WHISPER);stt.transcribe=None
        self.denied('registration',lambda:c.register_simulation(RuntimeSpec('stt',SIM,STTSettings()),stt,synthetic_confirmed=True))
    def test_duplicate_registration_never_replaces_original_provider(self):
        values=self.setup_catalog();c,s,stt,llm,*_=values
        other=FakeSTTProvider(s.stt.provider)
        self.denied('duplicate',lambda:c.register_simulation(RuntimeSpec('stt',SIM,s.stt),other,synthetic_confirmed=True))
        b=self.compose(values);b.session.resume();self.assertEqual(worker(lambda:self.call(b)).status,'completed')
        self.assertEqual((stt.calls,other.calls,llm.calls),(1,0,0))
    def test_compose_has_no_provider_calls_thread_start_resume_or_implicit_generation(self):
        values=self.setup_catalog();c,s,stt,llm,*_=values
        with patch('threading.Thread.start',side_effect=AssertionError('No owner start')):b=self.compose(values)
        self.assertTrue(b.session.snapshot().paused);self.assertFalse(b.session.snapshot().closed)
        self.assertEqual((stt.calls,llm.calls),(0,0));self.assertEqual(self.call(b).code,'not_running')
    def test_precise_model_revision_device_binding_and_no_fallback(self):
        values=self.setup_catalog();c,s,stt,llm,*_=values
        for field,value in [('model','other'),('revision','other'),('device','CPU')]:
            changed=replace(s,stt=replace(s.stt,**{field:value}))
            self.denied('not_configured',lambda:c.compose('session',changed,RuntimeSelection(SIM,SIM)))
        self.assertEqual((stt.calls,llm.calls),(0,0))
    def test_missing_either_provider_fails_before_binding_or_calls(self):
        c=RuntimeCatalog();p=FakeSTTProvider(STTEngine.OPENVINO_WHISPER)
        c.register_simulation(RuntimeSpec('stt',SIM,STTSettings()),p,synthetic_confirmed=True)
        self.denied('not_configured',lambda:c.compose('session',selection=RuntimeSelection(SIM,SIM)));self.assertEqual(p.calls,0)
    def test_four_provider_choices_register_but_external_fake_still_requires_policy(self):
        for stt_cloud,llm_cloud in itertools.product((False,True),repeat=2):
            settings=EngineSettings(STTSettings(STTEngine.GEMINI_LIVE,'gemini','rev','cloud') if stt_cloud else STTSettings(),
                LLMSettings(LLMEngine.GEMINI,'gemini','rev','cloud') if llm_cloud else LLMSettings())
            values=self.setup_catalog(settings);b=self.compose(values);b.session.resume()
            _,_,stt,llm,*_=values;result=worker(lambda:self.call(b))
            self.assertEqual(stt.calls,0 if stt_cloud else 1);self.assertEqual(llm.calls,0)
            self.assertEqual(b.provenance('stt').mode,SIM);self.assertEqual(b.provenance('llm').mode,SIM)
            self.assertEqual(result.status,'denied' if stt_cloud else 'completed')
    def test_registration_token_copy_foreign_or_json_has_no_authority(self):
        values=self.setup_catalog();c,s,stt,llm,a,b=values
        for token in (replace(a),RuntimeCatalog().register_simulation(RuntimeSpec('stt',SIM,s.stt),stt,synthetic_confirmed=True),{},True):
            self.denied('registration',lambda:c.revoke(token))
        self.assertTrue(c.revoke(a));self.assertFalse(c.revoke(a))
    def test_metadata_provenance_is_simulation_and_not_execution_authority(self):
        values=self.setup_catalog();c,s,stt,llm,*_=values;b=self.compose(values)
        for kind in ('stt','llm'):
            metadata=b.provenance(kind);self.assertEqual((metadata.actual_device,metadata.simulated),('simulated',True))
            self.assertEqual(metadata.configured_device,getattr(s,kind).device)
            self.denied('registration',lambda:c.revoke(metadata))
        forged=SimulationComposition(c,b.session,b._entries)
        self.denied('registration',lambda:forged.provenance('stt'))
        self.denied('registration',forged.close)
        self.assertEqual((stt.calls,llm.calls),(0,0))
    def test_revocation_stops_exact_bound_session_and_late_reply(self):
        values=self.setup_catalog();c,s,stt,llm,a,_=values;b=self.compose(values);b.session.resume()
        entered=threading.Event();go=threading.Event()
        def held(token):entered.set();self.assertTrue(go.wait(3))
        stt.before_return=held
        with ThreadPoolExecutor(1) as pool:
            task=pool.submit(self.call,b)
            try:self.assertTrue(entered.wait(2));self.assertTrue(c.revoke(a));self.assertTrue(b.session.snapshot().closed)
            finally:go.set()
            result=task.result(6)
        self.assertEqual(result.status,'discarded');self.assertIsNone(result.output);self.assertEqual(llm.calls,0)
        self.denied('closed',lambda:b.provenance('stt'));self.assertFalse(b.close())
    def test_revocation_after_provider_reply_before_engine_commit_discards(self):
        values=self.setup_catalog();c,s,stt,llm,a,_=values;b=self.compose(values);b.session.resume();original=stt.transcribe
        def late(*args,**kwargs):reply=original(*args,**kwargs);c.revoke(a);return reply
        with patch.object(stt,'transcribe',late):result=worker(lambda:self.call(b))
        self.assertEqual(result.status,'discarded');self.assertIsNone(result.output)
    def test_revoking_one_registration_does_not_stop_unrelated_catalog(self):
        one=self.setup_catalog();two=self.setup_catalog();a=self.compose(one);b=self.compose(two)
        one[0].revoke(one[4]);self.assertTrue(a.session.snapshot().closed);self.assertFalse(b.session.snapshot().closed)
    def test_provider_bound_once_no_shared_owner_rebinding(self):
        values=self.setup_catalog();self.compose(values);c,s,*_=values
        self.denied('bound',lambda:c.compose('other-session',s,RuntimeSelection(SIM,SIM)))
    def test_capture_prevents_later_caller_setting_mutation_from_rewriting_registration(self):
        settings=EngineSettings(STTSettings(),LLMSettings());values=self.setup_catalog(settings);c,s,stt,llm,*_=values
        object.__setattr__(settings.stt,'device','CPU')
        self.denied('not_configured',lambda:c.compose('session',settings,RuntimeSelection(SIM,SIM)))
        self.assertEqual((stt.calls,llm.calls),(0,0))
    def test_config_change_invalidates_old_provenance_without_changing_other_engine(self):
        values=self.setup_catalog(EngineSettings());b=self.compose(values);before=b.provenance('llm')
        b.session.update_stt(STTSettings(device='CPU'),expected_revision=b.session.snapshot().config_revision)
        self.denied('stale',lambda:b.provenance('stt'));self.assertEqual(b.provenance('llm'),before)
    def test_closed_catalog_composition_does_not_claim_owner_cleanup_attestation(self):
        b=self.compose(self.setup_catalog());self.assertTrue(b.close());self.assertFalse(b.close())
        self.assertEqual(b.status(),dict(closed=True,close_signals_verified=True,cleanup_attested=False))
        with self.assertRaises(ValueError):b.session.resume()
    def test_marker_changed_after_registration_denies_composition_without_calls(self):
        values=self.setup_catalog();c,s,stt,llm,*_=values;stt.simulated=False
        self.denied('not_configured',lambda:c.compose('session',s,RuntimeSelection(SIM,SIM)))
        self.assertEqual((stt.calls,llm.calls),(0,0))
    def test_registration_and_composition_collections_are_bounded(self):
        c=RuntimeCatalog();c.MAX_REGISTRATIONS=1;p=FakeSTTProvider(STTEngine.OPENVINO_WHISPER)
        c.register_simulation(RuntimeSpec('stt',SIM,STTSettings()),p,synthetic_confirmed=True)
        self.denied('limit',lambda:c.register_simulation(RuntimeSpec('llm',SIM,LLMSettings()),FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA),synthetic_confirmed=True))
        values=self.setup_catalog();values[0].MAX_COMPOSITIONS=0
        self.denied('limit',lambda:self.compose(values));self.assertEqual(values[2].calls,0)
    def test_close_exception_is_sanitized_unconfirmed_and_not_retried(self):
        values=self.setup_catalog();stt=values[2];calls=[]
        def close():calls.append(1);raise RuntimeError('synthetic-private-marker')
        stt.close=close;b=self.compose(values);self.assertTrue(b.close());self.assertFalse(b.close())
        self.assertFalse(b.status()['close_signals_verified']);self.assertEqual(calls,[1])
        self.assertTrue(b.session.snapshot().closed)
    def test_failed_bind_does_not_close_provider_owned_by_an_unrelated_session(self):
        p=PersistentSessionSTTProvider(synthetic_confirmed=True,runtime_factory=PipelineSTTRuntimeFactory(PipelineFactory(),synthetic_confirmed=True))
        self.providers.append(p)
        original=EngineSession('original',SimulationRegistry((p,),()));p.bind_session(original);original.resume()
        values=self.setup_catalog(stt=p);c,s,*_=values
        self.denied('registration',lambda:c.compose('new',s,RuntimeSelection(SIM,SIM)))
        self.assertFalse(original.snapshot().closed);self.assertFalse(p.status()['stop_requested'])
        self.assertIs(p._session,original);self.assertFalse(c._compositions[0].status()['close_signals_verified'])
        original.stop()
    def test_close_accessor_failure_does_not_escape_or_claim_cleanup(self):
        class AccessorFailure(FakeSTTProvider):
            @property
            def close(self):raise RuntimeError('synthetic-close-accessor')
        values=self.setup_catalog(stt=AccessorFailure(STTEngine.OPENVINO_WHISPER));b=self.compose(values)
        self.assertTrue(b.close());self.assertFalse(b.status()['close_signals_verified'])
    def test_existing_whisper_owner_and_workflow_keep_exact_provider_identity(self):
        pipeline=PipelineFactory();p=PersistentSessionSTTProvider(synthetic_confirmed=True,
            runtime_factory=PipelineSTTRuntimeFactory(pipeline,synthetic_confirmed=True));self.providers.append(p)
        values=self.setup_catalog(EngineSettings(stt=STTSettings(device='CPU')),stt=p);c,s,_,llm,a,_=values;b=self.compose(values)
        self.assertIs(b.session._registry.resolve('stt',p.engine),p)
        flow=MaterialPresentation(b.session,encoder=encode,validator=validate)
        bridge=SyntheticSTTWorkflow(flow,p,synthetic_confirmed=True);b.session.resume()
        try:
            ticket=worker(lambda:bridge.begin('r',AudioSegment('s',0,b'\0\0'*4),b.session.snapshot(),user_confirmed=True))
            receipt=worker(lambda:bridge.consume(ticket,Cancellation(time.monotonic()+5,time.monotonic)))
            self.assertEqual(receipt.origin,'simulated_stt');self.assertEqual(b.provenance('stt').mode,SIM)
            self.assertEqual(llm.calls,0);c.revoke(a)
            self.assertTrue(worker(lambda:p.wait_closed(2)))
        finally:bridge.close();flow.close()

if __name__=='__main__':unittest.main()
