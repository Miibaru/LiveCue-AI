"""49: synthetic terminal-clause rules; no model, socket or speaker inference."""
from pathlib import Path
import re
import unittest

from backend.livecue.application.question_candidates import detect_final_question
from backend.livecue.providers.contracts import TranscriptEvent


class DifficultQuestionTests(unittest.TestCase):
    def detect(self,text):
        return detect_final_question(TranscriptEvent('synthetic-question',1,text)).candidate

    def test_indirect_requests_require_embedded_question_evidence(self):
        for text in ('선택 기준이 무엇인지 궁금합니다',
                     '어떻게 합의하셨는지가 궁금하네요',
                     '언제 검토하셨는지 조금 더 자세히 듣고 싶습니다',
                     '담당하셨는지 여쭤보고 싶어요',
                     '음 그 그 순서는 어떻게 정하시는지 듣고 싶었습니다',
                     '어 아니 그 근거가 무엇인지 여쭤봐도 될지 모르겠네요',
                     '누가 참여하셨는지 궁금한데요'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))
        for text in ('결과가 궁금합니다','이야기를 듣고 싶습니다',
                     '저는 어떻게 해야 할지 궁금합니다','혼자 왜 그랬는지 알고 싶어요'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))

    def test_nominal_and_short_followup_endings(self):
        for text in ('직접 고르셨던 건가','기준을 정하신 거죠','그 방법을 택했던 건지',
                     '그럼 반응은요',
                     '그 물건은 어디로 옮겼어요','현장 반응은 어땠어요',
                     '그 과정을 들려주시면 좋겠습니다'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))

    def test_statements_self_answers_and_backchannels_stay_out(self):
        for text in ('그건 직접 했어요','그렇거든요','좋은 의견이네요','네 그렇죠','저는요','저희는요',
                     '저는 그렇게 정한 거죠','제가 직접 옮겼던 건지',
                     '그건 우리가 정했던 거고','다음에는 사례를 여쭤보겠습니다',
                     '방법이 무엇인지 알았습니다','어떻게 했는지 궁금하다고 했어요',
                     '어떻게 했는지 몰랐어요','어디로 갔다고 했어요'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))

    def test_quoted_question_then_answer_uses_last_clause(self):
        for lead in ('어떤 기준인가요', '무엇인지 궁금합니다', '직접 하신 거죠', '반응은요'):
            for separator in (' ', '? ', '. '):
                with self.subTest(lead=lead,separator=separator):
                    self.assertIsNone(self.detect(lead+separator+'맞습니다 그건 순서대로 처리했어요'))

    def test_background_clarification_does_not_veto_later_question(self):
        text='앞선 질문을 설명해 드렸습니다 합성😀 자료에서\r\n어떤 순서를 정하셨는지 궁금합니다'
        candidate=self.detect(text)
        self.assertIsNotNone(candidate)
        self.assertEqual((candidate.start,candidate.end,candidate.text),(0,len(text),text))
        self.assertTrue(candidate.confirmation_required)
        self.assertNotIn(text,repr(candidate))
        self.assertIsNone(self.detect('합성 안내입니다 질문의 뜻을 제대로 이해한 건가요'))

    def test_v4_indefinite_pronouns_are_answers(self):
        for text in ('뭐든지 살펴봤어요','누구든지 안내했어요','어디서든 연습했어요',
                     '무엇이든 기록했어요','무엇이나 적었어요'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))
        for text in ('그 시료는 어디로 보냈어요','누구에게 맡겼어요'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))

    def test_v4_honorific_nominal_confirmation_only(self):
        for text in ('업무를 직접 맡으신 거죠','그 항목은 빼셨던 건가','자료를 직접 보신 거죠',
                     '왜 이 항목을 뺀 거죠','누가 제안한 거죠'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))
        for text in ('흐름이 자연스럽게 이어진 거죠','보통 그렇게 하는 거죠',
                     '운영진이 합의한 거죠','자료가 어제 들어온 거였고'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))

    def test_v4_discourse_tails_keep_noun_followups(self):
        for text in ('음 사실은요','그런데 원래는요','저기 나중에는요','아 결국은요'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))
        for text in ('인원은요','그럼 기간은요'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))

    def test_v4_backchannel_and_failed_recall_are_not_questions(self):
        for text in ('아 그러니까요','맞아요 그러니까요','누가 결정했는지 기억이 안 나요',
                     '그 숫자는 기억이 안나요'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))
        # The deferred quote ambiguity must keep its existing behaviour.
        self.assertIsNotNone(self.detect('담당자가 먼저 보셨는데요'))

    def test_v4_b_nida_boundaries_keep_exact_original_span(self):
        for lead in ('마이크 음성이 이제 들립니다','마이크 소리가 나옵니다',
                     '제가 순서를 먼저 봅니다','제가 안내문을 드립니다','마이크 소리가 잘 됩니다'):
            text=lead+' 합성😀 자료의 기준이 무엇인지 궁금합니다'
            with self.subTest(lead=lead):
                candidate=self.detect(text);self.assertIsNotNone(candidate)
                self.assertEqual((candidate.start,candidate.end,candidate.text),(0,len(text),text))
                self.assertTrue(candidate.confirmation_required)

    def test_v4_indirect_demonstrative_reason(self):
        for text in ('이 수치는 왜 그런지 궁금합니다',
                     '이 표는 왜 이런지 궁금하네요','왜 저런지 궁금해요'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))
        for text in ('값이 왜 그런지 확인했어요','이 자료가 왜 이런지 알았습니다'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))

    def test_v4_narrow_jyo_excludes_quotes_and_agreement(self):
        for text in ('담당자는 누구죠','어느 부분을 점검하셨죠','직접 검수하셨죠'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))
        for text in ('네 맞죠','당연히 그렇죠','물론이죠','그게 편이죠','다음 주이겠죠',
                     '담당자가 왜 늦냐고 하셨죠'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))

    def test_v4_additional_explicit_requests(self):
        for verb in ('보내','정리해','작성해','검토해','제출해','확인해'):
            with self.subTest(verb=verb):
                self.assertIsNotNone(self.detect('합성 메모를 '+verb+' 주시겠어요'))
                self.assertIsNone(self.detect('합성 메모를 '+verb+' 주셨습니다'))

    def test_v4_continuation_restores_discourse_followups(self):
        for text in ('그러면 나중에는요','그럼 이제 처음에는요','  그럼, 지금은요'):
            with self.subTest(text=text):
                candidate=self.detect(text);self.assertIsNotNone(candidate)
                self.assertEqual((candidate.start,candidate.end,candidate.text),(0,len(text),text))
                self.assertTrue(candidate.confirmation_required)
        for text in ('나중에는요','잠깐 그때는요','그럼에도 지금은요',
                     '그럼에도 불구하고 원래는요','그럼 저는요'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))

    def test_v4_confirmation_uses_wh_after_last_eoyo_predicate(self):
        for text in ('무엇을 더 바라겠어요 준비는 마쳤죠',
                     '누구에게 부탁하겠어요 순서대로 했죠',
                     '누가 여기 남아 있어요 다 함께 이동했죠',
                     '어느 누가 더 원하겠어요, 같은 절차를 썼죠'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))
        for text in ('잠깐 살펴보겠어요 최종 담당자는 누구죠',
                     '기록을 보겠어요 직접 설정하셨죠',
                     '오늘 현장에 있어요 어느 기준을 적용했죠'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))

    def test_v5_seyo_needs_wh_in_the_final_predicate(self):
        for text in ('배포 순서는 어떻게 잡으세요','문서 검수는 누가 맡으세요',
                     '이 오류는 어디서 고치세요','초기 설정은 어떤 값을 쓰세요',
                     '잠깐 살펴보겠어요 실제 담당자는 누가 맡으세요'):
            with self.subTest(text=text):
                candidate=self.detect(text);self.assertIsNotNone(candidate)
                self.assertEqual((candidate.start,candidate.end,candidate.text),(0,len(text),text))
                self.assertTrue(candidate.confirmation_required)
        for text in ('언제 한번 전시를 보러 오세요','어디든 편한 자리에 앉으세요',
                     '뭐든 원하는 것을 고르세요','아무거나 먼저 골라 두세요',
                     '어디로도 옮기지 마세요','이 도구를 먼저 써 보세요',
                     '누가 도와주겠어요 지금은 직접 하세요',
                     '언제 한 번 요약을 정리해 주세요','아무 데나 내용을 작성해 주세요',
                     '언제 한 번만 간단히 설명해 주세요','누구나 편하게 작성하세요',
                     '담당자가 어디서 고쳤냐고 말씀하세요'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))

    def test_v5_restatement_requires_honorific_past_and_no_own_speech(self):
        for text in ('그 점검은 직접 맡으셨다는 말씀이시죠',
                     '원래 순서를 바꾸셨다는 말씀이죠','그 항목을 먼저 보셨다는 거죠'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))
        for text in ('결국 점검이 핵심이라는 거죠','비슷한 틀로 처리했다는 말씀이죠',
                     '기능이 이미 구현됐다는 거죠','제 말은 내용을 먼저 보셨다는 거죠',
                     '제 말은 그 항목을 먼저 보셨다는 말씀이시죠'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))

    def test_v5_alone_allows_only_direct_wh_or_honorific_questions(self):
        for text in ('그 점검은 어떻게 혼자 끝내셨어요','혼자 검수하셨죠',
                     '혼자 고르시는지 궁금합니다','그 문서는 왜 혼자 옮겼어요'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))
        for text in ('혼자 항목을 채웠어요','혼잣말이었어요','저는 왜 혼자 골랐어요',
                     '혼자 왜 막혔는지 궁금합니다','혼자 어떻게 했는지 확인했어요',
                     '누가 고르겠어요 혼자 직접 결정했죠'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))

    def test_v5_seyo_indefinite_softeners_are_not_wh(self):
        for text in ('어디 좀 둘러보고 오세요','뭐 한번 골라 드세요','누구 좀 안쪽으로 모셔오세요',
                     '어디에 좀 놓으세요','누구를 한 번 불러 오세요','무엇을 한번 골라 드세요'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))
        for text in ('담당자를 어디서 찾으세요','무엇을 먼저 살피세요','그 일은 누구와 나누세요'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))

    def test_v5_seyo_wh_in_conditional_does_not_justify_request(self):
        for text in ('어디 불편하시면 잠깐 누우세요','언제 일이 마무리되거든 먼저 나오세요',
                     '무엇이 떠오르면 종이에 적으세요','누가 오더라도 그대로 계세요',
                     '어디 다녀오셨으면 쉬세요'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))
        for text in ('일이 끝나면 어느 문으로 나가세요','누가 오거든 누구에게 맡기세요',
                     '어디 아프시면 어느 진료실로 가세요'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))

    def test_v5_seyo_discourse_mwo_keeps_literal_drawing_question(self):
        for text in ('뭐 하러 벌써 움직이세요','뭐 이런 일로 당황하세요','뭐 그런 얘기를 믿으세요',
                     '뭐 이렇게 오래 기다리세요','뭐 그렇게 빨리 나오세요','뭐 그리 서두르세요'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))
        for text in ('이번에는 뭐 만드세요','화폭에는 뭐 그리세요',
                     '뭐 그런 상황이라면 누가 맡으세요'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))

    def test_v5_seyo_accepts_only_marked_or_immediate_bare_wh(self):
        for text in ('쉬는 날에는 뭐 읽으세요','검수할 때 누구랑 일하세요',
                     '이 상자는 어디로 옮기세요','조사는 언제부터 시작하세요',
                     '점심에는 뭘 드세요','이 표는 무슨 기준으로 나누세요',
                     '원래 어디 소속이세요','다음 약속은 언제 이세요'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))
        for text in ('누구 금방 불러 오세요','어디 조용히 쉬다 가세요',
                     '뭐 조금 집어 드세요','무엇 두 개 챙기세요','언제 슬쩍 놀러 오세요',
                     '뭐라도 집어 넣으세요','누구든 옆에 앉으세요','어디서든 한동안 머무세요'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))

    def test_v5_seyo_wh_must_follow_the_last_subordinate_clause(self):
        for text in ('어디 들르실 때 가방을 챙기세요','뭐 드실 때마다 물도 마시세요',
                     '누구를 만날 때 웃으세요','무엇이 보일 때부터 천천히 걸으세요',
                     '어떤 항목이 빠졌는데 먼저 채우세요','어디 아프니까 앉으세요',
                     '누구를 부르니까 옆으로 가세요','누가 묻든 같은 답을 하세요',
                     '어디로 가든지 연락은 주세요'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))
        for text in ('들어갈 때 누구랑 다니세요','비가 오니까 어느 통로로 다니세요',
                     '먼저 확인했는데 뭘 바꾸세요','뭐가 필요하면 어디서 찾으세요'):
            with self.subTest(text=text):self.assertIsNotNone(self.detect(text))

    def test_v5_seyo_new_wh_forms_do_not_expand_other_endings(self):
        for text in ('그 종이는 뭘 닦으세요','무슨 재료를 쓰세요','이곳은 어디 소속 이세요',
                     '혼자 뭘 고르세요','혼자 무슨 장비를 쓰세요'):
            with self.subTest(text=text):
                candidate=self.detect(text);self.assertIsNotNone(candidate)
                self.assertEqual((candidate.start,candidate.end,candidate.text),(0,len(text),text))
                self.assertTrue(candidate.confirmation_required)
        for text in ('무슨 재료를 썼어요','뭘 닦았어요'):
            with self.subTest(text=text):self.assertIsNone(self.detect(text))

    def test_public_and_development_corpora_have_no_new_false_positives(self):
        # Deliberate allowlist: never enumerate or load hidden evaluation sets.
        root=Path(__file__).resolve().parents[1]/'prototype'
        row=re.compile(r'^\s*(\d+)\s*\|\s*([QN])\s*\|\s*([^|]+?)\s*\|\s*(.+?)\s*$')
        for name,target in (('QUESTION_DETECT_SET.md',40),('QUESTION_DETECT_DEV2.md',39),
                            ('QUESTION_DETECT_DEV3.md',36)):  # Claude edited DEV3 lines 25/31/46/55 after Codex measured 37
            counts=dict(tp=0,fp=0,tn=0,fn=0)
            missed=[]
            for line in (root/name).read_text(encoding='utf-8').splitlines():
                match=row.match(line)
                if match is None:continue
                number,label,_,text=match.groups()
                found=self.detect(text) is not None
                counts[('tp' if found else 'fn') if label=='Q' else ('fp' if found else 'tn')]+=1
                if label=='Q' and not found:missed.append(number)
            with self.subTest(corpus=name):
                self.assertEqual(sum(counts.values()),80)
                self.assertEqual(counts['fp'],0)
                self.assertGreaterEqual(counts['tp'],target)
                if name=='QUESTION_DETECT_DEV2.md':
                    # Handoff 53: ambiguous declarative row, labels remain untouched.
                    self.assertEqual(missed,['36'])


if __name__=='__main__':unittest.main()
