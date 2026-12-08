import socket,threading,time,unittest
from unittest.mock import patch
from backend.livecue.application.local_session_runtime import LocalSessionRuntime
from backend.livecue.application.local_auto_generation import LocalAutoGeneration
from backend.livecue.application.audio_source import FakeAudioSource
from backend.livecue.application.engine_session import EngineSession,LocalEngineRegistry
from backend.livecue.application.material_presentation import MaterialPresentation
from backend.livecue.application.presentation_contract import encode,validate
from backend.livecue.providers.local import LocalProvider
from backend.livecue.domain.audited_settings import LOCAL_STT,LOCAL_LLM
from backend.livecue.providers.contracts import ProviderInfo,STTReply,TranscriptEvent,STTCapabilities,AudioSegment
from backend.livecue.domain.engines import STTEngine,LLMEngine,EngineSettings
class STT(LocalProvider):
    engine=STTEngine.OPENVINO_WHISPER;capabilities=STTCapabilities();last_ms=1.0
    def __init__(self,stall=False):self.stall=stall;self.entered=threading.Event();self.closed=False
    def prepare(self,settings):self.settings=settings
    def transcribe(self,settings,identity,segment,cancel):
        self.entered.set()
        if self.stall:
            while not cancel.cancelled:time.sleep(.005)
            raise ValueError('cancelled')
        return STTReply(ProviderInfo(settings.provider,settings.model,settings.revision,settings.device,settings.device,False),(TranscriptEvent(segment.segment_id,1,'합성 로컬 연결 시험 발언입니다'),))
    def close(self):self.closed=True;return {'cleanup_verified':True}
class LLM(LocalProvider):
    engine=LLMEngine.LLAMA_CPP_GEMMA;last_ms=2.0
    def prepare(self,settings):pass
    def generate(self,*args):raise AssertionError('No implicit generation')
    def close(self):return {'cleanup_verified':True}
def until(fn,timeout=3):
    end=time.monotonic()+timeout
    while not fn():
        if time.monotonic()>=end:raise AssertionError('Timed out')
        time.sleep(.01)
class LocalRuntimeTests(unittest.TestCase):
    def make(self,stall=False):
        stt=STT(stall);llm=LLM();s=EngineSession('pc-runtime',LocalEngineRegistry((stt,),(llm,)),EngineSettings(LOCAL_STT,LOCAL_LLM))
        flow=MaterialPresentation(s,encoder=encode,validator=validate);source=FakeAudioSource();r=LocalSessionRuntime(s,flow,stt,llm,source)
        self.addCleanup(lambda:(r.shutdown(),r.wait_closed(5)));r.start();until(lambda:r.read().ready);return s,flow,source,r,stt
    def test_prepare_never_starts_mic_then_explicit_start_commits_and_pause_discards(self):
        s,f,source,r,stt=self.make();self.assertEqual(source.status().state,'off')
        with self.assertRaises(ValueError):r.listen()
        s.resume();r.listen(user_started=True);until(lambda:source.status().state=='on');source.feed(AudioSegment('s',0,b'\0\1'*16000));until(lambda:len(r.read().speech)==1)
        self.assertEqual(r.read().speech[0].origin,'local_stt');s.pause();r.pause();until(lambda:source.status().state=='off')
        r.shutdown();self.assertTrue(r.wait_closed());self.assertTrue(r.read().cleanup_confirmed);self.assertFalse(r.read().speech)
    def test_stop_cancels_active_original_token_and_erases_pending_speech(self):
        s,f,source,r,stt=self.make(stall=True);s.resume();r.listen(user_started=True);until(lambda:source.status().state=='on');source.feed(AudioSegment('s',0,b'\0\1'*16000))
        self.assertTrue(stt.entered.wait(2));r.shutdown();self.assertTrue(r.wait_closed());self.assertFalse(r.read().speech);self.assertEqual(r.metrics()['discarded'],1)
    def test_pc_only_fake_runtime_opens_no_socket_or_listener(self):
        with patch('socket.socket',side_effect=AssertionError('PC audio/runtime has no sockets')):
            s,f,source,r,stt=self.make();r.shutdown();self.assertTrue(r.wait_closed());self.assertTrue(r.read().cleanup_confirmed)
class LocalAutoTests(unittest.TestCase):
    def poll(self,s,t,**kw):return s.poll(t,enabled=True,paused=False,**kw)
    def test_debounce_keeps_latest_only(self):
        s=LocalAutoGeneration();s.observe('a','충분히 긴 발언입니다',0);s.observe('b','더 최근의 긴 발언입니다',1)
        self.assertIsNone(self.poll(s,2));self.assertEqual(self.poll(s,2.5),'b');self.assertIsNone(s.pending)
    def test_short_and_repeated_speech_do_not_generate(self):
        s=LocalAutoGeneration();s.observe('a','네',0);self.assertIsNone(self.poll(s,2));s.observe('b','충분히 긴 발언입니다',2);self.assertEqual(self.poll(s,4),'b');s.observe('b','충분히 긴 발언입니다',5);self.assertIsNone(s.pending)
    def test_paused_disabled_and_interview_never_request(self):
        s=LocalAutoGeneration();s.observe('a','충분히 긴 발언입니다',0)
        self.assertIsNone(s.poll(2,enabled=False,paused=False));self.assertIsNone(s.poll(2,enabled=True,paused=True));self.assertIsNone(self.poll(s,2,mode='interview'))
    def test_stt_and_generation_busy_defer_without_queue(self):
        s=LocalAutoGeneration();s.observe('a','충분히 긴 발언입니다',0)
        self.assertIsNone(self.poll(s,2,stt_busy=True));self.assertIsNone(self.poll(s,2,generation_busy=True));self.assertEqual(self.poll(s,3),'a')
    def test_eight_second_success_gap(self):
        s=LocalAutoGeneration();s.observe('a','충분히 긴 발언입니다',0);self.poll(s,2);s.succeeded(3);s.observe('b','다른 충분한 발언입니다',4)
        self.assertIsNone(self.poll(s,10));self.assertEqual(self.poll(s,11),'b')
    def test_six_per_minute_and_total_4096_are_bounded(self):
        s=LocalAutoGeneration()
        for n in range(6):s.observe(str(n),'충분히 긴 발언입니다',n*2);self.assertEqual(self.poll(s,n*2+1.5),str(n))
        s.observe('six','충분히 긴 발언입니다',13);self.assertIsNone(self.poll(s,15));self.assertEqual(self.poll(s,62),'six')
        s.total=4096;s.observe('end','충분히 긴 발언입니다',63);self.assertIsNone(self.poll(s,66))
    def test_stop_clear_discards_pending(self):
        s=LocalAutoGeneration();s.observe('a','충분히 긴 발언입니다',0);s.clear();self.assertIsNone(self.poll(s,2))
    def test_admission_retry_is_once_and_pause_or_stop_blocks_it(self):
        s=LocalAutoGeneration();s.observe('a','충분히 긴 발언입니다',0);self.assertEqual(self.poll(s,2),'a')
        s.admission_failed('a',2);self.assertIsNone(self.poll(s,2.1))
        self.assertIsNone(s.poll(2.3,enabled=True,paused=True));self.assertEqual(self.poll(s,2.3),'a')
        s.admission_failed('a',2.3);self.assertIsNone(self.poll(s,8));self.assertEqual(s.total,2)
        s.observe('b','새로운 충분히 긴 발언입니다',9);self.assertEqual(self.poll(s,11),'b')
        s.admission_failed('b',11);s.clear();self.assertIsNone(self.poll(s,12))
