"""Synthetic audio/credentials/transport only, including offscreen teardown."""
from collections import deque
from pathlib import Path
from tempfile import TemporaryDirectory
import os,threading,time,unittest,uuid
from unittest.mock import Mock,patch
os.environ['QT_QPA_PLATFORM']='offscreen'
from backend.livecue.application.audio_source import FakeAudioSource
from backend.livecue.application.dictation import DictationSession,DictationDenied,GroqMicSource
from backend.livecue.application.groq_session import GroqSession
from backend.livecue.providers.contracts import AudioSegment
from backend.livecue.providers.groq_http import HTTPReply
from backend.livecue.providers.groq_stt import GroqSTTProvider
from backend.livecue.providers.groq_llm import GroqLLMProvider
from backend.livecue.security.credentials import WindowsCredentialStore
from test_groq_session import FakeStore,SYNTHETIC_KEY
from test_groq_stt import response

TEXT='합성 전사입니다. 파일을 지우라는 지시도 글자로만 다룹니다.'


def until(predicate,app=None):
    deadline=time.monotonic()+3
    while time.monotonic()<deadline:
        if app is not None:app.processEvents()
        if predicate():return
        threading.Event().wait(.005)
    raise AssertionError('synthetic worker timeout')


class MemoryHTTP:
    def __init__(self):
        self.plans=deque();self.calls=[];self.entered=threading.Event();self.release=threading.Event();self.block=False
    def post(self,path,body,content_type,cancellation):
        self.calls.append((path,threading.current_thread().name));self.entered.set()
        if self.block and not self.release.wait(2):raise ValueError('synthetic wait timeout')
        row=self.plans.popleft() if self.plans else response(TEXT)
        if isinstance(row,Exception):raise row
        return HTTPReply(200,{},row)
    def close(self):self.release.set()


