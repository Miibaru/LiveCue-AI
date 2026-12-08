"""C16-01..07 regressions: synthetic providers, bounded context, no inference."""
import importlib.util,json,unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch
import test_local_gemma as gemma
from test_stt_workflow import HandoffFixture,STTHandoffDenied
from backend.livecue.application.material_presentation import recent_speech_query
from backend.livecue.application.manual_speech import admit_manual_speech
from backend.livecue.providers.contracts import TranscriptEvent
from backend.livecue.providers.question_prompt import parse_grounded,unwrap_grounded,trivial_utterance,GROUNDED_VERSION
from backend.livecue.application.reference_conflicts import conflict_notices,_number


class ProviderReviewTests(unittest.TestCase):
    setUp=gemma.LocalGemmaTests.setUp
    token=gemma.LocalGemmaTests.token
    speech=gemma.LocalGemmaTests.speech
    run_command=gemma.LocalGemmaTests.run_command

    def test_capture_sample_reset_after_pause_keeps_admission_order(self):
        self.p.local_context=True;self.p.MAX_TRANSCRIPTS=3
        self.p.put_transcript(TranscriptEvent('before',1,'먼저 확정한 합성 발언',start_sample=160000,end_sample=176000))
        self.s.resume();self.s.pause();self.s.resume()
        self.p.put_transcript(TranscriptEvent('after',1,'재개 뒤 확정한 합성 발언',start_sample=32000,end_sample=48000))
        self.s.resume()
        ticket=self.p.prepare('ordered','합성')
        self.assertEqual(tuple(e.segment_id for e in ticket.transcripts),('before','after'))

    def test_manual_admission_evicts_oldest_from_all_origin_maps(self):
        self.p.local_context=True;self.p.MAX_TRANSCRIPTS=3
        for n in range(6):
            admit_manual_speech(self.p,expected=self.s.snapshot(),cancellation=self.token(),segment_id='manual'+str(n),
                revision=1,text='등록한 합성 발언 '+str(n),user_confirmed=True)
            if n<3:
                event=self.p._speech['manual'+str(n)]
                self.p._manual_speech.pop(event.segment_id)
                getattr(self.p,('_local_speech','_android_speech','_stt_speech')[n])[event.segment_id]=event
        self.assertEqual(tuple(self.p._speech),('manual3','manual4','manual5'))
        self.assertEqual(tuple(self.p._manual_speech),tuple(self.p._speech))
        for name in ('_local_speech','_android_speech','_stt_speech'):self.assertFalse(getattr(self.p,name))

    def test_wrappers_are_removed_without_rewriting_question_or_evidence(self):
        self.speech();body=dict(question='어떤 조건에서 한계가 생기나요?',transcripts=[1],references=[])
        self.server.chat=lambda *a,**kw:'<think>synthetic reasoning</think>\n```json\n'+json.dumps(body)+'\n```'
        self.assertEqual(self.run_command().status,'completed')
        self.assertEqual(json.loads(self.p.drafts()[0].body)['text'],body['question'])
        self.assertEqual(self.provider.presentation_diagnostics(),dict(model_hold=0,parse_fallback=0,number_guard_hold=0,difficulty_cue_missing=1))
        self.assertEqual(GROUNDED_VERSION,'v5')

    def test_model_hold_invalid_json_and_recursion_have_distinct_counters(self):
        self.speech()
        for text in ('HOLD','not-json','['*1500+']'*1500):
            self.server.chat=lambda *a,**kw:text
            self.assertEqual(self.run_command().status,'held')
        self.assertEqual(self.provider.presentation_diagnostics(),dict(model_hold=1,parse_fallback=2,number_guard_hold=0,difficulty_cue_missing=0))
        self.assertFalse(self.p.drafts())

    def test_rule_based_hold_is_not_counted_as_a_model_response(self):
        admit_manual_speech(self.p,expected=self.s.snapshot(),cancellation=self.token(),segment_id='greeting',revision=1,
            text='네, 감사합니다.',user_confirmed=True)
        self.s.resume();self.assertEqual(self.run_command().status,'held')
        self.assertFalse(self.server.calls)
        self.assertEqual(self.provider.presentation_diagnostics(),dict(model_hold=0,parse_fallback=0,number_guard_hold=0,difficulty_cue_missing=0))


class STTReviewTests(HandoffFixture):
    def test_new_stt_evicts_oldest_independent_of_source_and_preserves_remaining_origins(self):
        self.flow.local_context=True;self.flow.MAX_TRANSCRIPTS=3
        attrs=('_manual_speech','_android_speech','_local_speech')
        for n,attr in enumerate(attrs):
            event=TranscriptEvent('prior'+str(n),1,'확정된 합성 과거 발언 '+str(n))
            self.flow.put_transcript(event);getattr(self.flow,attr)[event.segment_id]=event
        self.session.resume()
        for n in range(1,4):
            receipt=self.ingest(n);victim='prior'+str(n-1)
            self.assertEqual(receipt.evicted_segment_ids,(victim,))
            for attr in (*attrs,'_stt_speech'):self.assertNotIn(victim,getattr(self.flow,attr))
            self.assertEqual(len(self.flow._speech),3);self.assertFalse(self.flow._failed)
        self.assertEqual(tuple(self.flow._speech),('segment1','segment2','segment3'))
        self.assertEqual(tuple(self.flow._stt_speech),tuple(self.flow._speech))
        self.assertFalse(self.session.snapshot().paused)

    def test_cancelled_stt_does_not_evict_existing_context(self):
        self.flow.local_context=True;self.flow.MAX_TRANSCRIPTS=3
        for n in range(3):self.flow.put_transcript(TranscriptEvent('prior'+str(n),1,'유지할 합성 발언'))
        self.session.resume()
        ticket=self.begin();token=self.token();token.cancel()
        with self.assertRaises(STTHandoffDenied):self.consume(ticket,token)
        self.assertEqual(tuple(self.flow._speech),('prior0','prior1','prior2'))


