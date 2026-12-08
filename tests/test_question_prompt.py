"""Question prompt builder and the trivial-utterance prefilter (pure text, no model)."""
import unittest
from backend.livecue.providers.question_prompt import MAX_QUOTE,build,trivial_utterance


class TrivialUtteranceTests(unittest.TestCase):
    def test_greetings_and_acknowledgements_are_trivial(self):
        for text in ('네, 그렇습니다.','네','감사합니다.','안녕하세요, 오늘 발표를 맡은 김민수입니다.','음, 네.'):
            self.assertIs(trivial_utterance(text),True,text)

    def test_substantive_sentences_are_not_trivial(self):
        for text in ('저희 앱은 노트북 안에서 음성을 전사하고, 전사된 내용으로 후속 질문을 만들어 줍니다.',
                     '네, 그런데 정확도는 90퍼센트입니다.',
                     '안녕하세요, 오늘은 로컬에서 동작하는 실시간 음성 인식에 대해 발표하겠습니다.',
                     '광합성은 빛에너지를 화학에너지로 바꾸는 과정입니다.'):
            self.assertIs(trivial_utterance(text),False,text)


class BuildTests(unittest.TestCase):
    def test_versions_carry_difficulty_quote_and_references(self):
        for version in ('v1','v2','v3','v4'):
            prompt=build('hard','발언 본문입니다 가나다',['참고 자료 내용'],version)
            self.assertIn('hard',prompt);self.assertIn('발언 본문입니다 가나다',prompt);self.assertIn('참고 자료 내용',prompt)
            self.assertIn('HOLD',prompt)

    def test_current_version_defines_difficulty_and_forbids_restating(self):
        prompt=build('easy','x',[])
        for needle in ('easy:','medium:','hard:','다시 묻지 마세요'):self.assertIn(needle,prompt)

    def test_quote_and_reference_are_bounded_and_no_example_leak_in_default(self):
        prompt=build('medium','가'*5000,['나'*5000])
        self.assertLessEqual(prompt.count('가'),MAX_QUOTE+10);self.assertLessEqual(prompt.count('나'),MAX_QUOTE+10)
        self.assertNotIn('불량률',prompt)       # few-shot example text leaked into answers in v3, so it is not the default


if __name__=='__main__':unittest.main()
