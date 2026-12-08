"""Audited local (non-simulated) providers: registration, dispatch validation, origin and fail-closed storage."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import pathlib
import time
import unittest

from backend.livecue.application.engine_session import EngineSession,LocalEngineRegistry,SimulationRegistry
from backend.livecue.application.local_stt_workflow import LocalSTTWorkflow
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.presentation_contract import encode,validate
from backend.livecue.application.stt_workflow import STTHandoffDenied
from backend.livecue.domain.engines import (EngineSettings,LLMEngine,LLMSettings,STTEngine,STTSettings)
from backend.livecue.providers.contracts import (AudioSegment,Cancellation,ProviderInfo,STTCapabilities,
    STTNoSpeech,STTReply,TranscriptEvent)
from backend.livecue.providers.fakes import FakeSTTProvider
from backend.livecue.providers.local import LocalProvider

STT=STTSettings(model='whisper-small',revision='2410d022171ca8a97343182f88eec8807a324db9',device='GPU.0')
ROOT=pathlib.Path(__file__).resolve().parent.parent


def worker(fn):
    with ThreadPoolExecutor(max_workers=1) as pool:return pool.submit(fn).result(timeout=15)


class FakeLocalSTT(LocalProvider):
    engine=STTEngine.OPENVINO_WHISPER
    capabilities=STTCapabilities()
    def __init__(self,mode='text',device=None):self.mode=mode;self.device=device;self.calls=0;self.closed=False
    def transcribe(self,settings,identity,segment,cancellation):
        self.calls+=1
        info=ProviderInfo(settings.provider,settings.model,settings.revision,settings.device,
            actual_device=self.device or settings.device,simulated=self.mode=='claims_simulated')
        if self.mode=='no_speech':return STTNoSpeech(info,segment.segment_id)
        return STTReply(info,(TranscriptEvent(segment.segment_id,1,'로컬 발언 '+identity.request_id),))
    def close(self):self.closed=True


class DuckLocal:
    simulated=False;local_real=True;engine=STTEngine.OPENVINO_WHISPER;capabilities=STTCapabilities()
    def transcribe(self,*a):raise AssertionError


def make(provider):
    session=EngineSession('local-session',LocalEngineRegistry((provider,)),EngineSettings(stt=STT))
    session.resume();return session


class RegistryTests(unittest.TestCase):
    def test_only_subclasses_of_local_provider_register(self):
        with self.assertRaises(ValueError):LocalEngineRegistry((DuckLocal(),))
        with self.assertRaises(ValueError):LocalEngineRegistry((FakeSTTProvider(STTEngine.OPENVINO_WHISPER),))        # simulated fake
        with self.assertRaises(ValueError):SimulationRegistry((FakeLocalSTT(),))     # local not in sim registry
        with self.assertRaises(ValueError):LocalEngineRegistry((FakeLocalSTT(),FakeLocalSTT()))
        registry=LocalEngineRegistry((FakeLocalSTT(),));self.assertTrue(registry.is_local(registry.resolve('stt',STTEngine.OPENVINO_WHISPER)))
        self.assertFalse(SimulationRegistry((FakeSTTProvider(STTEngine.OPENVINO_WHISPER),)).is_local(FakeSTTProvider(STTEngine.OPENVINO_WHISPER)))


class DispatchTests(unittest.TestCase):
    def seg(self):return AudioSegment('seg1',0,b'\x01\x00'*1600)
    def test_local_provider_result_is_validated_with_real_device(self):
        provider=FakeLocalSTT();session=make(provider)
        result=session.transcribe('r1',self.seg(),snapshot=session.snapshot())
        self.assertEqual((result.status,result.code),('completed','local_envelope_valid'));self.assertEqual(provider.calls,1)
        self.assertFalse(result.output.info.simulated);self.assertEqual(result.output.info.actual_device,'GPU.0')

    def test_local_no_speech_is_distinct(self):
        session=make(FakeLocalSTT('no_speech'))
        result=session.transcribe('r1',self.seg(),snapshot=session.snapshot())
        self.assertEqual((result.status,result.code),('no_speech','local_no_speech'))

    def test_device_mismatch_and_simulated_claim_are_rejected(self):
        for provider in (FakeLocalSTT(device='CPU'),FakeLocalSTT('claims_simulated')):
            session=make(provider)
            result=session.transcribe('r1',self.seg(),snapshot=session.snapshot())
            self.assertEqual((result.status,result.code),('rejected','invalid_provider_reply'))

    def test_simulated_providers_still_require_simulated_labels(self):
        sim=FakeSTTProvider(STTEngine.OPENVINO_WHISPER);session=EngineSession('s',SimulationRegistry((sim,)));session.resume()
        result=session.transcribe('r1',self.seg(),snapshot=session.snapshot())
        self.assertEqual(result.code,'simulated_envelope_valid')


class LocalWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.provider=FakeLocalSTT();self.session=make(self.provider)
        self.flow=MaterialPresentation(self.session,encoder=encode,validator=validate)
        self.bridge=LocalSTTWorkflow(self.flow,self.provider,local_confirmed=True)
    def tearDown(self):self.bridge.close();self.flow.close()
    def token(self):return Cancellation(time.monotonic()+10,time.monotonic)
    def ingest(self):
        ticket=worker(lambda:self.bridge.begin('request1',AudioSegment('segment1',0,b'\x01\x00'*1600),self.session.snapshot(),user_confirmed=True))
        return worker(lambda:self.bridge.consume(ticket,self.token()))

    def test_confirmation_flag_and_registry_membership_are_required(self):
        with self.assertRaises(STTHandoffDenied):LocalSTTWorkflow(self.flow,self.provider)
        other=FakeLocalSTT()
        with self.assertRaises(STTHandoffDenied):LocalSTTWorkflow(self.flow,other,local_confirmed=True)

    def test_origin_is_local_stt_and_distinct_from_simulated(self):
        receipt=self.ingest();self.assertEqual((receipt.origin,receipt.disposition),('local_stt','confirmed'))
        event=self.flow._speech['segment1'];self.assertEqual(self.flow.transcript_origin(event),'local_stt')
        self.assertNotIn(event.segment_id,self.flow._stt_speech)

    def test_manual_edit_removes_local_origin(self):
        self.ingest();event=self.flow._speech['segment1']
        self.flow.put_transcript(replace(event,revision=2,text='수정한 발언'),expected_revision=1)
        self.assertEqual(self.flow.transcript_origin(self.flow._speech['segment1']),'transcript')

    def test_local_origin_is_not_storage_eligible(self):
        for name in ('application/material_archive.py',):
            source=(ROOT/'backend/livecue'/name).read_text(encoding='utf-8')
            self.assertNotIn('local_stt',source,name)    # unknown origin -> existing allow-lists reject it


if __name__=='__main__':unittest.main()
