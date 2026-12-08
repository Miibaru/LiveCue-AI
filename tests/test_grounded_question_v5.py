"""Numbered evidence and conservative display conflicts, synthetic/native IO denied."""
import json,unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
import test_local_gemma as fixtures
from backend.livecue.providers.question_prompt import build_grounded,parse_grounded,trivial_utterance
from backend.livecue.application.reference_conflicts import conflict_notices


class GroundedPromptTests(unittest.TestCase):
    def test_three_utterances_are_ordered_bounded_and_no_examples(self):
        prompt=build_grounded('hard',['a'*800,'b'*800,'c'*800],['d'*900])
        self.assertLess(prompt.index('[T1]'),prompt.index('[T2]'));self.assertLess(prompt.index('[T2]'),prompt.index('[T3]'))
        for letter in 'abc':self.assertEqual(prompt.count(letter*300),1);self.assertNotIn(letter*301,prompt)
        self.assertNotIn('d'*401,prompt);self.assertIn('v5',prompt);self.assertNotIn('불량률',prompt)
    def test_numbers_select_only_explicit_sources(self):
        text=json.dumps(dict(question='주기와 부하 사이에는 어떤 관계가 있나요?',transcripts=[1,3],references=[2]))
        self.assertEqual(parse_grounded(text,3,4)[1:],((1,3),(2,)))
        self.assertIsNone(parse_grounded('HOLD',3,4))
        self.assertEqual(parse_grounded(json.dumps(dict(question='어떤 한계가 있나요?',transcripts=[1])),3,4)[2],())
    def test_missing_out_of_range_duplicate_and_non_integer_ids_are_rejected(self):
        base=dict(question='어떤 한계가 있나요?',transcripts=[1],references=[])
        for changes in ({'transcripts':[]},{'transcripts':[4]},{'transcripts':[1,1]},{'transcripts':[True]},
                        {'references':[2]},{'references':[1,1]},{'references':'S1'}):
            with self.subTest(changes=changes),self.assertRaises(ValueError):parse_grounded(json.dumps(base|changes),3,1)
        for text in ('어떤 한계가 있나요?',json.dumps({'question':'어떤 한계가 있나요?','references':[]}),
                     '{"question":"어떤 한계가 있나요?","transcripts":[1],"transcripts":[2],"references":[]}'):
            with self.assertRaises(ValueError):parse_grounded(text,3,1)
    def test_microphone_check_and_acknowledgement_context_is_trivial(self):
        for text in ('네, 안녕하세요. 반갑습니다.','아, 하나 둘, 뒤쪽까지 마이크 소리 잘 들리시나요? 네, 감사합니다.',
                     '네, 그렇습니다. 자, 그러면 시작하겠습니다.'):
            self.assertTrue(trivial_utterance(text),text)