class NumericReviewTests(unittest.TestCase):
    def notices(self,speech,reference):return conflict_notices((SimpleNamespace(quote=speech),),(SimpleNamespace(quote=reference),))

    def test_arabic_korean_magnitude_is_one_value_without_suffix_matches(self):
        for mixed,korean,value,unit in (('100만','백만',1000000,'명'),('3천','삼천',3000,'건'),('1.5만','만오천',15000,'명')):
            with self.subTest(mixed=mixed):
                self.assertEqual(_number(mixed),value)
                self.assertFalse(self.notices('활성 사용자 '+mixed+' '+unit,'활성 사용자 '+korean+' '+unit))
        rows=self.notices('활성 사용자 200만 명','활성 사용자 100만 명')
        self.assertEqual(len(rows),1);self.assertIn('자료 1000000명 / 발언 2000000명',rows[0])
        self.assertFalse(self.notices('활성 사용자 .5만 명','활성 사용자 만 명'))

    def test_generic_comparison_words_cannot_be_the_shared_target(self):
        for modifier in ('기존 대비','전년 대비','이전 기준','목표 대비','현재 기준','평균 대비'):
            with self.subTest(modifier=modifier):
                self.assertFalse(self.notices('메모리 사용량을 '+modifier+' 50% 절감했습니다',
                    '초기 로딩 속도를 '+modifier+' 30% 단축'))
                self.assertFalse(self.notices(modifier+' 50%',modifier+' 30%'))
        self.assertEqual(len(self.notices('메모리 사용량을 기존 대비 50% 절감','메모리 사용량을 기존 대비 30% 절감')),1)

    def test_short_korean_numeric_statements_are_not_greetings(self):
        for text in ('네, 목표는 오십 퍼센트입니다.','네, 지연은 이십 밀리초입니다.','세 배','두 건','100만 명'):
            with self.subTest(text=text):self.assertFalse(trivial_utterance(text))
        for text in ('네, 감사합니다.','안녕하세요.','네, 김도현입니다.'):
            with self.subTest(text=text):self.assertTrue(trivial_utterance(text))

    def test_only_external_one_layer_wrappers_are_allowed(self):
        body=json.dumps(dict(question='어떤 한계가 있나요?',transcripts=[1],references=[]),ensure_ascii=False)
        self.assertEqual(unwrap_grounded('```json\n'+body+'\n```'),body)
        for wrapped in ('설명\n'+body,'```json\n```json\n'+body+'\n```\n```',
                        body+'\n설명','<think>unfinished\n'+body):
            with self.subTest(wrapped=wrapped[:15]),self.assertRaises(ValueError):parse_grounded(unwrap_grounded(wrapped),1,0)
        embedded=body.replace('어떤 한계','<think>비신뢰</think> 어떤 한계')
        self.assertEqual(unwrap_grounded(embedded),embedded)
        with self.assertRaises(ValueError):parse_grounded(unwrap_grounded(embedded),1,0)

    def test_recent_query_is_three_admitted_texts_with_256_character_bound(self):
        rows=[SimpleNamespace(text=text) for text in ('discarded','첫 용어','둘째 용어','마무리')]
        self.assertEqual(recent_speech_query(rows),'첫 용어 둘째 용어 마무리')
        self.assertEqual(len(recent_speech_query([SimpleNamespace(text='가'*300)])),256)




@unittest.skipUnless(all(importlib.util.find_spec(name) is not None for name in ('PySide6','fastapi','websockets')),'Mobile app dependencies required')
class MobileSearchQueryReviewTests(unittest.TestCase):
    def setUp(self):
        from test_mobile_lan import MobileLocalPipelineTests
        self.fixtures=MobileLocalPipelineTests
        self.fixtures.setUp(self)
    def cleanup(self):self.fixtures.cleanup(self)

    def test_mobile_search_uses_earlier_utterance_and_runtime_exposes_hold_diagnostics(self):
        from backend.livecue.domain.materials import TextFormat
        from test_local_session_runtime import until
        flow=self.r.flow
        doc=flow.put_material('reference',TextFormat.DIRECT,'퀀텀키 합성 설계 자료의 제한 조건입니다.')
        flow.select_materials(((doc.document_id,doc.revision),),user_confirmed=True)
        for n,text in enumerate(('퀀텀키 설계의 조건을 확인했습니다.','두 번째 합성 설명입니다.')):
            admit_manual_speech(flow,expected=self.r.session.snapshot(),cancellation=gemma.LocalGemmaTests.token(self),
                segment_id='prior'+str(n),revision=1,text=text,user_confirmed=True)
        self.r.session.resume()
        with patch.object(flow._search,'search',wraps=flow._search.search) as search:
            self.fixtures.feed(self);until(lambda:self.pipeline.cards==1)
        self.assertEqual(search.call_args.args[0],recent_speech_query(flow._speech.values()))
        self.assertIn('퀀텀키',search.call_args.args[0]);self.assertNotEqual(search.call_args.args[0],'후속 질문')
        self.assertTrue(any(t.references for t in flow._tickets.values()))
        self.assertEqual(self.r.metrics()['presentation_llm'],self.r.llm.presentation_diagnostics())
