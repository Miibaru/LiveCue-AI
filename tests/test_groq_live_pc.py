"""99: fake audio and memory/loopback HTTP; no credentials, device or external AI."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import json,threading,time,unittest
from unittest.mock import patch
from apps.windows.livecue_desktop.provider_composition import compose
from backend.livecue.application.audio_source import FakeAudioSource
from backend.livecue.application.groq_live import GroqLiveSession
from backend.livecue.application.dictation import DictationDenied
from backend.livecue.application.synthetic_generation import GenerationCommand,GenerationMode
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.application.interview_cards import InterviewCardProjector
from backend.livecue.domain.experiences import RegisteredFact,STARSection
from backend.livecue.providers.contracts import AudioSegment,Cancellation
from backend.livecue.providers.groq_stt import GroqSTTProvider
from backend.livecue.providers.groq_llm import GroqLLMProvider
from backend.livecue.providers.groq_http import GroqHTTP,HTTPReply
from test_groq_session import FakeStore,SYNTHETIC_KEY
from test_dictation_pc import until
from test_groq_stt import response,fake_server
from test_groq_llm import completion,QUESTION

SPEECH='합성 설계의 처리 주기는 10초입니다.'
QUESTION_TEXT='왜 이 방식을 선택했나요'

def worker(fn):
    with ThreadPoolExecutor(1) as pool:return pool.submit(fn).result(4)

class ReplyPort:
    def __init__(self,body,*,clock=None,delay=0):
        self.body=body;self.calls=0;self.clock=clock;self.delay=delay;self.block=False
        self.entered=threading.Event();self.release=threading.Event()
    def post(self,*args):
        self.calls+=1;self.entered.set()
        if self.block and not self.release.wait(2):raise ValueError('fake timeout')
        if self.clock is not None:self.clock[0]+=self.delay
        return self.body if isinstance(self.body,HTTPReply) else HTTPReply(200,{},self.body)
    def close(self):self.release.set()

class GroqLiveTests(unittest.TestCase):
    def setUp(self):
        self.now=[10.];self.consent=[1000.]
        self.stt=ReplyPort(response(SPEECH),clock=self.now,delay=.2)
        self.llm=ReplyPort(completion(QUESTION),clock=self.now,delay=.3)
        self.controller,self.access=compose(store=FakeStore(),clock=lambda:self.consent[0],
            stt=GroqSTTProvider(transport=self.stt),llm=GroqLLMProvider(transport=self.llm))
        self.service=self.controller._generation.service;self.flow=self.service._presentation;self.interview=self.service._interview
        self.source=FakeAudioSource();self.live=GroqLiveSession(self.access,self.flow,source_factory=lambda:self.source,clock=lambda:self.now[0])
        self.access.register_key(SYNTHETIC_KEY);self.access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True)
        self.addCleanup(self.cleanup)
    def cleanup(self):
        self.live.close();self.stt.release.set();self.llm.release.set();self.access.close()
        self.assertTrue(self.live.wait_closed(3));self.flow.close();self.interview.close()
    def start(self,mode='presentation'):
        self.live.select(mode);self.access.session.resume();self.live.start(user_started=True)
        until(lambda:self.source.status().state=='on')
    def feed(self,index=0,text=SPEECH):
        self.stt.body=response(text);self.source.last_segment_ended_at=self.now[0]
        self.source.feed(AudioSegment('live-'+str(index),index*1600,b'\0\1'*1600))
    def generate(self,mode='presentation'):
        state=self.access.session.snapshot();self.live.metrics.begin(state)
        command=GenerationCommand(GenerationMode.PRESENTATION,'합성 설계','medium') if mode=='presentation' else GenerationCommand(GenerationMode.INTERVIEW)
        return worker(lambda:self.service.run(command,state,Cancellation(time.monotonic()+3,time.monotonic),user_confirmed=True))
    def prepare_interview(self):
        suggestion=self.live.candidates.read();self.assertIsNotNone(suggestion)
        text=self.live.candidates.take(suggestion);self.live.interrupt();self.assertTrue(self.live.wait_closed(3))
        q=self.interview.set_question(text);fact='합성 점검을 수행했습니다.'
        e=self.interview.put_experience('experience',fact,(RegisteredFact('action',STARSection.ACTION,0,len(fact)),))
        self.interview.confirm_experience(e.experience_id,e.revision,user_confirmed=True)
        self.interview.select_experiences(((e.experience_id,e.revision),),user_confirmed=True)
        self.interview.confirm_question(q.revision,user_confirmed=True);self.access.session.resume()
        self.llm.body=completion({'fact_ids':['F1']})
    def test_presentation_stt_is_owned_context_and_generation_is_explicit(self):
        self.start();self.feed();until(lambda:len(self.live.read().rows)==1)
        self.assertEqual(self.llm.calls,0);self.assertEqual(len(self.flow._speech),1)
        self.assertFalse(self.access.session.snapshot().paused)
        result=self.generate();self.assertEqual(result.status,'completed')
        card=worker(lambda:PresentationCardProjector(self.flow).project(self.flow.drafts()[0],Cancellation(time.monotonic()+3,time.monotonic)))
        self.assertEqual(card.transcript_evidence[0].quote,SPEECH);self.assertEqual(self.llm.calls,1)
    def test_interview_candidate_confirmation_then_registered_fact_card(self):
        self.start('interview');self.feed(text=QUESTION_TEXT);until(lambda:self.live.candidates.read() is not None)
        self.assertEqual(self.llm.calls,0);self.prepare_interview()
        result=self.generate('interview');self.assertEqual(result.status,'completed')
        card=worker(lambda:InterviewCardProjector(self.interview).project(self.interview.drafts()[0],Cancellation(time.monotonic()+3,time.monotonic)))
        self.assertEqual(card.experiences[0].facts[0].text,'합성 점검을 수행했습니다.')
    def test_injected_clocks_and_numeric_only_opt_in_export(self):
        self.start();self.feed();until(lambda:len(self.live.read().rows)==1)
        self.now[0]=11.;self.generate();identity=self.flow.drafts()[0].identity;self.now[0]=11.5
        values=self.live.metrics.displayed(identity,automatic=False)
        # 102 보강 1: a manual card reports only 버튼→카드 for the end-to-end column.
        for actual,wanted in zip(values,(200,500,None,500)):
            self.assertIsNone(actual) if wanted is None else self.assertAlmostEqual(actual,wanted,delta=1e-6)
        self.assertIsNone(self.live.metrics.displayed(identity))
        with TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):self.live.save_metrics(directory,user_confirmed=True)
            self.assertEqual(list(Path(directory).iterdir()),[])
            self.live.interrupt();self.access.session.stop();self.assertTrue(self.live.wait_closed(3))
            with self.assertRaises(ValueError):self.live.save_metrics(directory)
            path=self.live.save_metrics(directory,user_confirmed=True);rows=json.loads(path.read_text())
            self.assertTrue(all(type(value) in (int,float) for row in rows for value in row))
            # Rows: metric code, count, median ms, max ms. A manual card fills only
            # 전사·생성·버튼→카드, so 발화 끝→카드 (code 2) stays empty.
            self.assertEqual([r[0] for r in rows],[0,1,2,3])
            self.assertEqual([r[1] for r in rows],[1,1,0,1]);self.assertNotIn(SPEECH,path.read_text())
    def test_stop_and_consent_expiry_discard_ignoring_late_responses(self):
        for expiry in (False,True):
            with self.subTest(expiry=expiry):
                # A fresh session per subcase keeps STOP terminal.
                if expiry:self.cleanup();self.setUp()
                self.start('interview');self.stt.block=True;self.stt.release.clear();self.stt.entered.clear();self.feed(text=QUESTION_TEXT)
                self.assertTrue(self.stt.entered.wait(2))
                if expiry:self.consent[0]+=1801;self.access.poll_consent()
                else:self.live.interrupt();self.access.session.stop()
                self.stt.release.set();self.assertTrue(self.live.wait_closed(3))
                self.assertFalse(self.live.read().rows);self.assertFalse(self.flow._speech)
                self.assertIsNone(self.live.candidates.read());self.assertEqual(self.source.status().state,'off')
    def test_pause_mode_attempt_and_close_clear_candidates_and_owned_text(self):
        self.start('interview');self.feed(text=QUESTION_TEXT);until(lambda:self.live.candidates.read() is not None)
        self.access.pause();self.assertTrue(self.live.wait_closed(3));self.assertIsNone(self.live.candidates.read())
        self.assertEqual(self.source.status().state,'off');self.assertTrue(self.live.read().rows)
        self.live.close();self.assertFalse(self.live.read().rows);self.assertFalse(self.flow._speech)
    def test_stt_429_stops_capture_and_discards_candidates(self):
        self.stt.body=HTTPReply(429,{'retry-after':'10'},b'')
        self.start('interview');self.source.feed(AudioSegment('quota',0,b'\0\1'*1600))
        until(lambda:not self.live.read().active)
        self.assertEqual(self.source.status().state,'off');self.assertIsNone(self.live.candidates.read())
        self.assertFalse(self.flow._speech);self.assertEqual(self.stt.calls,1)
    def test_slow_stt_never_stalls_capture_reads(self):
        """Audit ①: the capture thread keeps draining the microphone while an STT request is out."""
        reads=[];original=self.source.read
        def timed(timeout=.05):
            reads.append((time.monotonic(),threading.current_thread().name));return original(timeout)
        self.source.read=timed;self.stt.block=True
        self.start();self.feed(0);until(self.stt.entered.is_set)
        time.sleep(.6)
        self.feed(1,'두 번째 합성 발언입니다.')
        self.stt.block=False;self.stt.release.set()
        until(lambda:len(self.live.read().rows)==2)
        stamps=[at for at,_ in reads]
        self.assertLess(max(b-a for a,b in zip(stamps,stamps[1:])),.4)
        self.assertEqual({name for _,name in reads},{'LiveCueDictation'})
        self.assertEqual([r.start_seconds for r in self.live.read().rows],[0.,.1])
    def test_llm_429_keeps_live_microphone_without_auto_retry(self):
        """Audit ⑤ (user 2026-11-30): an LLM limit holds generation only; listening continues."""
        self.start();self.feed();until(lambda:len(self.live.read().rows)==1)
        self.llm.body=HTTPReply(429,{'retry-after':'10'},b'')
        result=self.generate();self.assertEqual((result.status,result.code),('rejected','rate_limited'))
        time.sleep(.3);self.assertTrue(self.live.read().active)
        self.assertEqual(self.source.status().state,'on');self.assertEqual(self.llm.calls,1)
        self.assertIsNone(self.live.candidates.read())
        self.feed(1,'한도 뒤의 합성 발언입니다.');until(lambda:len(self.live.read().rows)==2)
        self.assertEqual(self.llm.calls,1)
    def test_llm_remote_token_limit_keeps_live_microphone(self):
        self.start();self.feed();until(lambda:len(self.live.read().rows)==1)
        self.llm.body=HTTPReply(200,{'x-ratelimit-remaining-tokens':'500','x-ratelimit-reset-tokens':'20s'},completion(QUESTION))
        self.assertEqual(self.generate().status,'completed')
        result=self.generate();self.assertEqual((result.status,result.code),('rejected','provider_limit'))
        time.sleep(.3);self.assertTrue(self.live.read().active);self.assertEqual(self.source.status().state,'on')
    def test_stt_429_still_ends_capture(self):
        self.start();self.feed();until(lambda:len(self.live.read().rows)==1)
        self.stt.post=lambda *args:HTTPReply(429,{'retry-after':'10'},b'')
        self.source.feed(AudioSegment('live-limit',1600,b'\0\1'*1600))
        self.assertTrue(self.live.wait_closed(3));self.assertEqual(self.source.status().state,'off')
    def test_one_failed_stt_segment_is_skipped_and_listening_continues(self):
        """Audit ⑥: a retry-exhausted segment is dropped with a notice; the next one is transcribed."""
        self.start();self.feed();until(lambda:len(self.live.read().rows)==1)
        good=self.stt.post;failures=[]
        def unavailable(*args):failures.append(1);return HTTPReply(503,{},b'{}')
        self.stt.post=unavailable
        self.source.feed(AudioSegment('live-503',1600,b'\0\1'*1600))
        until(lambda:self.live.read().notice==self.live.SKIP_NOTICE)
        self.assertEqual(len(failures),2);self.assertTrue(self.live.read().active)
        self.stt.post=good;self.feed(2,'다시 들린 합성 발언입니다.')
        until(lambda:len(self.live.read().rows)==2)
        until(lambda:self.live.read().notice=='')
        self.assertEqual(self.live.read().rows[-1].start_seconds,.2)
    def test_repeated_stt_failures_end_capture_with_a_network_notice(self):
        self.start();self.feed();until(lambda:len(self.live.read().rows)==1)
        self.stt.post=lambda *args:HTTPReply(503,{},b'{}')
        for index in range(1,self.live.MAX_SKIPPED_SEGMENTS+1):
            self.source.feed(AudioSegment(f'live-fail-{index}',index*1600,b'\0\1'*1600))
            if index<self.live.MAX_SKIPPED_SEGMENTS:until(lambda:self.live.read().notice==self.live.SKIP_NOTICE)
        self.assertTrue(self.live.wait_closed(3))
        self.assertEqual(self.live.read().notice,self.live.SKIP_LIMIT_NOTICE)
        self.assertEqual(len(self.live.read().rows),1)
    def test_latest_three_context_and_ignored_question_are_bounded(self):
        self.start('interview')
        for i in range(4):
            self.feed(i,QUESTION_TEXT);until(lambda:len(self.live.read().rows)==i+1)
            if i==0:self.live.candidates.take(self.live.candidates.read(),ignore=True)
        self.assertEqual(len(self.flow._speech),3);self.assertIsNone(self.live.candidates.read())
        self.assertEqual(self.llm.calls,0)
    def test_real_loopback_fake_http_for_both_assist_modes(self):
        self.cleanup()
        for mode in ('presentation','interview'):
            with self.subTest(mode=mode),fake_server([(200,{},response(SPEECH if mode=='presentation' else QUESTION_TEXT),0),
                 (200,{},completion(QUESTION if mode=='presentation' else {'fact_ids':['F1']}),0)]) as (url,requests):
                self.setUp();self.access.stt.transport=GroqHTTP(url,timeout=.5);self.access.llm.transport=GroqHTTP(url,timeout=.5)
                self.start(mode);self.source.feed(AudioSegment('loopback',0,b'\0\1'*1600))
                until(lambda:bool(self.live.read().rows))
                if mode=='interview':self.prepare_interview()
                self.assertEqual(self.generate(mode).status,'completed')
                self.assertEqual([r[0] for r in requests],['/openai/v1/audio/transcriptions','/openai/v1/chat/completions'])
                self.cleanup()

class LiveCardLogTests(unittest.TestCase):
    """P4: only displayed cards, once each, bounded, and cleared with the window."""
    def card(self,request_id,body,mode='presentation'):
        class Identity:pass
        identity=Identity();identity.request_id=request_id
        class Card:pass
        card=Card();card.dismiss_identity=identity;card.body=body;card.mode=mode
        return card
    def test_dedupes_by_identity_and_bounds(self):
        from backend.livecue.application.live_card_log import LiveCardLog
        log=LiveCardLog()
        log.observe({'presentation':self.card('a','카드 하나')},1.0)
        log.observe({'presentation':self.card('a','카드 하나')},2.0)
        self.assertEqual(len(log.rows()),1)
        log.observe({'presentation':self.card('b','카드 둘'),'interview':self.card('c','면접 카드','interview')},3.5)
        self.assertEqual([(row[0],row[2]) for row in log.rows()], [('presentation','카드 하나'),('presentation','카드 둘'),('interview','면접 카드')])
        self.assertEqual(log.rows()[1][1],3.5)
        for index in range(150):log.observe({'presentation':self.card(f'x{index}','카드')},float(index))
        self.assertEqual(len(log.rows()),LiveCardLog.LIMIT)
        log.clear();self.assertEqual(log.rows(),())
    def test_rejects_bad_values_and_ignores_cards_without_identity(self):
        from backend.livecue.application.live_card_log import LiveCardLog
        log=LiveCardLog()
        with self.assertRaises(ValueError):log.observe([],1.0)
        with self.assertRaises(ValueError):log.observe({},float('nan'))
        log.observe({'presentation':None},1.0)
        class Bare:pass
        log.observe({'presentation':Bare()},1.0)
        self.assertEqual(log.rows(),())


class LiveTranscriptSaveTests(GroqLiveTests):
    """P4: a finished live session may save; cards only when asked for."""
    def stop(self):
        self.live.interrupt();self.access.session.stop();self.assertTrue(self.live.wait_closed(3))
    def saved(self):
        until(lambda:self.live.read().saved_path is not None and not self.live.read().saving)
        return self.live.read().saved_path
    def test_saves_presentation_and_interview_transcripts_without_cards_by_default(self):
        for mode in ('presentation','interview'):
            with self.subTest(mode=mode):
                self.cleanup();self.setUp()
                self.start(mode);self.feed(0);until(lambda:len(self.live.read().rows)==1)
                self.stop()
                with TemporaryDirectory() as folder:
                    self.live.save(folder,user_confirmed=True);path=self.saved()
                    text=path.read_text(encoding='utf-8')
                    self.assertIn(SPEECH,text);self.assertNotIn('발표 카드',text);self.assertNotIn('면접 카드',text)
    def test_cards_are_appended_only_when_given(self):
        self.start('presentation');self.feed(0);until(lambda:len(self.live.read().rows)==1)
        self.stop()
        with TemporaryDirectory() as folder:
            self.live.save(folder,user_confirmed=True);plain=self.saved()
            cards=(('presentation',3.5,'왜 이 방식을 선택했나요'),)
            self.live.save(folder,user_confirmed=True,cards=cards);with_cards=self.saved()
            self.assertNotIn('발표 카드',plain.read_text(encoding='utf-8'))
            text=with_cards.read_text(encoding='utf-8')
            self.assertIn('발표 카드: 왜 이 방식을 선택했나요',text);self.assertIn('[00:00:03]',text)
    def test_mode_gate_blocks_foreign_modes(self):
        self.start('presentation');self.feed(0);until(lambda:len(self.live.read().rows)==1)
        self.stop()
        self.live._mode='dictation'
        with TemporaryDirectory() as folder:
            with self.assertRaises(DictationDenied):self.live.save(folder,user_confirmed=True)
            self.assertEqual(list(Path(folder).iterdir()),[])


class AutoGenerationTests(unittest.TestCase):
    """102: automatic presentation cards stay rare, opt-in, clock-bounded and text-free."""
    def setUp(self):
        self.now=[10.];self.consent=[1000.]
        self.stt=ReplyPort(response(SPEECH),clock=self.now,delay=.2)
        self.llm=ReplyPort(completion(QUESTION),clock=self.now,delay=.3)
        self.controller,self.access=compose(store=FakeStore(),clock=lambda:self.consent[0],
            stt=GroqSTTProvider(transport=self.stt),llm=GroqLLMProvider(transport=self.llm))
        self.service=self.controller._generation.service;self.flow=self.service._presentation
        self.interview=self.service._interview
        self.source=FakeAudioSource();self.live=GroqLiveSession(self.access,self.flow,source_factory=lambda:self.source,clock=lambda:self.now[0])
        self.access.register_key(SYNTHETIC_KEY);self.access.enable(user_confirmed=True,free_confirmed=True,zdr_confirmed=True)
        self.addCleanup(self.cleanup)
    def cleanup(self):
        self.live.close();self.stt.release.set();self.llm.release.set();self.access.close()
        self.assertTrue(self.live.wait_closed(3));self.flow.close();self.interview.close()
    def start(self,mode='presentation'):
        self.live.select(mode);self.access.session.resume();self.live.start(user_started=True)
        until(lambda:self.source.status().state=='on')
    def feed(self,index=0,text=SPEECH):
        self.stt.body=response(text);self.source.last_segment_ended_at=self.now[0]
        self.source.feed(AudioSegment('live-'+str(index),index*1600,b'\0\1'*1600))
    def generate(self):
        state=self.access.session.snapshot()
        return worker(lambda:self.service.run(GenerationCommand(GenerationMode.PRESENTATION,'합성 설계','medium'),
            state,Cancellation(time.monotonic()+3,time.monotonic),user_confirmed=True))
    def auto_run(self):
        claim,reason=self.live.auto_generation_claim()
        self.assertIsNotNone(claim,reason)
        self.live.metrics.begin(self.access.session.snapshot())
        result=self.generate();self.live.auto_generation_result(result)
        return claim,result
    def test_default_off_and_interview_never_automatic(self):
        self.start();self.feed();until(lambda:len(self.live.read().rows)==1)
        self.assertFalse(self.live.auto_generation_enabled())
        self.assertEqual(self.live.auto_generation_claim(),(None,None))
        self.assertEqual(self.llm.calls,0)
        self.cleanup();self.setUp()
        self.start('interview')
        with self.assertRaises(DictationDenied):self.live.set_auto_generation(True)
        self.feed(1,QUESTION_TEXT);until(lambda:len(self.live.read().rows)==1)
        self.assertEqual(self.live.auto_generation_claim(),(None,None))
        self.assertEqual(self.llm.calls,0)
    def test_interval_session_cap_and_new_transcript_required(self):
        self.start();self.feed(0);until(lambda:len(self.live.read().rows)==1)
        self.live.set_auto_generation(True)
        claim,result=self.auto_run()
        self.assertEqual(result.status,'completed')
        # Same transcript: never regenerated, even after the interval.
        self.now[0]+=120.
        self.assertEqual(self.live.auto_generation_claim(),(None,None))
        # New transcript before the interval: deferred, not skipped.
        self.now[0]=10.;self.feed(1);until(lambda:len(self.live.read().rows)==2)
        self.assertEqual(self.live.auto_generation_claim(),(None,'interval'))
        # The first STT reply advanced the clock by its injected delay, so 60s lands past 70.2.
        self.now[0]=80.
        claim,result=self.auto_run()
        self.assertEqual(result.status,'completed')
        # Session cap: the sixth request is skipped and never retried.
        for index in range(2,5):
            self.now[0]+=60.;self.feed(index);until(lambda:len(self.live.read().rows)==index+1)
            self.auto_run()
        self.now[0]+=60.;self.feed(9);until(lambda:len(self.live.read().rows)==6)
        self.assertEqual(self.live.auto_generation_claim(),(None,'session_limit'))
        summary=self.live.auto_generation_summary()
        self.assertEqual(summary.automatic,5);self.assertIn(('session_limit',1),summary.reasons)
        self.assertEqual(self.llm.calls,5)
    def test_defers_while_stt_is_in_flight(self):
        self.start();self.feed(0);until(lambda:len(self.live.read().rows)==1)
        self.live.set_auto_generation(True)
        self.stt.block=True;self.stt.release.clear();self.stt.entered.clear()
        self.feed(1);self.assertTrue(self.stt.entered.wait(2))
        self.assertEqual(self.live.auto_generation_claim(),(None,'stt_busy'))
        self.stt.release.set();until(lambda:len(self.live.read().rows)==2)
        claim,reason=self.live.auto_generation_claim()
        self.assertIsNotNone(claim,reason);self.assertEqual(self.live.auto_generation_summary().skipped,0)
    def test_skip_without_budget_sends_no_request_and_does_not_retry(self):
        self.start();self.feed(0);until(lambda:len(self.live.read().rows)==1)
        self.live.set_auto_generation(True)
        model=self.access.llm.settings.model
        self.access.llm.usage.reserve_tokens(model,7000,0)
        claim,reason=self.live.auto_generation_claim()
        self.assertIsNone(claim);self.assertEqual(reason,'usage')
        summary=self.live.auto_generation_summary()
        self.assertEqual(summary.skipped,1);self.assertIn(('usage',1),summary.reasons)
        self.assertEqual(self.llm.calls,0)
        self.now[0]+=120.
        self.assertEqual(self.live.auto_generation_claim(),(None,None))
    def test_provider_429_skips_card_keeps_capture_without_retry(self):
        self.start();self.feed(0);until(lambda:len(self.live.read().rows)==1)
        self.live.set_auto_generation(True)
        self.llm.body=HTTPReply(429,{'retry-after':'10'},b'')
        claim,reason=self.live.auto_generation_claim();self.assertIsNotNone(claim,reason)
        result=self.generate()
        self.assertNotEqual(result.status,'completed')
        self.live.auto_generation_result(result)
        # Audit ⑤: the LLM limit skips this card but no longer ends capture; no automatic retry.
        time.sleep(.3);self.assertTrue(self.live.read().active)
        self.now[0]+=120.
        self.assertEqual(self.live.auto_generation_claim(),(None,None))
        summary=self.live.auto_generation_summary()
        self.assertEqual(summary.automatic,0);self.assertEqual(summary.skipped,1);self.assertEqual(summary.reasons,(('limit',1),))
        self.assertEqual(summary.cancelled,0);self.assertEqual(summary.discarded,0);self.assertEqual(self.llm.calls,1)
    def test_hold_result_is_a_skip_not_an_automatic_card(self):
        self.start();self.feed(0);until(lambda:len(self.live.read().rows)==1)
        self.live.set_auto_generation(True)
        self.llm.body=completion({'fact_ids':['F1']})
        claim,reason=self.live.auto_generation_claim();self.assertIsNotNone(claim,reason)
        result=self.generate();self.assertNotEqual(result.status,'completed')
        self.live.auto_generation_result(result)
        summary=self.live.auto_generation_summary()
        self.assertEqual(summary.automatic,0);self.assertEqual(summary.skipped,1)
        self.assertIn(('hold',1),summary.reasons)
        self.assertEqual(summary.cancelled,0);self.assertEqual(summary.discarded,0)
        self.now[0]+=120.
        self.assertEqual(self.live.auto_generation_claim(),(None,None))
    def test_cancel_on_stop_discards_late_result(self):
        self.start();self.feed(0);until(lambda:len(self.live.read().rows)==1)
        self.live.set_auto_generation(True)
        claim,reason=self.live.auto_generation_claim();self.assertIsNotNone(claim,reason)
        self.live.interrupt();self.assertTrue(self.live.wait_closed(3))
        late=self.generate()
        self.live.auto_generation_result(late)
        summary=self.live.auto_generation_summary()
        self.assertEqual(summary.automatic,0);self.assertEqual(summary.cancelled,1);self.assertEqual(summary.discarded,1)
    def test_tpd_headroom_alone_blocks_automatic_request(self):
        """N1: TPM alone must not carry the budget check. TPD-only shortfall skips once."""
        from backend.livecue.application.groq_usage import TokenLimits
        self.start();self.feed(0);until(lambda:len(self.live.read().rows)==1)
        self.live.set_auto_generation(True)
        usage=self.access.llm.usage;model=self.access.llm.settings.model
        usage.limits[model]=TokenLimits(tpm=8000,tpd=10000)
        usage.reserve_tokens(model,7000,0)
        self.consent[0]+=61.
        snapshot=usage.snapshot(model)
        self.assertEqual((snapshot['tokens_minute'],snapshot['tokens_day']),(0,7000))
        claim,reason=self.live.auto_generation_claim()
        self.assertIsNone(claim);self.assertEqual(reason,'usage')
        summary=self.live.auto_generation_summary()
        self.assertEqual((summary.automatic,summary.skipped),(0,1))
        self.assertIn(('usage',1),summary.reasons)
        self.assertEqual(self.llm.calls,0)
        self.now[0]+=120.
        self.assertEqual(self.live.auto_generation_claim(),(None,None))
        self.assertEqual(self.llm.calls,0)
    def test_toggle_off_cancels_pending_and_discards_late_result(self):
        """N3: the toggle is the consent. Turning it off cancels and discards, never a card."""
        self.start();self.feed(0);until(lambda:len(self.live.read().rows)==1)
        self.live.set_auto_generation(True)
        claim,reason=self.live.auto_generation_claim();self.assertIsNotNone(claim,reason)
        self.live.set_auto_generation(False)
        summary=self.live.auto_generation_summary()
        self.assertEqual((summary.automatic,summary.cancelled,summary.discarded),(0,1,0))
        late=self.generate()
        self.live.auto_generation_result(late)
        summary=self.live.auto_generation_summary()
        self.assertEqual((summary.automatic,summary.cancelled,summary.discarded),(0,1,1))
        self.assertEqual(self.live.auto_generation_claim(),(None,None))
    def test_end_to_end_metrics_are_split_by_origin(self):
        self.start();self.feed(0);until(lambda:len(self.live.read().rows)==1)
        self.now[0]=11.;self.live.metrics.begin(self.access.session.snapshot());self.generate()
        identity=self.flow.drafts()[0].identity;self.now[0]=11.5
        manual=self.live.metrics.displayed(identity,automatic=False)
        self.assertAlmostEqual(manual[0],200,delta=1e-6);self.assertAlmostEqual(manual[1],500,delta=1e-6)
        self.assertIsNone(manual[2]);self.assertAlmostEqual(manual[3],500,delta=1e-6)
        self.live.set_auto_generation(True)
        self.now[0]=70.;self.feed(1);until(lambda:len(self.live.read().rows)==2)
        claim,result=self.auto_run();self.assertEqual(result.status,'completed')
        auto_identity=self.flow.drafts()[0].identity;self.now[0]=72.
        automatic=self.live.metrics.displayed(auto_identity,automatic=True)
        self.assertAlmostEqual(automatic[0],200,delta=1e-6);self.assertIsNotNone(automatic[2]);self.assertIsNone(automatic[3])
        with TemporaryDirectory() as directory:
            self.live.interrupt();self.access.session.stop();self.assertTrue(self.live.wait_closed(3))
            path=self.live.save_metrics(directory,user_confirmed=True)
            rows=json.loads(path.read_text())
            self.assertEqual([row[0] for row in rows],[0,1,2,3])
            self.assertEqual([row[1] for row in rows],[2,2,1,1])
            self.assertNotIn(SPEECH,path.read_text())
