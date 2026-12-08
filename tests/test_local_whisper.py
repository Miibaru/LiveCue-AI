from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import time,unittest
from backend.livecue.providers.audited_transcript import AuditedTranscriptProvider as LocalWhisperProvider,hallucinated
from backend.livecue.domain.audited_settings import LOCAL_STT
from backend.livecue.providers.contracts import Identity,AudioSegment,Cancellation,STTReply,STTNoSpeech
from backend.livecue.application.engine_session import EngineSession,LocalEngineRegistry
from backend.livecue.domain.engines import EngineSettings
class FakeEngine:
    def __init__(self,text='실제 연결을 위한 합성 시험 발언입니다',device='GPU.0',fake=False):self.text=text;self.device=device;self.fake=fake;self.calls=[];self.action=lambda:None;self.closed=False
    def start(self):pass
    def request(self,command,**kw):
        self.calls.append((command,kw));self.action()
        return dict(type='ready' if command=='prepare' else 'text',actual_device=self.device,fake=self.fake,text=self.text,stt_ms=1.0)
    def abort(self):pass
    def close(self):self.closed=True;return {'cleanup_verified':True}
def worker(fn):
    with ThreadPoolExecutor(1) as pool:return pool.submit(fn).result(4)
class LocalWhisperTests(unittest.TestCase):
    def make(self,engine=None):
        engine=engine or FakeEngine();provider=LocalWhisperProvider(lambda:engine);worker(provider.prepare);self.addCleanup(provider.close);return provider,engine
    def call(self,p,pcm=b'\0\1'*16000,token=None):return worker(lambda:p.transcribe(LOCAL_STT,Identity('s',1,1,1,'r'),AudioSegment('a',0,pcm),token or Cancellation(time.monotonic()+5,time.monotonic)))
    def test_no_implicit_load_or_mic_at_construction(self):
        e=FakeEngine();p=LocalWhisperProvider(lambda:e);self.assertFalse(e.calls);self.assertIsNone(p.process)
    def test_original_token_and_actual_device(self):
        p,e=self.make();token=Cancellation(time.monotonic()+5,time.monotonic);r=self.call(p,token=token)
        self.assertIsInstance(r,STTReply);self.assertFalse(r.info.simulated);self.assertEqual(r.info.actual_device,'GPU.0');self.assertIs(e.calls[-1][1]['cancellation'],token)
    def test_silence_never_calls_model(self):
        p,e=self.make();self.assertIsInstance(self.call(p,b'\0'*32000),STTNoSpeech);self.assertEqual(len(e.calls),1)
    def test_short_noise_and_four_repeats_become_no_speech(self):
        for text in ('감사합니다','BGM','네','아','끝','같은 구절 같은 구절 같은 구절 같은 구절'):
            p,e=self.make(FakeEngine(text));self.assertIsInstance(self.call(p),STTNoSpeech)
        self.assertFalse(hallucinated('네, 이 시스템은 노트북에서 실행됩니다',1.5))
    def test_wrong_or_simulated_device_never_accepted(self):
        for engine in (FakeEngine(device='CPU'),FakeEngine(fake=True)):
            p=LocalWhisperProvider(lambda:engine)
            with self.assertRaises(ValueError):worker(p.prepare)
            self.assertTrue(engine.closed);self.assertEqual(len(engine.calls),1)
    def test_late_cancelled_reply_discarded(self):
        p,e=self.make();token=Cancellation(time.monotonic()+5,time.monotonic);e.action=token.cancel
        with self.assertRaises(ValueError):self.call(p,token=token)
    def test_local_registry_fence_accepts_only_current_reply(self):
        p,e=self.make();s=EngineSession('local-test',LocalEngineRegistry((p,)),EngineSettings(stt=LOCAL_STT));s.resume()
        try:self.assertEqual(worker(lambda:s.transcribe('r',AudioSegment('a',0,b'\0\1'*16000),snapshot=s.snapshot())).code,'local_envelope_valid')
        finally:s.stop()
