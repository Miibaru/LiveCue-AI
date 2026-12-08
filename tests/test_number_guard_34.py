"""Chapter 34 QN-13..17 synthetic regressions; no corpus fixtures or models."""
import json
import unittest
from decimal import Decimal
from unittest.mock import patch

from backend.livecue.domain.number_guard import bounded_quote,grounded,measurements

N0='서버 장애 대응 절차를 설명하겠습니다.'


class NumberGuard34Tests(unittest.TestCase):
    def test_partial_sino_and_native_numerals_and_units_are_dropped(self):
        for limit in (300,400):
            for suffix,offset in (('삼만오천 건입니다',2),('삼만 오천 건입니다',3),
                    ('삼십 퍼센트입니다',5),('삼십밀리초입니다',4),
                    ('스물다섯 건입니다',2),('1억5,000만 원입니다',5)):
                with self.subTest(limit=limit,suffix=suffix):
                    prefix='가'*(limit-offset)
                    self.assertEqual(bounded_quote(prefix+suffix,limit),prefix)
        quote=bounded_quote('가'*298+'삼만오천 건입니다',300)
        self.assertEqual(quote,'가'*298)
        self.assertFalse(grounded('3만 건인가요?',[quote]))
        for full,question in (('가'*298+'삼만명이 왔다','30000원이 들었나요?'),('가'*298+'12 ms 지연','12초 지연인가요?'),
                ('가'*298+'삼만 건입니다','3만 원인가요?')):
            with self.subTest(full=full):
                quote=bounded_quote(full,300);self.assertEqual(quote,'가'*298)
                self.assertFalse(grounded(question,[quote]))
        self.assertEqual(bounded_quote('가'*298+'삼만 그리고',300),'가'*298+'삼만')
        self.assertEqual(bounded_quote('  삼만오천 건  ',300),'삼만오천 건')

    def test_nonpositive_quote_limit_returns_empty(self):
        for limit in (0,-1,-300):self.assertEqual(bounded_quote('  삼십 건  ',limit),'')
        self.assertEqual(bounded_quote('',300),'')

    def test_prefix_attached_single_sino_count_is_still_a_number(self):
        for prefix,unit,kind in (('최대','건','case'),('평균','명','person'),
                ('최소','개','item'),('누적','장','sheet'),('합계','회','occurrence')):
            with self.subTest(prefix=prefix):
                question=prefix+'오 '+unit+'인가요?'
                self.assertEqual(measurements(question),(frozenset([(Decimal(5),kind)]),False))
                self.assertFalse(grounded(question,[N0]))
                self.assertTrue(grounded(question,['5'+unit]))
        self.assertEqual(measurements('생육 단계의 차이는 무엇인가요?'),(frozenset(),False))
        self.assertTrue(grounded('생육 단계의 차이는 무엇인가요?',[N0]))

    def test_attached_known_count_nouns_hold_without_authorizing_source_values(self):
        for phrase in ('삼모듈','세모듈','두팀','네팀','삼부서','오그룹','삼서버','삼팀','세팀'):
            with self.subTest(phrase=phrase):
                question=phrase+'으로 나눴나요?'
                self.assertTrue(measurements(question)[1])
                self.assertFalse(grounded(question,[N0]))
                self.assertEqual(measurements(phrase,'source'),(frozenset(),False))
                self.assertFalse(grounded('3건인가요?',[phrase]))
        for word in ('세션','네트워크','오탐률','육안','사람','오역','사진','오염','오작동','오른','오버플로우','세정','세관'):
            with self.subTest(word=word):self.assertEqual(measurements(word),(frozenset(),False))

    def test_numeric_dictionary_homonyms_with_copula_hold_only_in_question(self):
        for word in ('사명','오명','사건','이건'):
            for ending in ('인가요','이었나요','였나요','입니다'):
                with self.subTest(word=word,ending=ending):
                    phrase=word+ending
                    self.assertTrue(measurements(phrase)[1])
                    self.assertFalse(grounded(phrase,[N0]))
                    self.assertEqual(measurements(phrase,'source'),(frozenset(),False))
        for question in ('이건 왜 그런가요?','사건 경위','사명은 무엇인가요?','오명을 어떻게 벗었나요?'):
            with self.subTest(question=question):self.assertEqual(measurements(question),(frozenset(),False))

    def test_arm_after_object_noun_is_lexical_but_person_count_still_reads(self):
        for noun in ('로봇','기계','지게','크레인','의수'):
            for tail in ('동작','끝단'):
                with self.subTest(noun=noun,tail=tail):
                    text=noun+' 팔 '+tail
                    self.assertEqual(measurements(text),(frozenset(),False))
                    self.assertEqual(measurements(text,'source'),(frozenset(),False))
        for phrase in ('직원 팔 명','로봇 팔 개'):
            self.assertEqual({v for v,u in measurements(phrase)[0]},{Decimal(8)})
            self.assertFalse(grounded(phrase,[N0]))
        self.assertTrue(grounded('직원 팔 명인가요?',['직원 8명']))

    def test_new_lexical_words_never_hide_a_separate_number(self):
        for word in ('영구','영구적','백로그','백도어','오라클'):
            with self.subTest(word=word):
                self.assertEqual(measurements(word+' 보존'),(frozenset(),False))
                self.assertEqual(measurements(word+' 보존','source'),(frozenset(),False))
                self.assertFalse(grounded(word+' 삼십 건인가요?',[N0]))
                self.assertFalse(grounded('30건인가요?',[word+' 보존']))


class SinoQuoteCompositionTests(unittest.TestCase):
    def test_upstream_model_guard_and_card_share_sino_trimmed_quote(self):
        import test_local_gemma as local
        from backend.livecue.application.manual_speech import admit_manual_speech
        fx=local.LocalGemmaTests();fx.setUp();self.addCleanup(fx.doCleanups)
        fx.p.local_context=True
        prefix='설계의 제한을 설명합니다. '
        text=prefix+'가'*(298-len(prefix))+'삼만오천 건입니다'
        admit_manual_speech(fx.p,expected=fx.s.snapshot(),cancellation=fx.token(),segment_id='sino-boundary',
            revision=1,text=text,user_confirmed=True)
        fx.s.resume();fx.server.text='3만 건인가요?'
        with patch('socket.socket',side_effect=AssertionError('no_socket')),patch('subprocess.Popen',side_effect=AssertionError('no_process')):
            self.assertEqual(fx.run_command().status,'held')
        self.assertIn(json.dumps(text[:298],ensure_ascii=False),fx.server.calls[-1][0])
        self.assertFalse(fx.p.drafts())
        fx.server.text='어떤 제약이 있나요?'
        self.assertEqual(fx.run_command().status,'completed')
        from backend.livecue.application.presentation_cards import PresentationCardProjector
        card=PresentationCardProjector(fx.p).project(fx.p.drafts()[0],fx.token())
        self.assertEqual(card.transcript_evidence[0].quote,text[:298])
        self.assertIn(card.transcript_evidence[0].quote,text)
