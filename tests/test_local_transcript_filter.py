import unittest
from backend.livecue.workers.local_transcript_filter import filter_transcript,COUNTERS,HALLUCINATIONS
from backend.livecue.workers.local_engine_wire import encode,decode,LocalEngineError

class TranscriptFilterTests(unittest.TestCase):
    def test_qoder_nine_overdeletion_probes(self):
        for source,expected,seconds in (
            ('이 영상은 자막 제공.','이 영상은 자막 제공.',5),
            ('발표 자료는 자막 제공.','발표 자료는 자막 제공.',5),
            ('영상 시청해 주셔서 감사합니다.','영상 시청해 주셔서 감사합니다.',2),
            ('네, 네, 네, 네','네',3),
            ('네, 네, 네, 네, 알겠습니다.','네, 알겠습니다.',3),
            ('감사합니다. 감사합니다. 감사합니다. 감사합니다.','감사합니다.',3),
            ('하나, 둘, 셋, 넷, 다섯','하나, 둘, 셋, 넷, 다섯',2),
            ('첫째, 둘째, 셋째, 넷째','첫째, 둘째, 셋째, 넷째',2),
            ('감사합니다.','감사합니다.',2)):
            with self.subTest(source=source):self.assertEqual(filter_transcript(source,seconds)[0],expected)

    def test_variant_tails_and_comma_boundaries(self):
        for phrase in ('KBS 뉴스였습니다.','MBC 뉴스였습니다.','SBS 뉴스였습니다.',
                       '좋아요와 구독 부탁드립니다.','구독과 좋아요 부탁드립니다.',
                       'Thank you for watching.','자막 제작: 담당자'):
            for prefix in ('','발표를 마칩니다,','발표를 마칩니다, ','발표를 마칩니다. '):
                with self.subTest(phrase=phrase,prefix=prefix):
                    text,counts=filter_transcript(prefix+phrase,10)
                    self.assertEqual(text,prefix.rstrip());self.assertEqual(counts['hallucination_dropped'],1)
        self.assertEqual(filter_transcript('화면 아래 자막 제공 설정을 켜 주세요.',10)[0],'화면 아래 자막 제공 설정을 켜 주세요.')

    def test_full_and_trailing_fixed_phrases(self):
        for phrase in HALLUCINATIONS:
            self.assertEqual(filter_transcript(phrase+'.',10)[0],'')
            text,counts=filter_transcript('설계 변경을 설명합니다. '+phrase+'.',10)
            self.assertEqual(text,'설계 변경을 설명합니다.');self.assertEqual(counts['hallucination_dropped'],1)
    def test_ordinary_expressions_inside_sentences_are_preserved(self):
        for text in ('감사합니다','감사합니다. 다음은 설계입니다.','구독과 좋아요의 효과를 분석했습니다.',
            '시청해 주셔서 감사합니다라는 문구를 분석했습니다.'):
            self.assertEqual(filter_transcript(text,10)[0],text)
    def test_loop_trim_and_majority_drop(self):
        text='설계 변경의 다양한 제약과 배경을 설명합니다. '+('재시도 '*4)+'끝입니다.'
        cleaned,counters=filter_transcript(text,10)
        self.assertEqual(cleaned.count('재시도'),1);self.assertEqual(counters['repetition_trimmed'],1)
        self.assertEqual(filter_transcript('같은 말 '*5,10)[0],'')
    def test_unhinted_runaway_and_empty(self):
        text,counts=filter_transcript('가'*121,10)
        self.assertEqual(text,'');self.assertEqual(counts['runaway_dropped'],1)
        self.assertEqual(filter_transcript('',1),('',dict.fromkeys(COUNTERS,0)))
    def test_diagnostics_wire_accepts_only_bounded_counts(self):
        row=dict(request_id='synthetic',type='no_speech',text='',transcript_diagnostics=dict.fromkeys(COUNTERS,0))
        self.assertEqual(decode(encode(row)),row)
        for invalid in ([],{},dict.fromkeys(COUNTERS,True),dict.fromkeys(COUNTERS,-1),dict.fromkeys(COUNTERS,4097)):
            with self.assertRaises(LocalEngineError):decode(encode(dict(row,transcript_diagnostics=invalid)))
