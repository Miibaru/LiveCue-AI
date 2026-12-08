"""Live candidate UI with synthetic audio, credentials and HTTP only."""
import unittest
from unittest.mock import patch
import test_dictation_qt as fixture
from test_dictation_pc import until,TEXT
from test_groq_stt import response
from test_groq_llm import completion,QUESTION
from backend.livecue.providers.contracts import AudioSegment

class LiveQtTests(unittest.TestCase):
    setUpClass=classmethod(lambda cls:fixture.DictationQtTests.setUpClass.__func__(cls))
    setUp=fixture.DictationQtTests.setUp
    cleanup=fixture.DictationQtTests.cleanup
    ready=fixture.DictationQtTests.ready
    def choose(self):
        self.w.generation_mode.setCurrentIndex(self.w.generation_mode.findData(getattr(self,'mode','presentation')))
    def start(self):
        self.ready();self.w.start_button.click();until(lambda:self.source.status().state=='on',self.app)
    def feed(self,text=TEXT,index=0):
        self.http.plans.append(response(text));self.source.feed(AudioSegment('live-qt-'+str(index),1600*index,b'\0\1'*1600))
        until(lambda:text in self.w.live_text.toPlainText(),self.app)
    def candidate(self):
        self.mode='interview';self.start();self.feed('왜 이 방식을 선택했나요')
        until(lambda:self.w._shown_candidate is not None and self.w._view.manual_input.expected==self.w._shown_candidate.expected,self.app)
    def test_presentation_manual_card_latency_and_end_summary(self):
        self.start();self.feed();self.assertEqual(len(self.http.calls),1)
        until(lambda:self.w.generation_button.isEnabled(),self.app)
        self.http.plans.append(completion(QUESTION));self.w.generation_button.click()
        until(lambda:any(label.text() for label in self.w.card_latency.values()),self.app)
        chips=' '.join(label.text() for label in self.w.card_latency.values())
        # 102 보강 1: a manual card reports 버튼→카드 only, never 발화 끝→카드.
        for text in ('전사','생성','버튼→카드'):self.assertIn(text,chips)
        self.assertNotIn('발화 끝→카드',chips)
        self.assertEqual(len(self.http.calls),2)
        self.w.stop_button.click();until(lambda:self.w.live.read().finished,self.app);self.w.refresh()
        self.assertIn('중앙',self.w.metrics_summary.text());self.assertTrue(self.w.save_metrics.isEnabled())
    def test_candidate_ignore_does_not_generate(self):
        self.candidate();self.w.candidate_ignore.click();self.assertIsNone(self.w.live.candidates.read())
        self.assertEqual(len(self.http.calls),1);self.assertEqual(self.access.view().tokens,0)
    def test_candidate_edit_uses_existing_unconfirmed_editor(self):
        self.candidate();self.w.candidate_edit.click();dialog=self.w._manual_input_dialog
        self.assertEqual(dialog.question_body.toPlainText(),'왜 이 방식을 선택했나요')
        self.assertTrue(dialog.save_question_button.isEnabled());self.assertIsNone(self.controller._generation.service._interview._question)
        self.assertTrue(self.w.live.wait_closed(3));self.assertEqual(len(self.http.calls),1)
    def test_candidate_accept_confirms_without_llm_and_requires_experience(self):
        self.candidate();self.w.candidate_accept.click()
        flow=self.controller._generation.service._interview
        until(lambda:flow._question is not None and flow._question.confirmed,self.app)
        self.assertEqual(len(self.http.calls),1);self.assertTrue(self.access.session.snapshot().paused)
        self.assertTrue(self.w.live.wait_closed(3));self.assertEqual(self.source.status().state,'off')
    def test_rejected_mode_attempt_stops_capture_and_candidate(self):
        self.candidate();self.w.generation_mode.setCurrentIndex(self.w.generation_mode.findData('presentation'))
        until(lambda:not self.w.live.read().active,self.app)
        self.assertEqual(self.w.generation_mode.currentData(),'interview');self.assertIsNone(self.w.live.candidates.read())
        self.assertEqual(self.source.status().state,'off');self.assertEqual(len(self.http.calls),1)

    def test_auto_toggle_is_presentation_only_and_off_by_default(self):
        self.ready()
        self.assertFalse(self.w.auto_toggle.isChecked());self.assertTrue(self.w.auto_toggle.isVisible())
        self.w.generation_mode.setCurrentIndex(self.w.generation_mode.findData('interview'))
        self.assertFalse(self.w.auto_toggle.isVisible())
        self.assertFalse(self.w.auto_toggle.isChecked())
        self.w.generation_mode.setCurrentIndex(self.w.generation_mode.findData('presentation'))
        self.assertTrue(self.w.auto_toggle.isVisible())
    def test_auto_card_caption_and_session_summary(self):
        self.start();self.feed();self.assertEqual(len(self.http.calls),1)
        self.w.auto_toggle.setChecked(True)
        self.http.plans.append(completion(QUESTION))
        until(lambda:self.w.card_latency['presentation'].text().startswith('자동 생성됨'),self.app)
        chips=self.w.card_latency['presentation'].text()
        self.assertIn('발언 00:00 기준',chips);self.assertIn('발화 끝→카드',chips)
        self.assertNotIn('버튼→카드',chips);self.assertNotIn('수동 생성',chips)
        self.assertEqual(len(self.http.calls),2)
        self.w.stop_button.click();until(lambda:self.w.live.read().finished,self.app);self.w.refresh()
        self.assertIn('자동 1건',self.w.metrics_summary.text());self.assertIn('건너뜀',self.w.metrics_summary.text())

    def test_toggle_off_cancels_pending_auto_request_and_discards_result(self):
        """N3 on screen: toggling off while the request is in flight leaves no automatic card."""
        self.start();self.feed();self.assertEqual(len(self.http.calls),1)
        self.w.auto_toggle.setChecked(True)
        self.http.block=True;self.http.release.clear()
        until(lambda:len(self.http.calls)==2,self.app)
        self.w.auto_toggle.setChecked(False)
        self.http.block=False;self.http.release.set()
        until(lambda:self.w.live.auto_generation_summary().discarded==1,self.app)
        summary=self.w.live.auto_generation_summary()
        self.assertEqual((summary.automatic,summary.cancelled,summary.discarded),(0,1,1))
        self.assertNotIn('자동 생성됨',self.w.card_latency['presentation'].text())
        self.assertIsNone(self.w._auto_ticket);self.assertEqual(self.w._auto_cancelled,[])
        self.w.auto_toggle.setChecked(False)
        self.w.stop_button.click();until(lambda:self.w.live.read().finished,self.app);self.w.refresh()
        self.assertIn('취소 1',self.w.metrics_summary.text())
        self.assertIn('폐기 1',self.w.metrics_summary.text())
        self.assertIn('자동 0건',self.w.metrics_summary.text())
