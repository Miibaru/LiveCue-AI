"""Prepared STT bytes through the real simulation session; no process or SDK."""
from dataclasses import replace
import unittest
from unittest.mock import patch

from backend.livecue.application.engine_session import EngineSession, SimulationRegistry
from backend.livecue.domain.engines import STTEngine, STTSettings, LLMEngine
from backend.livecue.providers.contracts import (AudioSegment, STTCapabilities,
    ProviderInfo, STTReply, TranscriptEvent)
from backend.livecue.providers.fakes import FakeLLMProvider
from backend.livecue.workers.stt_protocol import (STTProcessRequest, STTProcessOutcome,
    encode_request, decode_request, encode_response, decode_response)


class CodecFake:
    simulated = True
    engine = STTEngine.OPENVINO_WHISPER
    capabilities = STTCapabilities()

    def __init__(self):
        self.calls = 0
        self.before_return = None
        self.corrupt = False
        self.no_speech = False

    def transcribe(self, settings, identity, segment, cancellation):
        self.calls += 1
        request = STTProcessRequest(identity, segment, settings, 'a'*32, self.calls, 3000)
        decoded = decode_request(encode_request(request))
        outcome = STTProcessOutcome('no_speech' if self.no_speech else 'completed',
            '' if self.no_speech else '합성 프로세스 경계 시험 😀', True, 'simulated')
        raw = encode_response(decoded, outcome)
        if self.before_return:self.before_return(cancellation)
        if self.corrupt:raw = raw.replace(b'"v":1',b'"v":true')
        accepted = decode_response(raw, request, expected_simulated=True)
        # An empty outcome is not a fabricated final transcript. Actual no-speech
        # session handling is a remaining product adapter requirement.
        events = () if accepted.status == 'no_speech' else (TranscriptEvent(segment.segment_id,1,accepted.text),)
        return STTReply(ProviderInfo(settings.provider,settings.model,settings.revision,settings.device),events)


class STTProcessSessionTests(unittest.TestCase):
    def setUp(self):
        self.provider = CodecFake()
        self.llm = FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA)
        self.now = [0.0]
        self.session = EngineSession('stt-codec-session',SimulationRegistry((self.provider,),(self.llm,)),clock=lambda:self.now[0])
        self.session.resume()
        self.addCleanup(self.session.stop)
        self.network = []
        def deny(*args,**kwargs):
            self.network.append('attempt');raise AssertionError('No network')
        for target in ['socket.socket.connect','socket.create_connection','socket.getaddrinfo','subprocess.Popen']:
            patched=patch(target,side_effect=deny);patched.start();self.addCleanup(patched.stop)

    def tearDown(self):self.assertEqual(self.network,[])

    def transcribe(self):
        return self.session.transcribe('req1',AudioSegment('seg1',16000,b'\x00\x00'*1600),snapshot=self.session.snapshot())

    def test_current_final_response_is_still_explicitly_simulated(self):
        result=self.transcribe()
        self.assertEqual(result.status,'completed')
        self.assertTrue(result.output.info.simulated)
        self.assertEqual(result.output.info.actual_device,'simulated')
        self.assertIn('😀',result.output.events[0].text)

    def test_stop_discards_well_formed_late_reply(self):
        self.provider.before_return=lambda token:self.session.stop()
        result=self.transcribe()
        self.assertEqual((result.status,result.code),('discarded','cancelled_or_stale'))
        self.assertIsNone(result.output)

    def test_context_change_discards_well_formed_late_reply(self):
        self.provider.before_return=lambda token:self.session.update_context(expected_revision=self.session.snapshot().context_revision)
        self.assertEqual(self.transcribe().status,'discarded')

    def test_config_change_discards_and_does_not_call_other_provider(self):
        self.provider.before_return=lambda token:self.session.update_stt(STTSettings(device='CPU'),expected_revision=self.session.snapshot().config_revision)
        self.assertEqual(self.transcribe().status,'discarded')
        self.assertEqual(self.provider.calls,1)
        self.assertEqual(self.llm.calls,0)

    def test_parent_deadline_discards_even_with_correct_binding(self):
        self.provider.before_return=lambda token:self.now.__setitem__(0,6.0)
        self.assertEqual(self.transcribe().status,'discarded')

    def test_cancellation_discards_and_original_request_cannot_be_reused(self):
        self.provider.before_return=lambda token:token.cancel()
        self.assertEqual(self.transcribe().status,'discarded')
        self.assertEqual(self.transcribe().code,'duplicate')
        self.assertEqual(self.provider.calls,1)

    def test_malformed_wire_is_redacted_provider_failure(self):
        self.provider.corrupt=True
        result=self.transcribe()
        self.assertEqual((result.status,result.code),('error','provider_failed'))
        self.assertIsNone(result.output)

    def test_stt_slot_has_no_queue_and_llm_slot_remains_independent(self):
        observed=[]
        def during(token):
            observed.append(self.session.transcribe('req2',AudioSegment('seg2',0,b'xx'),snapshot=self.session.snapshot()).code)
            observed.append(self.session.generate('llm1','synthetic',snapshot=self.session.snapshot()).status)
        self.provider.before_return=during
        self.assertEqual(self.transcribe().status,'completed')
        self.assertEqual(observed,['busy','completed'])
        self.assertEqual((self.provider.calls,self.llm.calls),(1,1))

    def test_no_speech_does_not_invent_text_under_existing_final_event_contract(self):
        self.provider.no_speech=True
        result=self.transcribe()
        self.assertEqual((result.status,result.code),('rejected','invalid_provider_reply'))
        self.assertIsNone(result.output)


if __name__ == '__main__':unittest.main()
