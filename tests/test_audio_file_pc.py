"""Synthetic WAV and in-memory Groq only; no codecs/devices/network are loaded."""
from pathlib import Path
from tempfile import TemporaryDirectory
import wave,unittest,threading
from unittest.mock import patch
from backend.livecue.application.audio_file import inspect_file,context_prompt,FileAudioSource,AudioFileDenied
from backend.livecue.providers.contracts import FileAudioSegment,AudioSegment
from backend.livecue.application.dictation import DictationSession
from test_dictation_pc import MemoryHTTP,until
from test_groq_session import FakeStore,SYNTHETIC_KEY
from backend.livecue.application.groq_session import GroqSession
from backend.livecue.providers.groq_stt import GroqSTTProvider
from backend.livecue.providers.groq_llm import GroqLLMProvider
from backend.livecue.providers.groq_http import HTTPReply

def wav(path,seconds,quiet=None):
    with wave.open(str(path),'wb') as f:
        f.setnchannels(1);f.setsampwidth(2);f.setframerate(16000)
        for second in range(seconds):f.writeframesraw((b'\0\0' if quiet and quiet[0]<=second<quiet[1] else b'\1\x20')*16000)

class AudioFileTests(unittest.TestCase):
    def test_unsupported_wav_width_channels_rate_and_compression_are_rejected(self):
        with TemporaryDirectory() as folder:
            p=Path(folder)/'format.wav'
            for width,channels,rate in ((1,1,16000),(2,3,16000),(2,1,8000)):
                with self.subTest(width=width,channels=channels,rate=rate):
                    with wave.open(str(p),'wb') as f:
                        f.setnchannels(channels);f.setsampwidth(width);f.setframerate(rate);f.writeframes(b'\0'*(rate*channels*width))
                    with self.assertRaisesRegex(AudioFileDenied,'^wav_format_pending$'):inspect_file(p)
            wav(p,1)
            # Isolate the format guard even on Python builds that reject compressed
            # headers in wave.open before our reader can inspect metadata.
            with patch.object(wave.Wave_read,'getcomptype',return_value='ULAW'):
                with self.assertRaisesRegex(AudioFileDenied,'^wav_format_pending$'):inspect_file(p)
            raw=bytearray(p.read_bytes());raw[20:22]=(7).to_bytes(2,'little');p.write_bytes(raw)
            with self.assertRaises(AudioFileDenied):inspect_file(p)
    def test_file_mutated_during_scan_never_returns_a_plan(self):
        from backend.livecue.application.audio_file import Wav16
        with TemporaryDirectory() as folder:
            p=Path(folder)/'changing.wav';wav(p,1);read=Wav16.readframes
            def changed(audio,count):
                pcm=read(audio,count)
                with p.open('ab') as output:output.write(b'changed')
                return pcm
            with patch.object(Wav16,'readframes',changed):
                with self.assertRaisesRegex(AudioFileDenied,'^file_changed$'):inspect_file(p)
    def test_truncated_wav_is_rejected_without_padding_missing_samples(self):
        with TemporaryDirectory() as folder:
            p=Path(folder)/'short.wav';wav(p,1);p.write_bytes(p.read_bytes()[:-1000])
            with self.assertRaises(AudioFileDenied):inspect_file(p)
    def test_next_upload_prompt_uses_previous_chunk_last_sentence(self):
        from test_groq_stt import response
        prompts=[]
        class PromptHTTP(MemoryHTTP):
            def post(self,path,body,content_type,cancellation):
                prompts.append(body.split(b'name="prompt"\r\n\r\n')[1].split(b'\r\n--')[0].decode())
                if len(body)>=25_000_000:raise AssertionError('upload cap')
                return super().post(path,body,content_type,cancellation)
        http=PromptHTTP();http.plans.extend((response('앞 문장. 마지막 문장!'),response('다음 합성 구간.')))
        with TemporaryDirectory() as folder:
            d,access,http=self.run_file(folder,http,361);until(lambda:d.read().finished)
            self.assertEqual(prompts,['용어','용어 마지막 문장!']);self.assertEqual(d.file_progress,(2,2))
    def test_file_reply_can_exceed_live_text_cap_and_live_parser_keeps_cap(self):
        from test_groq_stt import response
        from backend.livecue.providers.groq_stt import transcript
        from backend.livecue.providers.groq_http import GroqError
        text='가'*3000
        with self.assertRaises(GroqError):transcript(response(text))
        with TemporaryDirectory() as folder:
            http=MemoryHTTP();http.plans.append(response(text));d,access,http=self.run_file(folder,http)
            until(lambda:d.read().finished);self.assertEqual(d.read().rows[0].text,text)
    def test_stereo_48khz_is_converted_to_mono_16khz_in_memory(self):
        with TemporaryDirectory() as folder:
            p=Path(folder)/'stereo.wav'
            with wave.open(str(p),'wb') as f:
                f.setnchannels(2);f.setsampwidth(2);f.setframerate(48000);f.writeframes(b'\0\x20\0\0'*48000)
            plan=inspect_file(p);self.assertEqual(plan.frames,16000)
            source=FileAudioSource(plan);source.start(user_started=True)
            try:self.assertEqual(source.read().pcm16,b'\0\x10'*16000)
            finally:source.stop()
    def setUp(self):
        for target in ('socket.socket','socket.create_connection','subprocess.Popen'):
            guard=patch(target,side_effect=AssertionError('synthetic file test only'));guard.start();self.addCleanup(guard.stop)
    def test_short_no_silence_and_longest_silence_boundaries(self):
        with TemporaryDirectory() as folder:
            p=Path(folder)/'synthetic.wav'
            for seconds,quiet,expected in ((3,None,3),(700,None,360),(700,(270,290),280)):
                wav(p,seconds,quiet);plan=inspect_file(p)
                self.assertEqual(plan.spans[0],(0,expected*16000));self.assertEqual(plan.spans[-1][1],seconds*16000)
                self.assertTrue(all(a[1]==b[0] for a,b in zip(plan.spans,plan.spans[1:])))
                self.assertTrue(all(end-start<=360*16000 for start,end in plan.spans))
                self.assertEqual(list(Path(folder).iterdir()),[p])
    def test_prompt_preserves_hint_and_only_last_sentence_with_byte_token_upper_bound(self):
        self.assertEqual(context_prompt('용어','앞 문장. 마지막 문장!'),'용어 마지막 문장!')
        for hint in ('용어','가'*300):
            value=context_prompt(hint,'나'*300)
            self.assertLessEqual(len(value.encode()),224);self.assertTrue(value.startswith(hint.encode()[:224].decode('utf-8','ignore')))
    def test_pending_formats_and_changed_file_are_rejected(self):
        with TemporaryDirectory() as folder:
            p=Path(folder)/'synthetic.mp3';p.write_bytes(b'synthetic')
            with self.assertRaisesRegex(AudioFileDenied,'format_pending'):inspect_file(p)
            p=Path(folder)/'synthetic.wav';wav(p,1);plan=inspect_file(p);wav(p,2)
            with self.assertRaises(AudioFileDenied):FileAudioSource(plan).start(user_started=True)
    def test_cancelled_scan_and_separate_live_port_limits(self):
        with TemporaryDirectory() as folder:
            p=Path(folder)/'s.wav';wav(p,1)
            with self.assertRaises(AudioFileDenied):inspect_file(p,cancelled=lambda:True)
        with self.assertRaises(ValueError):AudioSegment('live',0,b'\0'*32000*13)
        self.assertLess(len(FileAudioSegment('file',0,b'\0'*32000*360).pcm16)+1000,25_000_000)
    def run_file(self,folder,http=None,seconds=3,limit=False):
        p=Path(folder)/'synthetic.wav';wav(p,seconds);plan=inspect_file(p);http=http or MemoryHTTP()
        access=GroqSession(store=FakeStore(),stt=GroqSTTProvider(transport=http),llm=GroqLLMProvider(transport=http))
        d=DictationSession(access,source_factory=lambda:FileAudioSource(plan,hint='용어'));self.addCleanup(access.close)
        if limit:
            from backend.livecue.application.groq_usage import AudioLimits
            access.usage.limits[access.stt.settings.model]=AudioLimits(asd=10.,ash=10.)
            access.usage.reserve(access.stt.settings.model,10.)
        def clean():d.close();http.close();self.assertTrue(d.wait_closed(3))
        self.addCleanup(clean);d.select('dictation');access.register_key(SYNTHETIC_KEY)
        access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True);access.session.resume()
        d.start(user_started=True);return d,access,http
    def test_file_result_uses_existing_transcript_export_without_audio_temp_files(self):
        with TemporaryDirectory() as folder:
            d,access,http=self.run_file(folder);until(lambda:d.read().finished)
            self.assertEqual(len(d.read().rows),1);self.assertEqual(access.view().tokens,0);self.assertEqual(len(http.calls),1)
            d.save(folder,user_confirmed=True);until(lambda:not d.read().saving)
            self.assertEqual(sorted(p.suffix for p in Path(folder).iterdir()),['.txt','.wav'])
    def test_cancel_discards_inflight_and_unsent_chunks(self):
        with TemporaryDirectory() as folder:
            http=MemoryHTTP();http.block=True;http.release.clear()
            # configure/enable closes the transport, so clear immediately in post.
            post=http.post
            def blocked(*args):http.release.clear();return post(*args)
            with patch.object(http,'post',side_effect=blocked):
                d,access,http=self.run_file(folder,http,361);self.assertTrue(http.entered.wait(2))
                d.interrupt();access.session.stop();http.release.set();self.assertTrue(d.wait_closed(3))
            self.assertEqual(d.read().rows,());self.assertEqual(len(http.calls),1)
    def test_429_stops_before_next_chunk(self):
        class RateHTTP(MemoryHTTP):
            def post(self,*args):self.calls.append('429');return HTTPReply(429,{},b'ignored')
        with TemporaryDirectory() as folder:
            d,access,http=self.run_file(folder,RateHTTP(),361);until(lambda:not d.read().active)
            self.assertEqual(len(http.calls),1);self.assertEqual(d.read().rows,())
            self.assertTrue(d.read().finished)
    def test_local_audio_limit_stops_without_upload(self):
        with TemporaryDirectory() as folder:
            d,access,http=self.run_file(folder,limit=True);until(lambda:d.read().finished)
            self.assertEqual(http.calls,[]);self.assertEqual(d.read().rows,())
