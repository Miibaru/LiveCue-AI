"""Counterfeit metadata/PCM only: shape validity is never native permission."""
from dataclasses import replace
import math,threading,unittest
from backend.livecue.providers.product_stt_contract import (PreparedLocalSTTRequest,PreparedSTTDenied,
    STTExecutionClass,valid_candidate_stt_reply,valid_candidate_stt_info)
from backend.livecue.providers.contracts import (Identity,AudioSegment,Cancellation,ProviderInfo,STTReply,STTNoSpeech,
    STTCapabilities,TranscriptEvent,valid_stt_reply)
from backend.livecue.domain.engines import STTSettings,STTEngine

class Clock:
    def __init__(self):self.value=10.0;self.error=False
    def __call__(self):
        if self.error:raise RuntimeError('synthetic-private-marker')
        return self.value

class ProductSTTContractTests(unittest.TestCase):
    def setUp(self):
        self.clock=Clock();self.identity=Identity('prepared-session',1,1,1,'r')
        self.settings=STTSettings(device='CPU');self.audio=AudioSegment('s',100,b'\0\0'*16)
        self.token=Cancellation(15,self.clock);self.caps=STTCapabilities()
    def scope(self,**changes):
        values=dict(source_sha256='a'*64,inputs_sha256='b'*64,resources_sha256='c'*64,registration_id='synthetic-registration')
        values.update(changes)
        return PreparedLocalSTTRequest(self.identity,self.settings,self.audio,self.token,**values)
    def matches(self,scope,**changes):
        values=dict(identity=self.identity,settings=self.settings,segment=self.audio,cancellation=self.token);values.update(changes)
        return scope.matches(**values)
    def reply(self,simulation=False,events=None):
        info=ProviderInfo(self.settings.provider,self.settings.model,self.settings.revision,'CPU',
            'simulated' if simulation else 'CPU',simulation)
        return STTReply(info,events or (TranscriptEvent('s',1,'합성 본문'),))
    def valid(self,reply,mode=STTExecutionClass.LOCAL_CPU,caps=None):
        return valid_candidate_stt_reply(reply,self.settings,self.audio,caps or self.caps,execution_class=mode)
    def test_original_request_token_and_source_metadata_bound_without_authority(self):
        scope=self.scope();self.assertTrue(self.matches(scope));self.assertEqual(len(scope.binding_sha256),64)
        self.assertNotEqual(scope.binding_sha256,self.scope(source_sha256='d'*64).binding_sha256)
        self.assertNotEqual(scope.binding_sha256,self.scope(inputs_sha256='d'*64).binding_sha256)
        self.assertNotEqual(scope.binding_sha256,self.scope(resources_sha256='d'*64).binding_sha256)
        self.assertNotEqual(scope.binding_sha256,self.scope(registration_id='other').binding_sha256)
        self.assertEqual(scope.input_kind,'synthetic_pcm');self.assertNotIn('합성',repr(scope))
        self.assertFalse(hasattr(scope,'execute'));self.assertFalse(hasattr(scope,'authorized'))
    def test_equal_identity_or_rewrapped_token_cannot_replace_original_objects(self):
        scope=self.scope()
        self.assertFalse(self.matches(scope,identity=replace(self.identity)))
        self.assertFalse(self.matches(scope,cancellation=Cancellation(15,self.clock)))
        self.assertTrue(self.matches(scope))
    def test_request_pcm_segment_start_revision_and_setting_changes_rejected(self):
        scope=self.scope()
        for audio in (replace(self.audio,segment_id='other'),replace(self.audio,start_sample=101),replace(self.audio,pcm16=b'\0\0'*15)):
            self.assertFalse(self.matches(scope,segment=audio))
        self.assertFalse(self.matches(scope,settings=replace(self.settings,device='GPU.0')))
        object.__setattr__(self.identity,'epoch',2);self.assertFalse(self.matches(scope))
    def test_cancel_and_exact_deadline_are_terminal(self):
        scope=self.scope();self.clock.value=15;self.assertFalse(self.matches(scope))
        self.clock.value=11;self.assertFalse(self.matches(scope))
        self.clock.value=10;self.token=Cancellation(15,self.clock);scope=self.scope();self.token.cancel()
        self.assertFalse(self.matches(scope))
    def test_original_clock_event_and_deadline_cannot_be_replaced(self):
        for field,value in (('_clock',lambda:10),('_event',threading.Event()),('_deadline',16)):
            self.token=Cancellation(15,self.clock);scope=self.scope();setattr(self.token,field,value)
            self.assertFalse(self.matches(scope))
    def test_clock_reversal_nan_and_exception_fail_closed_without_body(self):
        for value in (9,float('nan'),float('inf')):
            self.clock.value=10;self.token=Cancellation(15,self.clock);scope=self.scope();self.clock.value=value
            self.assertFalse(self.matches(scope))
        self.clock.value=10;self.token=Cancellation(15,self.clock);scope=self.scope()
        self.clock.error=True
        self.assertFalse(self.matches(scope))
    def test_probe_sixty_second_budget_is_not_a_product_request_budget(self):
        for deadline in (10,15.001,70,float('nan')):
            self.token=Cancellation(deadline,self.clock)
            with self.assertRaises(PreparedSTTDenied):self.scope()
    def test_hash_and_registration_shape_fixed_and_cpu_only(self):
        for changes in ({'source_sha256':'bad'},{'inputs_sha256':'A'*64},{'resources_sha256':True},{'registration_id':'../path'}):
            with self.assertRaises(PreparedSTTDenied):self.scope(**changes)
        self.settings=STTSettings(device='GPU.0')
        with self.assertRaises(PreparedSTTDenied):self.scope()
    def test_local_claim_shape_is_distinct_from_simulation_and_old_session_rejects_it(self):
        claim=self.reply();self.assertTrue(self.valid(claim))
        self.assertFalse(valid_stt_reply(claim,self.settings,self.audio,self.caps))
        self.assertFalse(self.valid(claim,STTExecutionClass.SIMULATION))
        self.assertFalse(self.valid(self.reply(True)));self.assertTrue(self.valid(self.reply(True),STTExecutionClass.SIMULATION))
    def test_actual_mode_or_hardware_cannot_be_chosen_by_string_bool_or_claim(self):
        for mode in ('local_cpu',True,None):self.assertFalse(self.valid(self.reply(),mode))
        info=self.reply().info
        for changed in (replace(info,actual_device='GPU.0'),replace(info,simulated=1),replace(info,configured_device='GPU.0'),
                replace(info,model='other'),replace(info,revision='other')):
            self.assertFalse(self.valid(replace(self.reply(),info=changed)))
    def test_no_speech_is_distinct_and_plain_empty_transcript_rejected(self):
        claim=self.reply();self.assertTrue(self.valid(STTNoSpeech(claim.info,'s')))
        self.assertFalse(self.valid(replace(claim,events=(TranscriptEvent('s',1,''),))))
        self.assertFalse(self.valid(STTNoSpeech(claim.info,'wrong')))
    def test_bounded_text_revisions_final_order_and_optional_scores_preserved(self):
        reply=self.reply();event=reply.events[0]
        for events in ((replace(event,revision=True),),(replace(event,revision=0),),(replace(event,text='x'*2001),),
                (replace(event,text='\ud800'),),(replace(event,is_final=False),),(event,event),
                (replace(event,confidence=.5),),(replace(event,start_sample=100,end_sample=102),)):
            self.assertFalse(self.valid(replace(reply,events=events)))
        events=(replace(event,is_final=False),replace(event,revision=2))
        self.assertTrue(self.valid(replace(reply,events=events),caps=STTCapabilities(partial_transcripts=True)))
    def test_timestamp_and_confidence_ranges_remain_capability_gated(self):
        reply=self.reply();event=replace(reply.events[0],start_sample=100,end_sample=116,confidence=.5)
        caps=STTCapabilities(timestamps=True,confidence=True)
        self.assertTrue(self.valid(replace(reply,events=(event,)),caps=caps))
        for changed in (replace(event,start_sample=99),replace(event,end_sample=117),replace(event,confidence=float('nan')),
                replace(event,confidence=True),replace(event,confidence=1.01)):
            self.assertFalse(self.valid(replace(reply,events=(changed,)),caps=caps))
    def test_simulation_candidate_matches_existing_contract_vectors_without_metadata_rewrite(self):
        for provider in (STTEngine.OPENVINO_WHISPER,STTEngine.GEMINI_LIVE):
            settings=self.settings if provider is STTEngine.OPENVINO_WHISPER else STTSettings(provider,'gemini','rev','cloud')
            info=ProviderInfo(provider,settings.model,settings.revision,settings.device)
            event=TranscriptEvent('s',1,'합성 본문')
            for reply in (STTReply(info,(event,)),STTNoSpeech(info,'s'),STTReply(info,()),
                    STTReply(info,(replace(event,text=''),)),STTReply(info,(event,event)),
                    STTReply(replace(info,actual_device='CPU',simulated=False),(event,))):
                original_info=reply.info;before=tuple(vars(reply.info).items())
                old=valid_stt_reply(reply,settings,self.audio,self.caps)
                new=valid_candidate_stt_reply(reply,settings,self.audio,self.caps,execution_class=STTExecutionClass.SIMULATION)
                self.assertEqual(old,new);self.assertIs(reply.info,original_info);self.assertEqual(tuple(vars(reply.info).items()),before)

if __name__=='__main__':unittest.main()