class GroundedProviderTests(unittest.TestCase):
    setUp=fixtures.LocalGemmaTests.setUp
    token=fixtures.LocalGemmaTests.token
    speech=fixtures.LocalGemmaTests.speech
    run_command=fixtures.LocalGemmaTests.run_command
    def test_three_original_sources_can_be_selected_without_card_or_wire_changes(self):
        from backend.livecue.application.manual_speech import admit_manual_speech
        from backend.livecue.application.presentation_cards import PresentationCardProjector
        from backend.livecue.application.review_card_wire import encode_review_card,decode_review_card
        self.p.MAX_TRANSCRIPTS=3;self.p.local_context=True
        for n in range(3):
            admit_manual_speech(self.p,expected=self.s.snapshot(),cancellation=self.token(),segment_id='speech'+str(n),revision=1,
                text='합성 발언 '+str(n)+'에서 서로 다른 전제와 한계를 설명합니다. '+'가'*500,user_confirmed=True)
        self.s.resume();captured=[]
        def chat(prompt,**kw):
            captured.append(prompt);return json.dumps(dict(question='전제의 관계에는 어떤 한계가 있나요?',transcripts=[1,2,3],references=[]))
        self.server.chat=chat
        with patch('socket.socket',side_effect=AssertionError('no_socket')),patch('subprocess.Popen',side_effect=AssertionError('no_process')):
            self.assertEqual(self.run_command().status,'completed')
        card=PresentationCardProjector(self.p).project(self.p.drafts()[0],self.token())
        self.assertEqual(len(card.transcript_evidence),3);self.assertEqual(sum(len(e.quote) for e in card.transcript_evidence),900)
        self.assertEqual(card.limitations,('related_reference_missing',));self.assertIn('[T3]',captured[0])
        # v7 already supports up to four transcript rows; this is an inert codec check.
        phone=replace(card,transcript_evidence=tuple(replace(e,origin='android_stt') for e in card.transcript_evidence))
        decoded=decode_review_card(encode_review_card(phone));self.assertEqual(decoded['protocol_version'],7)
        self.assertEqual(len(decoded['card']['transcript_evidence']),3)
    def test_missing_numbers_hold_instead_of_falling_back(self):
        self.speech();self.server.chat=lambda *a,**kw:'어떤 한계가 있나요?'
        self.assertEqual(self.run_command().status,'held');self.assertFalse(self.p.drafts())
    def test_only_selected_reference_is_evidence_and_empty_selection_is_missing(self):
        from backend.livecue.domain.materials import TextFormat
        from backend.livecue.application.presentation_cards import PresentationCardProjector
        a=self.p.put_material('a',TextFormat.DIRECT,'설계 자료의 배터리 제약은 실내 사용 조건입니다.')
        b=self.p.put_material('b',TextFormat.DIRECT,'설계 자료의 전력 제약은 실외 사용 조건입니다.')
        self.p.select_materials(((a.document_id,a.revision),(b.document_id,b.revision)),user_confirmed=True);self.speech()
        ticket=self.p.prepare('preview','설계');self.assertEqual(len(ticket.references),2)
        selected=ticket.references[1].citation.document_id
        self.server.chat=lambda *a,**kw:json.dumps(dict(question='설계 제약은 어떤 환경에서 달라지나요?',transcripts=[1],references=[2]))
        self.assertEqual(self.run_command().status,'completed')
        card=PresentationCardProjector(self.p).project(self.p.drafts()[-1],self.token())
        self.assertEqual([e.document_id for e in card.reference_evidence],[selected]);self.assertFalse(card.limitations)
    def test_conflict_is_rendered_without_changing_card_values_or_contract(self):
        from backend.livecue.domain.materials import TextFormat
        from backend.livecue.application.manual_speech import admit_manual_speech
        from backend.livecue.application.presentation_cards import PresentationCardProjector
        from apps.windows.livecue_desktop.view_text import _presentation
        doc=self.p.put_material('ref',TextFormat.DIRECT,'월간 재방문 유지율 30% 달성.')
        self.p.select_materials(((doc.document_id,doc.revision),),user_confirmed=True)
        admit_manual_speech(self.p,expected=self.s.snapshot(),cancellation=self.token(),segment_id='speech',revision=1,
            text='월간 재방문 유지율이 오십 퍼센트에 달했습니다.',user_confirmed=True);self.s.resume()
        self.server.chat=lambda *a,**kw:json.dumps(dict(question='유지율은 어떤 기준으로 집계했나요?',transcripts=[1],references=[1]))
        result=fixtures.worker(lambda:self.service.run(fixtures.GenerationCommand(fixtures.GenerationMode.PRESENTATION,'유지율','medium'),
            self.s.snapshot(),self.token(),user_confirmed=True))
        self.assertEqual(result.status,'completed')
        card=PresentationCardProjector(self.p).project(self.p.drafts()[0],self.token())
        self.assertIn('자료 30% / 발언 50%',_presentation(card)[1]);self.assertEqual(card.warnings,())
        self.assertIn('오십',card.transcript_evidence[0].quote);self.assertIn('30%',card.reference_evidence[0].quote)


class ConflictTests(unittest.TestCase):
    def notices(self,speech,reference):return conflict_notices((SimpleNamespace(quote=speech),),(SimpleNamespace(quote=reference),))
    def test_same_target_unit_difference_is_display_only_and_korean_numbers_work(self):
        rows=self.notices('월간 재방문 유지율이 오십 퍼센트에 달했습니다.','월간 재방문 유지율 30% 달성.')
        self.assertEqual(len(rows),1);self.assertIn('자료 30% / 발언 50%',rows[0])
    def test_agreement_units_targets_missing_and_ambiguous_numbers_do_not_warn(self):
        for speech,ref in (('성공률 30%','성공률 30%'),('지연 시간 30초','지연 시간 50분'),
                           ('CPU 사용률 50%','메모리 사용률 30%'),('개선을 확인했습니다.','성공률 30%'),
                           ('성공률 50%','성공률 30%, 성공률 40%'),('성공률 40%','성공률 30~50%'),
                           ('성공률 40%','성공률 30% 이상'),('성공률 40%','성공률 약 30%')):
            with self.subTest(speech=speech,ref=ref):self.assertFalse(self.notices(speech,ref))