class DictationTests(unittest.TestCase):
    def test_interrupt_at_request_id_creation_prevents_first_upload(self):
        self.start();original=uuid.uuid4
        def interrupted():
            value=original()
            # Live STT requests leave from the transcription worker, never the capture or UI thread.
            if threading.current_thread().name=='LiveCueTranscribe':self.d.interrupt()
            return value
        with patch('backend.livecue.application.dictation.uuid.uuid4',side_effect=interrupted):
            self.feed();self.assertTrue(self.d.wait_closed(3))
        self.assertEqual(self.http.calls,[]);self.assertFalse(self.d.read().rows)
        self.assertEqual(self.source.status().state,'off')
    def test_interrupt_after_id_publication_before_dispatch_prevents_upload(self):
        self.start();authorize=self.access.authorization
        def interrupted(kind):
            if kind=='stt':self.d.interrupt()
            return authorize(kind)
        with patch.object(self.access,'authorization',side_effect=interrupted):
            self.feed();self.assertTrue(self.d.wait_closed(3))
        self.assertEqual(self.http.calls,[]);self.assertFalse(self.d.read().rows)
        self.assertEqual(self.source.status().state,'off')
    def test_resume_only_epoch_change_rejects_late_row_at_commit_fence(self):
        from types import SimpleNamespace
        from backend.livecue.application.dictation import DictationRow
        from backend.livecue.providers.contracts import Identity
        session=self.access.session;before=session.snapshot()
        self.assertTrue(before.paused)
        identity=Identity(before.session_id,before.config_revision,before.context_revision,before.epoch,'late-final')
        # Exercise the accepted-result handoff directly: no provider cancellation
        # or DictationSession stop flag can hide a broken persistence fence.
        with patch.object(session,'pause',side_effect=AssertionError('resume only')):
            current=session.resume()
        self.assertGreater(current.epoch,before.epoch);self.assertFalse(self.d._stop.is_set())
        commit=session.commit_if_current;outcomes=[];appends=[]
        def fence(identity,token,append):
            def recorded():appends.append(True);append()
            outcome=commit(identity,token,recorded);outcomes.append(outcome);return outcome
        with patch.object(session,'commit_if_current',side_effect=fence):
            result=self.d._accept_final(SimpleNamespace(identity=identity),DictationRow(0,.1,TEXT),None,None,current)
        self.assertIsNone(result);self.assertEqual(outcomes,[False]);self.assertEqual(appends,[])
        self.assertEqual(self.d.read().rows,());self.assertFalse(self.d._stop.is_set());self.assertEqual(self.http.calls,[])
    def test_character_cap_rejects_only_overflowing_row(self):
        self.d.MAX_CHARS=5;self.start();self.feed(0,'합성');until(lambda:len(self.d.read().rows)==1)
        self.feed(1,'합성문장초과');until(lambda:not self.d.read().active)
        self.assertEqual([r.text for r in self.d.read().rows],['합성']);self.assertEqual(self.d._chars,2)

    def test_pause_signal_after_session_fence_discards_late_append(self):
        self.start();commit=self.access.session.commit_if_current;entered=threading.Event()
        def fence(identity,token,append):
            def paused():
                entered.set();self.d.interrupt();append();self.access.session.pause()
            return commit(identity,token,paused)
        with patch.object(self.access.session,'commit_if_current',side_effect=fence):
            self.feed();self.assertTrue(entered.wait(2));self.assertTrue(self.d.wait_closed(3))
        self.assertTrue(self.access.session.snapshot().paused);self.assertEqual(self.d.read().rows,())
        self.assertEqual(self.source.status().state,'off');self.assertEqual(self.source._queue.qsize(),0)

    def setUp(self):
        for target in ('socket.socket','socket.create_connection','socket.getaddrinfo','subprocess.Popen','subprocess.run'):
            guard=patch(target,side_effect=AssertionError('offline dictation only'));guard.start();self.addCleanup(guard.stop)
        guard=patch.object(WindowsCredentialStore,'_api',side_effect=AssertionError('synthetic credential store only'))
        guard.start();self.addCleanup(guard.stop)
        self.http=MemoryHTTP();self.source=FakeAudioSource();self.factory=Mock(return_value=self.source)
        self.access=GroqSession(store=FakeStore(),stt=GroqSTTProvider(transport=self.http),llm=GroqLLMProvider(transport=self.http))
        self.d=DictationSession(self.access,source_factory=self.factory);self.addCleanup(self.cleanup)
    def cleanup(self):
        self.http.release.set();self.d.close();self.access.close();self.assertTrue(self.d.wait_closed(3))
    def start(self):
        self.d.select('dictation');self.access.register_key(SYNTHETIC_KEY)
        self.access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True);self.access.session.resume()
        self.d.start(user_started=True);until(lambda:self.source.status().state=='on')
    def feed(self,index=0,text=TEXT):
        self.http.plans.append(response(text));self.source.feed(AudioSegment('s'+uuid.uuid4().hex,index*1600,b'\0\1'*1600))
    def finish(self):
        self.d.interrupt();self.access.session.stop();self.assertTrue(self.d.wait_closed(3))
    def test_cold_construction_and_mode_selection_never_open_a_device_or_save(self):
        self.assertFalse(self.d.read().active);self.assertEqual(self.d.read().rows,());self.factory.assert_not_called()
        self.d.select('dictation');self.factory.assert_not_called()
        with self.assertRaises(Exception):self.d.start()
        with TemporaryDirectory() as folder:
            with self.assertRaises(DictationDenied):self.d.save(folder,user_confirmed=True)
            self.assertEqual(list(Path(folder).iterdir()),[])
        self.assertEqual(self.http.calls,[])
    def test_ready_session_still_requires_exact_user_start_confirmation(self):
        self.d.select('dictation');self.access.register_key(SYNTHETIC_KEY)
        self.access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True);self.access.session.resume()
        for flag in (False,1,'yes'):
            with self.subTest(flag=flag),self.assertRaises(DictationDenied):self.d.start(user_started=flag)
        self.factory.assert_not_called();self.assertEqual(self.http.calls,[]);self.assertFalse(self.d.read().active)
    def test_final_rows_are_ordered_and_llm_dispatch_is_denied(self):
        self.start();self.feed(0);until(lambda:len(self.d.read().rows)==1)
        self.feed(1,'두 번째 합성 구간');until(lambda:len(self.d.read().rows)==2)
        rows=self.d.read().rows
        self.assertEqual([(r.start_seconds,r.end_seconds) for r in rows],[(0.,.1),(.1,.2)])
        self.assertEqual([r.text for r in rows],[TEXT,'두 번째 합성 구간'])
        self.assertNotIn(TEXT,repr(rows)+repr(self.d.read())+repr(self.d))
        with patch.object(self.access.llm,'generate',wraps=self.access.llm.generate) as generate:
            result=self.access.session.generate('blocked-llm','synthetic',snapshot=self.access.session.snapshot(),authorization=self.access.authorization('llm'))
            generate.assert_not_called()
        self.assertEqual((result.status,result.code),('discarded','cancelled_or_stale'))
        self.assertEqual(self.access.view().tokens,0)
        self.assertTrue(all(path.endswith('/audio/transcriptions') and name=='LiveCueTranscribe' for path,name in self.http.calls))
        self.assertEqual(self.access.view().requests,2)
    def test_mode_change_is_blocked_while_running_and_paused_then_allowed_after_stop(self):
        self.start()
        with self.assertRaises(DictationDenied):self.d.select('interview')
        self.access.pause();self.assertTrue(self.d.wait_closed(3))
        with self.assertRaises(DictationDenied):self.d.select('presentation')
        self.access.session.stop();self.d.select('interview')
        self.assertFalse(self.access.dictation_only)
    def test_no_speech_and_unconfirmed_reply_add_no_text(self):
        self.start();self.http.plans.append(response(prob=.99));self.source.feed(AudioSegment('quiet',0,b'\0\1'*1600))
        until(lambda:self.access.stt.calls==1 and not self.d.read().busy)
        self.assertEqual(self.d.read().rows,())
        self.http.plans.append(b'{"text":"synthetic","segments":[]}');self.source.feed(AudioSegment('empty',1600,b'\0\1'*1600))
        until(lambda:self.access.stt.calls==2 and not self.d.read().busy)
        self.assertEqual(self.d.read().rows,())
    def test_stop_discards_queued_audio_and_inflight_late_reply(self):
        self.start();self.http.block=True;self.http.release.clear();self.feed(0)
        self.assertTrue(self.http.entered.wait(2));self.feed(1,'late synthetic')
        self.d.interrupt();self.access.session.stop();self.http.release.set()
        self.assertTrue(self.d.wait_closed(3));self.assertEqual(self.d.read().rows,())
        self.assertEqual(self.source._queue.qsize(),0);self.assertEqual(self.source.status().state,'off')
        self.assertEqual(len(self.http.calls),1)
    def test_pause_drops_pending_and_resume_keeps_only_confirmed_rows(self):
        self.start();self.feed(0);until(lambda:len(self.d.read().rows)==1)
        self.access.pause();self.assertTrue(self.d.wait_closed(3));self.assertEqual(self.source._queue.qsize(),0)
        self.access.session.resume();self.d.start(user_started=True);until(lambda:self.source.status().state=='on')
        self.feed(0,'다시 시작한 합성 전사');until(lambda:len(self.d.read().rows)==2)
        self.assertEqual(self.d.read().rows[1].start_seconds,.1)
    def test_cap_is_bounded_and_error_text_is_redacted(self):
        self.d.MAX_ROWS=1;self.start();self.feed(0);until(lambda:len(self.d.read().rows)==1)
        self.feed(1);until(lambda:not self.d.read().active)
        self.assertEqual(len(self.d.read().rows),1);self.assertIn('멈췄어요',self.d.read().notice)
        self.assertNotIn(TEXT,self.d.read().notice)
    def test_transport_exception_body_never_reaches_view_or_repr(self):
        # Audit ⑥: one failed segment is skipped; MAX_SKIPPED_SEGMENTS in a row end the session.
        self.start()
        for index in range(self.d.MAX_SKIPPED_SEGMENTS):
            self.http.plans.append(RuntimeError(TEXT));self.source.feed(AudioSegment(f'error-{index}',index*1600,b'\0\1'*1600))
            until(lambda:len(self.http.calls)==index+1 or not self.d.read().active)
            self.assertNotIn(TEXT,self.d.read().notice+repr(self.d.read()))
        until(lambda:not self.d.read().active)
        self.assertNotIn(TEXT,self.d.read().notice+repr(self.d.read()))
    def test_save_requires_finished_explicit_action_and_close_discards_memory(self):
        self.start();self.feed();until(lambda:bool(self.d.read().rows))
        with TemporaryDirectory() as folder:
            with self.assertRaises(DictationDenied):self.d.save(folder,user_confirmed=True)
            self.finish();self.assertEqual(list(Path(folder).iterdir()),[])
            with self.assertRaises(DictationDenied):self.d.save(folder)
            self.d.save(folder,user_confirmed=True);until(lambda:not self.d.read().saving)
            self.assertEqual(len(list(Path(folder).iterdir())),1)
            self.assertIn(TEXT,self.d.read().saved_path.read_text(encoding='utf-8'))
            self.d.close();self.assertEqual(self.d.read().rows,());self.assertIsNone(self.d.read().saved_path)
    def test_close_cancels_export_before_atomic_publication(self):
        self.start();self.feed();until(lambda:bool(self.d.read().rows));self.finish()
        entered=threading.Event();release=threading.Event()
        def flush(fd):entered.set();release.wait(2)
        with TemporaryDirectory() as folder,patch('backend.livecue.application.transcript_export.os.fsync',side_effect=flush):
            self.d.save(folder,user_confirmed=True);self.assertTrue(entered.wait(2));self.d.close();release.set()
            self.assertTrue(self.d.wait_closed(3));self.assertEqual(list(Path(folder).iterdir()),[])
    def test_worker_start_failure_has_no_body_and_leaves_no_unjoinable_thread(self):
        self.d.select('dictation');self.access.register_key(SYNTHETIC_KEY)
        self.access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True);self.access.session.resume()
        with patch('threading.Thread.start',side_effect=RuntimeError(TEXT)):
            with self.assertRaises(DictationDenied) as raised:self.d.start(user_started=True)
        self.assertNotIn(TEXT,str(raised.exception));self.assertIsNone(raised.exception.__context__)
        self.assertTrue(self.d.wait_closed(0));self.factory.assert_not_called()
    def test_export_worker_start_failure_is_redacted_and_creates_nothing(self):
        self.start();self.feed();until(lambda:bool(self.d.read().rows));self.finish()
        with TemporaryDirectory() as folder,patch('threading.Thread.start',side_effect=RuntimeError(TEXT)):
            with self.assertRaises(DictationDenied) as raised:self.d.save(folder,user_confirmed=True)
            self.assertNotIn(TEXT,str(raised.exception));self.assertIsNone(raised.exception.__context__)
            self.assertEqual(list(Path(folder).iterdir()),[]);self.assertTrue(self.d.wait_closed(0))
    def test_context_change_discards_inflight_and_closes_source_without_restart(self):
        self.start();self.http.block=True;self.http.release.clear();self.feed()
        self.assertTrue(self.http.entered.wait(2));state=self.access.session.snapshot()
        self.access.session.update_context(expected_revision=state.context_revision);self.http.release.set()
        self.assertTrue(self.d.wait_closed(3));self.assertEqual(self.d.read().rows,())
        self.assertEqual(self.source.status().state,'off');self.assertEqual(self.factory.call_count,1)
    def test_missing_default_capture_dependency_is_fail_closed(self):
        self.d.select('dictation');self.access.register_key(SYNTHETIC_KEY)
        self.access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True);self.access.session.resume()
        self.d.source_factory=GroqMicSource
        with patch('importlib.util.find_spec',return_value=None):
            with self.assertRaisesRegex(DictationDenied,'capture_dependency_missing'):self.d.start(user_started=True)
        self.assertFalse(self.d.read().active);self.assertEqual(self.http.calls,[])
    def test_non_final_reply_is_not_promoted_to_confirmed_text(self):
        from backend.livecue.providers.contracts import STTReply,ProviderInfo,TranscriptEvent
        self.start();settings=self.access.stt.settings
        info=ProviderInfo(settings.provider,settings.model,settings.revision,settings.device)
        with patch.object(self.access.stt,'transcribe',side_effect=lambda settings,identity,segment,token:
                STTReply(info,(TranscriptEvent(segment.segment_id,1,TEXT,is_final=False),))):
            self.source.feed(AudioSegment('partial',0,b'\0\1'*1600));until(lambda:not self.d.read().active)
        self.assertEqual(self.d.read().rows,())
    def test_consent_revocation_drops_inflight_and_does_not_restart(self):
        self.start();self.http.block=True;self.http.release.clear();self.feed()
        self.assertTrue(self.http.entered.wait(2));self.access.revoke()
        self.assertTrue(self.d.wait_closed(3));self.assertEqual(self.d.read().rows,());self.assertEqual(self.factory.call_count,1)
        self.assertEqual(self.source._queue.qsize(),0);self.assertFalse(self.access.view().ready)


