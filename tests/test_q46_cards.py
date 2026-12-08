"""Q46: displayed review cards persist until replaced/dismissed; start timings are numeric.

Synthetic audio, memory HTTP and a fake credential store only. No real microphone or network.
"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from test_dictation_pc import until,TEXT
from test_groq_stt import response
from test_groq_llm import completion,QUESTION
from test_groq_session import SYNTHETIC_KEY
from apps.windows.livecue_desktop.view_text import CardText
from backend.livecue.application.dictation import DictationDenied,DictationRow
from backend.livecue.application.live_card_log import LiveCardLog
from backend.livecue.application.transcript_export import export_transcript
from backend.livecue.providers.contracts import AudioSegment,Identity
import test_dictation_qt as fixture


def question(text,index):
    return dict(question=text,transcripts=[index],references=[])


class CardRetentionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.DictationQtTests.setUpClass();cls.app=fixture.DictationQtTests.app

    def setUp(self):
        self.fx=fixture.DictationQtTests();self.fx.app=self.app
        self.addCleanup(lambda:self.assertTrue(self.fx.doCleanups()))
        self.fx.setUp();self.w=self.fx.w;self.w.show();self.app.processEvents()
        self.w.mode_buttons['presentation'].click()
        self.w.key_edit.setText(SYNTHETIC_KEY);self.w.key_save.click()
        until(lambda:self.w.start_button.isEnabled(),self.app)
        self.w.start_button.click();until(lambda:self.fx.source.status().state=='on',self.app)

    def feed(self,text,index):
        self.fx.http.plans.append(response(text))
        self.fx.source.feed(AudioSegment('q46-'+str(index),1600*index,b'\0\1'*1600))
        until(lambda:len(self.w.live.read().rows)>index,self.app)

    def card(self,text,transcript=1):
        until(lambda:self.w.generation_button.isEnabled(),self.app)
        self.fx.http.plans.append(completion(question(text,transcript)))
        self.w.generation_button.click()
        until(lambda:text in self.w.cards['presentation'][1].toPlainText(),self.app)
        return self.w.cards['presentation'][1].toPlainText()

    def test_card_stays_with_marker_until_new_card_or_dismiss(self):
        self.feed(TEXT,0)
        first=self.card(QUESTION['question'],1)
        self.assertNotIn('이전 발언 기준',first)
        flow=self.fx.controller._generation.service._presentation
        self.assertTrue(flow._drafts)
        self.feed('새로 말한 합성 문장입니다.',1)
        until(lambda:'이전 발언 기준' in self.w.cards['presentation'][1].toPlainText(),self.app)
        retained=self.w.cards['presentation'][1].toPlainText()
        self.assertIn(QUESTION['question'],retained)
        # The draft is still invalidated; only the display copy remains.
        self.assertFalse(flow._drafts);self.assertFalse(flow._completed_cards)
        second=self.card('새 질문인가요?',2)
        self.assertIn('새 질문인가요?',second);self.assertNotIn('이전 발언 기준',second)
        self.w.cards['presentation'][2].click()
        until(lambda:self.w.cards['presentation'][1].toPlainText().startswith('표시할 최신 검토 결과가 없습니다'),self.app)
        self.assertIsNone(self.w._card_values.get('presentation'))

    def test_save_before_finish_is_denied_even_with_rows(self):
        self.feed(TEXT,0)
        self.assertTrue(self.w.live.read().rows);self.assertFalse(self.w.live.read().finished)
        with TemporaryDirectory() as folder:
            with self.assertRaises(DictationDenied):self.w.live.save(folder,user_confirmed=True)
            self.assertEqual(list(Path(folder).iterdir()),[])

    def test_stale_retained_card_disables_reference_options(self):
        self.feed(TEXT,0);self.card(QUESTION['question'],1)
        self.feed('새로 말한 합성 문장입니다.',1)
        until(lambda:'이전 발언 기준' in self.w.cards['presentation'][1].toPlainText(),self.app)
        state=self.w._view.status.expected
        old=CardText('presentation','발표 질문','이전 카드 본문',True,
            Identity(state.session_id,state.config_revision,max(0,state.context_revision-1),state.epoch,'old-card'),
            ('1. 합성 자료',))
        self.w._retained_cards['presentation']=old
        self.w.refresh()
        self.assertEqual(self.w.reference_choices.count(),0)
        self.assertFalse(self.w.reference_button.isEnabled())
        self.assertEqual(self.w._card_values['presentation'].reference_options,())

    def test_stop_clears_retained_card(self):
        self.feed(TEXT,0);self.card(QUESTION['question'],1)
        self.w.stop_button.click()
        until(lambda:self.w.live.read().finished,self.app);self.w.refresh()
        self.assertEqual(self.w.cards['presentation'][1].toPlainText(),'표시할 최신 검토 결과가 없습니다.')
        self.assertFalse(self.w._retained_cards)

    def test_start_timing_label_is_bounded_numbers(self):
        text=self.w.start_timing_label.text()
        self.assertIn('시작→재개 확인',text);self.assertNotIn('sounddevice 준비',text)
        self.w.live.start_timing.set(button_to_ready_ms=120,import_ms=20,device_select_ms=900,stream_open_ms=300)
        self.w.refresh()
        text=self.w.start_timing_label.text()
        for part in ('시작→재개 확인 120 ms','sounddevice 준비 20 ms','장치 선택 900 ms','스트림 열기 300 ms','총 1340 ms'):
            self.assertIn(part,text)


class LiveCardLogTests(unittest.TestCase):
    def test_cards_are_truncated_and_saved_literally(self):
        log=LiveCardLog()
        body='가'*LiveCardLog.MAX_TEXT+'나'
        log.observe({'presentation':SimpleNamespace(body=body,dismiss_identity=SimpleNamespace(request_id='card-1'))},1.0)
        rows=log.rows()
        self.assertEqual(len(rows),1);self.assertEqual(len(rows[0][2]),LiveCardLog.MAX_TEXT)
        self.assertNotIn('나',rows[0][2])
        with TemporaryDirectory() as folder:
            path=export_transcript((DictationRow(0.,1.,'합성 전사'),),folder,user_confirmed=True,cards=rows)
            text=path.read_text(encoding='utf-8')
            self.assertIn(rows[0][2],text);self.assertNotIn('나',text)


if __name__=='__main__':unittest.main()
