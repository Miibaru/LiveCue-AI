"""88: synthetic file/HTTP boundaries, no device or real service."""
import unittest,time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import test_audio_file_pc as files
import test_groq_live_http as http_fixture
from test_groq_stt import response
from backend.livecue.application.audio_file import FileAudioSource,Wav16,inspect_file,AudioFileDenied
from backend.livecue.providers.groq_http import GroqHTTP,HTTPReply,GroqError
from backend.livecue.providers.contracts import FileAudioSegment

class FileBoundaryTests(unittest.TestCase):
    def test_file_segment_cap_and_provider_dispatch_reach_file_http_not_live_budget(self):
        with self.assertRaises(ValueError):FileAudioSegment('too-long',0,b'\0'*(361*32000))
        fixture=files.AudioFileTests();fixture.setUp();calls=[]
        def fake_post(client,path,body,content_type,cancellation,timeout,maximum,**kwargs):
            calls.append((len(body),timeout,maximum,cancellation._deadline-cancellation._clock()))
            return HTTPReply(200,{},response('합성 파일 전사.'))
        try:
            with TemporaryDirectory() as folder,patch.object(GroqHTTP,'_post',fake_post):
                d,access,transport=fixture.run_file(folder,GroqHTTP(),360);files.until(lambda:d.read().finished)
                self.assertEqual(len(d.read().rows),1)
            size,timeout,maximum,deadline=calls[0]
            self.assertGreater(size,11_520_000);self.assertLess(size,25_000_000)
            self.assertEqual((timeout,maximum),(120,24999999));self.assertGreater(deadline,120);self.assertLessEqual(deadline,125)
        finally:fixture.doCleanups()
    def test_six_minute_upload_reaches_production_http_with_bounded_file_deadline(self):
        original=GroqHTTP.post_file
        def file_post(client,path,body,content_type,token):
            return original(client,b'\0'*11_520_000,content_type,token,seconds=360)
        fixture=http_fixture.ExternalHTTPTests()
        with patch.object(GroqHTTP,'post',file_post):seen=fixture.fake_call()
        self.assertEqual(seen['timeout'],120)
        self.assertEqual(seen['path'],'/openai/v1/audio/transcriptions')
        client=GroqHTTP('http://127.0.0.1')
        with self.assertRaisesRegex(GroqError,'^invalid_http_request$'):client.post('/openai/v1/audio/transcriptions',b'\0'*1_000_001,'x',fixture.token())
        with self.assertRaisesRegex(GroqError,'^invalid_http_request$'):client.post_file(b'\0'*25_000_000,'x',fixture.token(),seconds=360)
        self.assertEqual(client.timeout,2)

    def test_changed_file_during_read_is_discarded(self):
        with TemporaryDirectory() as folder:
            p=Path(folder)/'a.wav';files.wav(p,2);source=FileAudioSource(inspect_file(p));source.start(user_started=True)
            read=source.audio.readframes
            def changed(n):
                pcm=read(n)
                with p.open('ab') as f:f.write(b'changed')
                return pcm
            try:
                with patch.object(source.audio,'readframes',side_effect=changed):
                    with self.assertRaises(AudioFileDenied):source.read()
                self.assertEqual(source.index,0)
            finally:source.stop()

    def test_file_source_requires_explicit_start(self):
        with TemporaryDirectory() as folder:
            p=Path(folder)/'a.wav';files.wav(p,1);plan=inspect_file(p)
            for flag in (False,None,1):
                source=FileAudioSource(plan)
                with self.assertRaises(AudioFileDenied):source.start(user_started=flag)
                self.assertIsNone(source.audio)

    def test_more_than_two_hours_header_is_rejected_before_read(self):
        with TemporaryDirectory() as folder:
            p=Path(folder)/'a.wav';files.wav(p,1);init=Wav16.__init__
            def oversized(audio,path):init(audio,path);audio.frames=7200*16000+1
            with patch.object(Wav16,'__init__',oversized),patch.object(Wav16,'readframes',side_effect=AssertionError('no read')) as read:
                with self.assertRaisesRegex(AudioFileDenied,'wav_format_pending'):inspect_file(p)
                read.assert_not_called()

    def test_429_then_success_keeps_confirmed_result_and_stops_unsent_chunks(self):
        fixture=files.AudioFileTests();fixture.setUp()
        try:
            class RecoveringHTTP(files.MemoryHTTP):
                def post(self,*args):
                    self.calls.append('synthetic')
                    return HTTPReply(429,{'retry-after':'0'},b'') if len(self.calls)==1 else HTTPReply(200,{},response('합성 확정 문장.'))
            http=RecoveringHTTP()
            with TemporaryDirectory() as folder:
                with patch('backend.livecue.providers.groq_stt.time.sleep'):
                    d,access,http=fixture.run_file(folder,http,721);files.until(lambda:d.read().finished)
                self.assertTrue(access.stt.file_rate_limited)
                self.assertEqual(len(http.calls),2);self.assertEqual(len(d.read().rows),1)
                self.assertTrue(access.session.snapshot().closed)
        finally:fixture.doCleanups()

    def test_non_groq_file_dispatch_rejected_before_provider(self):
        import test_engine_contracts as engines
        fixture=engines.EngineContractTests();fixture.setUp()
        try:
            session=fixture.session;session.resume();snap=session.snapshot()
            result=session.transcribe('file-check',FileAudioSegment('file',0,b'\0'*32000),snapshot=snap)
            self.assertEqual(result.status,'rejected');self.assertEqual(result.code,'invalid_input')
        finally:fixture.doCleanups()

    def test_confirmed_429_stops_file_loop_even_if_session_stop_ack_is_delayed(self):
        from backend.livecue.application.engine_session import EngineSession
        fixture=files.AudioFileTests();fixture.setUp()
        class RecoveringHTTP(files.MemoryHTTP):
            def post(self,*args):
                self.calls.append('synthetic')
                return HTTPReply(429,{'retry-after':'0'},b'') if len(self.calls)==1 else HTTPReply(200,{},response('합성 확정 문장.'))
        try:
            with TemporaryDirectory() as folder,patch.object(EngineSession,'stop',autospec=True) as stop:
                d,access,http=fixture.run_file(folder,RecoveringHTTP(),721);self.assertTrue(d.wait_closed(3))
                self.assertEqual(len(http.calls),2);self.assertEqual(len(d.read().rows),1)
                stop.assert_called_once_with(access.session)
        finally:fixture.doCleanups()