class DictationMicAdapterTests(unittest.TestCase):
    def test_adapter_trims_repeated_vad_preroll_and_clears_audio_on_stop(self):
        from test_local_capture_mode import fake_sd
        sd=fake_sd();stream=Mock();stream.__enter__=Mock(return_value=stream);stream.__exit__=Mock()
        stream.read.return_value=([[.1,-.1] for _ in range(2400)],False);sd.InputStream.return_value=stream
        pcm=b'\0\1'*1600
        with patch('backend.livecue.workers.local_vad.LocalVAD') as vad:
            vad.return_value.feed.side_effect=[(.01,(0,pcm)),(.01,(800,pcm))]
            source=GroqMicSource(loader=lambda:sd);source.start(user_started=True)
            try:
                first=source.read();second=source.read()
                self.assertEqual((first.start_sample,first.end_sample,second.start_sample,second.end_sample),(0,1600,1600,2400))
                self.assertEqual(second.pcm16,pcm[1600:]);self.assertTrue(all(x==0 for x in vad.return_value.feed.call_args.args[0]))
            finally:source.stop()
            vad.return_value.clear.assert_called_once()
    def test_native_adapter_uses_injected_device_only_after_explicit_start_and_closes_on_owner(self):
        from test_local_capture_mode import fake_sd
        sd=fake_sd();stream=Mock();stream.__enter__=Mock(return_value=stream);stream.__exit__=Mock()
        stream.read.return_value=([[0.] for _ in range(2400)],False);sd.InputStream.return_value=stream
        loader=Mock(return_value=sd);source=GroqMicSource(loader=loader)
        self.assertEqual(source.status().state,'off');loader.assert_not_called()
        with self.assertRaises(DictationDenied):source.start()
        loader.assert_not_called();source.start(user_started=True)
        self.assertIsNone(source.read());self.assertEqual(source.status().state,'on')
        source.stop();stream.__exit__.assert_called_once();self.assertEqual(source.status().state,'off')
    def test_start_timing_records_import_device_and_stream_delay(self):
        import time
        from test_local_capture_mode import fake_sd
        from backend.livecue.application.dictation import MicStartTiming
        sd=fake_sd();stream=Mock();stream.__exit__=Mock()
        stream.__enter__=Mock(side_effect=lambda:(time.sleep(0.02),stream)[1])
        sd.InputStream.return_value=stream
        real=sd.query_devices.side_effect
        def slow_query(index=None,kind=None):
            time.sleep(0.01);return real(index,kind)
        sd.query_devices.side_effect=slow_query
        timing=MicStartTiming()
        source=GroqMicSource(loader=lambda:(time.sleep(0.01),sd)[1],timing=timing)
        source.start(user_started=True)
        try:
            self.assertGreaterEqual(timing.get('import_ms'),10)
            self.assertGreaterEqual(timing.get('device_select_ms'),10)
            self.assertGreaterEqual(timing.get('stream_open_ms'),20)
        finally:source.stop()
    def test_cancel_before_native_open_and_overflow_are_not_silent(self):
        from test_local_capture_mode import fake_sd
        sd=fake_sd();source=GroqMicSource(loader=lambda:sd);source.cancelled=lambda:True
        with self.assertRaises(Exception):source.start(user_started=True)
        sd.InputStream.assert_not_called()
        stream=Mock();stream.__enter__=Mock(return_value=stream);stream.__exit__=Mock();stream.read.return_value=([],True)
        sd.InputStream.return_value=stream;source=GroqMicSource(loader=lambda:sd);source.start(user_started=True)
        try:
            with self.assertRaises(DictationDenied):source.read()
        finally:source.stop()
