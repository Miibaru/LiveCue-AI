"""Question history retention/deletion with synthetic audio, HTTP and credentials."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
import unittest
import os
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from shiboken6 import isValid
from test_dictation_pc import until,TEXT
from test_groq_stt import response
from test_groq_llm import completion,QUESTION
from test_groq_session import SYNTHETIC_KEY
from backend.livecue.domain.experiences import RegisteredFact,STARSection
from backend.livecue.application.live_card_log import LiveCardLog
from backend.livecue.providers.contracts import AudioSegment
import test_dictation_qt as fixture


class QuestionStackModelTests(unittest.TestCase):
    def card(self,key,body):return SimpleNamespace(body=body,dismiss_identity=SimpleNamespace(request_id=key))
    def test_delete_one_or_all_omits_export_rows_and_does_not_resurrect_current_card(self):
        log=LiveCardLog();first=self.card('first','첫 질문');second=self.card('second','두번째 질문')
        log.observe({'presentation':first},1.);log.observe({'presentation':second},2.)
        self.assertTrue(log.remove(('presentation','first')))
        self.assertEqual([r[2] for r in log.rows()],['두번째 질문'])
        log.remove(('presentation','second'));log.observe({'presentation':second},3.)
        self.assertEqual(log.entries(),())
        log.observe({'presentation':self.card('third','세번째 질문')},4.)
        log.discard();log.observe({'presentation':self.card('third','세번째 질문')},5.)
        self.assertEqual(log.rows(),())
        log.observe({'presentation':self.card('fourth','네번째 질문')},6.)
        self.assertEqual([r[2] for r in log.rows()],['네번째 질문'])
    def test_deleted_identities_survive_other_cards_and_reset_only_with_the_session(self):
        log=LiveCardLog();log.LIMIT=3
        first=self.card('first','삭제할 질문');second=self.card('second','다른 질문')
        log.observe({'presentation':first},1.);log.remove(('presentation','first'))
        log.observe({'presentation':second},2.);log.observe({'presentation':first},3.)
        self.assertEqual([e.request_id for e in log.entries()],['second'])
        log.discard();log.observe({'presentation':first},4.)
        self.assertEqual(log.entries(),())
        # Deletions in another mode cannot evict the latest suppressed presentation card.
        for index in range(5):
            log.observe({'interview':self.card(str(index),'합성 답변')},float(index))
            log.discard()
        self.assertTrue(log.is_deleted(('presentation','first')))
        self.assertTrue(log.is_deleted(('interview','4')))
        self.assertFalse(log.is_deleted(('interview','0')))
        log.clear();log.observe({'presentation':first},5.)
        self.assertFalse(log.is_deleted(('presentation','first')))
        self.assertEqual([e.request_id for e in log.entries()],['first'])
        for index in range(5):
            log.observe({'interview':self.card(str(index),'합성 답변')},float(index))
        self.assertNotIn('first',[e.request_id for e in log.entries()])
        log.discard()
        self.assertTrue(log.is_deleted(('presentation','first')))

    def test_history_keeps_full_display_text_but_existing_export_limit_and_bound_remain(self):
        log=LiveCardLog();body='가'*(log.MAX_TEXT+20)
        log.observe({'presentation':self.card('long',body)},1.)
        self.assertEqual(log.entries()[0].body,body);self.assertEqual(len(log.rows()[0][2]),log.MAX_TEXT)
        self.assertNotIn(body,repr(log.entries()))
        for index in range(log.LIMIT+1):log.observe({'presentation':self.card(str(index),'합성 질문')},float(index))
        self.assertEqual(len(log.entries()),log.LIMIT)
        log.clear();log.observe({'presentation':self.card('long',body)},2.)
        self.assertEqual(len(log.entries()),1);self.assertEqual(log.entries()[0].number,1)


class QuestionStackQtTests(unittest.TestCase):
    setUpClass=classmethod(lambda cls:fixture.DictationQtTests.setUpClass.__func__(cls))
    setUp=fixture.DictationQtTests.setUp
    cleanup=fixture.DictationQtTests.cleanup
    choose=fixture.DictationQtTests.choose
    ready=fixture.DictationQtTests.ready
    start=fixture.DictationQtTests.start
    finish=fixture.DictationQtTests.finish

    def seed(self):
        self.start();self.http.plans.append(response(TEXT))
        self.source.feed(AudioSegment('stack-speech',0,b'\0\1'*1600))
        until(lambda:TEXT in self.w.basis_label.text(),self.app)

    def generate(self,text):
        until(lambda:self.w.generation_button.isEnabled(),self.app)
        rows=self.w.cards_log.entries();before=rows[-1].key if rows else None;body=dict(QUESTION,question=text)
        self.http.plans.append(completion(body));self.w.generation_button.click()
        until(lambda:self.w.cards_log.entries() and self.w.cards_log.entries()[-1].key!=before
            and text in self.w.cards_log.entries()[-1].body,self.app)
        return self.w.cards_log.entries()[-1]

    def human_click(self,button):
        QTest.mousePress(button,Qt.MouseButton.LeftButton)
        for _ in range(3):self.app.processEvents();self.w.refresh()
        self.assertTrue(button.isDown())
        QTest.mouseRelease(button,Qt.MouseButton.LeftButton);self.app.processEvents()

    def test_two_questions_stack_and_stay_during_next_generation(self):
        self.seed();first=self.generate('이전 질문인가요?');second=self.generate('다른 질문인가요?')
        stack=self.w.question_stack
        self.assertIn('2개',stack.count.text());self.assertIn(first.key,stack.panels)
        self.assertIn('이전 질문인가요?',stack.panels[first.key][2].toPlainText())
        self.assertIn('다른 질문인가요?',self.w.cards['presentation'][1].toPlainText())
        self.assertNotIn(second.key,stack.panels)
        self.http.block=True;self.http.release.clear();self.http.entered.clear()
        self.http.plans.append(completion(dict(QUESTION,question='추가 질문인가요?')))
        self.w.generation_button.click()
        try:
            self.assertTrue(self.http.entered.wait(1))
            for _ in range(3):self.w.refresh()
            self.assertEqual(len(self.w.cards_log.entries()),2)
            self.assertIn(first.key,stack.panels);self.assertIn('다른 질문인가요?',self.w.cards['presentation'][1].toPlainText())
        finally:self.http.release.set()
        until(lambda:len(self.w.cards_log.entries())==3,self.app)
        self.assertEqual(list(stack.panels),[first.key,second.key])
        self.assertIs(stack._history_layout.itemAt(0).widget(),stack.panels[second.key][0])
        directory=os.environ.get('LIVECUE_STACK_CAPTURE_DIR')
        if directory:
            folder=Path(directory);folder.mkdir(parents=True,exist_ok=True)
            for width,height in ((1240,840),(760,600)):
                self.w.resize(width,height);self.app.processEvents();self.w.refresh()
                self.w.grab().save(str(folder/f'stack-{width}x{height}.png'))
            self.w.resize(1240,840);self.app.processEvents()
            self.w.right_scroll.ensureWidgetVisible(stack.panels[second.key][0]);self.app.processEvents()
            self.w.grab().save(str(folder/'stack-history-1240x840.png'))

    def test_history_delete_survives_refresh_and_removes_it_from_saved_transcript(self):
        self.seed();first=self.generate('삭제할 질문인가요?');second=self.generate('보존할 질문인가요?')
        panel=self.w.question_stack.panels[first.key];body=panel[2];calls=len(self.http.calls)
        with patch.object(body,'clear',wraps=body.clear) as clear:
            self.human_click(panel[3]);clear.assert_called_once()
        self.assertEqual(len(self.http.calls),calls);self.assertNotIn(first.key,self.w.question_stack.panels)
        self.assertEqual([e.key for e in self.w.cards_log.entries()],[second.key])
        self.finish()
        self.assertIn(second.key,self.w.question_stack.panels)
        with TemporaryDirectory() as folder,patch('apps.windows.livecue_desktop.groq_window.QFileDialog.getExistingDirectory',return_value=folder):
            self.w.include_cards.setChecked(True);self.w.save_live_transcript.click()
            until(lambda:not self.w.live.read().saving,self.app)
            saved=next(Path(folder).iterdir()).read_text(encoding='utf-8')
        self.assertIn('보존할 질문인가요?',saved);self.assertNotIn('삭제할 질문인가요?',saved)

    def test_delete_latest_leaves_older_questions_and_new_generation_can_follow(self):
        self.seed();first=self.generate('남길 이전 질문인가요?');second=self.generate('지울 최신 질문인가요?')
        self.human_click(self.w.cards['presentation'][2])
        until(lambda:self.w._card_values.get('presentation') is None,self.app)
        for _ in range(3):self.w.refresh()
        self.assertEqual([e.key for e in self.w.cards_log.entries()],[first.key])
        self.assertIn(first.key,self.w.question_stack.panels);self.assertNotIn(second.key,self.w.question_stack.panels)
        until(lambda:not self.controller._dismiss_queue and self.controller._dismiss_active is None,self.app)
        self.generate('다시 생성한 질문인가요?')
        self.assertEqual(len(self.w.cards_log.entries()),2)

    def test_a_hold_does_not_append_or_erase_an_existing_question(self):
        self.seed();first=self.generate('남아 있을 질문인가요?');calls=len(self.http.calls)
        self.http.plans.append(completion(dict(question='',transcripts=[],references=[])))
        self.w.generation_button.click()
        until(lambda:len(self.http.calls)>calls and self.w._generation_ticket is None,self.app)
        self.assertEqual([e.key for e in self.w.cards_log.entries()],[first.key])
        self.assertIn('남아 있을 질문인가요?',self.w.cards['presentation'][1].toPlainText())

    def test_interview_cards_also_stack_and_do_not_show_presentation_cards(self):
        self.choose('interview');flow=self.controller._generation.service._interview
        question=flow.set_question('왜 이 방식을 선택했나요?');fact='합성 점검을 수행했습니다.'
        experience=flow.put_experience('stack-experience',fact,(RegisteredFact('action',STARSection.ACTION,0,len(fact)),))
        flow.confirm_experience(experience.experience_id,experience.revision,user_confirmed=True)
        flow.select_experiences(((experience.experience_id,experience.revision),),user_confirmed=True)
        flow.confirm_question(question.revision,user_confirmed=True)
        self.w.key_edit.setText(SYNTHETIC_KEY);self.w.key_save.click()
        until(lambda:self.w.start_button.isEnabled() and self.w._view.status.expected==self.access.session.snapshot(),self.app)
        self.w.start_button.click()
        until(lambda:self.source.status().state=='on',self.app)
        for count in (1,2):
            until(lambda:self.w.generation_button.isEnabled(),self.app)
            self.http.plans.append(completion({'fact_ids':['F1']}));self.w.generation_button.click()
            until(lambda:len(self.w.cards_log.entries())==count,self.app)
        entries=self.w.cards_log.entries();self.assertTrue(all(e.mode=='interview' for e in entries))
        self.assertIn(entries[0].key,self.w.question_stack.panels)
        self.assertIn(fact,self.w.question_stack.panels[entries[0].key][2].toPlainText())
        self.assertFalse(self.w.cards['presentation'][1].parentWidget().isVisible())
        self.human_click(self.w.question_stack.panels[entries[0].key][3])
        self.assertEqual(len(self.w.cards_log.entries()),1)

    def test_clear_all_during_request_does_not_cancel_or_hide_the_next_result(self):
        self.seed();self.generate('기존 질문인가요?')
        self.http.block=True;self.http.release.clear();self.http.entered.clear()
        self.http.plans.append(completion(dict(QUESTION,question='나중 결과인가요?')))
        self.w.generation_button.click()
        try:
            self.assertTrue(self.http.entered.wait(1));self.human_click(self.w.question_stack.clear_button)
            self.assertEqual(self.w.cards_log.entries(),());self.assertFalse(self.w._retained_cards)
            for _ in range(3):self.w.refresh()
            self.assertEqual(self.w.cards_log.entries(),())
        finally:self.http.release.set()
        until(lambda:len(self.w.cards_log.entries())==1,self.app)
        self.assertIn('나중 결과인가요?',self.w.cards_log.entries()[0].body)
        self.assertFalse(self.access.session.snapshot().paused)

    def test_stale_history_has_no_reference_action_and_close_clears_private_widgets(self):
        self.seed();first=self.generate('첫 질문인가요?');self.generate('다음 질문인가요?')
        self.http.plans.append(response('새로운 합성 발언입니다.'))
        self.source.feed(AudioSegment('stack-new-speech',1600,b'\0\1'*1600))
        panel=self.w.question_stack.panels[first.key]
        until(lambda:'이전 발언 기준' in panel[1].text(),self.app)
        self.assertEqual(len(panel[0].findChildren(type(panel[3]))),1)
        with patch.object(panel[2],'clear',wraps=panel[2].clear) as clear,\
                patch('apps.windows.livecue_desktop.groq_window.QMessageBox.question',return_value=fixture.QMessageBox.StandardButton.Yes):
            self.w.close();clear.assert_called_once()
            until(lambda:not self.w.isVisible(),self.app)
        self.assertEqual(self.w.cards_log.entries(),())
        self.assertFalse(self.w.question_stack.panels)

    def test_delete_press_keeps_its_original_identity_if_a_new_question_arrives(self):
        self.seed();first=self.generate('누를 때의 질문인가요?')
        self.http.block=True;self.http.release.clear();self.http.entered.clear()
        self.http.plans.append(completion(dict(QUESTION,question='새로 도착한 질문인가요?')))
        self.w.generation_button.click();button=self.w.cards['presentation'][2]
        try:
            self.assertTrue(self.http.entered.wait(1));QTest.mousePress(button,Qt.MouseButton.LeftButton)
            self.http.release.set()
            until(lambda:len(self.w.cards_log.entries())==2,self.app)
            self.assertTrue(button.isDown())
            QTest.mouseRelease(button,Qt.MouseButton.LeftButton);self.app.processEvents()
        finally:self.http.release.set()
        self.assertEqual(len(self.w.cards_log.entries()),1)
        self.assertNotEqual(self.w.cards_log.entries()[0].key,first.key)
        self.assertIn('새로 도착한 질문인가요?',self.w.cards['presentation'][1].toPlainText())

    def cache_recovery_after_delete(self,bulk):
        self.seed();self.generate('삭제했던 질문인가요?')
        if bulk:self.human_click(self.w.question_stack.clear_button)
        else:
            self.human_click(self.w.cards['presentation'][2])
            until(lambda:not self.controller._dismiss_queue and self.controller._dismiss_active is None,self.app)
        self.assertEqual(self.w.cards_log.entries(),());calls=len(self.http.calls)
        entered=Event();release=Event();execute=self.controller._commands.execute_next
        def held():
            entered.set()
            if not release.wait(2):raise AssertionError('synthetic cache release missing')
            return execute()
        with patch.object(self.controller._commands,'execute_next',side_effect=held):
            try:
                self.controller._wake.set();self.assertTrue(entered.wait(1))
                clock=self.controller._status._clock
                with patch.object(self.controller._status,'_clock',side_effect=lambda:clock()+10):
                    self.w.refresh();self.assertIsNone(self.w._view.status.expected)
                self.assertFalse(self.w._fault)
                release.set();self.w.refresh()
                self.assertNotIn('삭제했던 질문인가요?',self.w.cards['presentation'][1].toPlainText())
                self.assertNotIn('presentation',self.w._card_values)
                self.assertEqual(self.w.cards_log.entries(),());self.assertEqual(len(self.http.calls),calls)
            finally:release.set()
        self.generate('복구 후 새 질문인가요?')
        self.assertEqual(len(self.w.cards_log.entries()),1)

    def test_bulk_deleted_question_stays_deleted_after_status_cache_recovers(self):
        self.cache_recovery_after_delete(True)

    def test_latest_deleted_question_stays_deleted_after_status_cache_recovers(self):
        self.cache_recovery_after_delete(False)

    def pending_delete_press(self,latest):
        self.seed();first=self.generate('이전 질문인가요?');second=self.generate('최근 질문인가요?')
        self.w.resize(1240,1400);self.app.processEvents();self.w.refresh()
        entered=Event();release=Event();execute=self.controller._commands.execute_next
        def held():
            entered.set()
            if not release.wait(2):raise AssertionError('synthetic command release missing')
            return execute()
        with patch.object(self.controller._commands,'execute_next',side_effect=held):
            try:
                self.controller._wake.set();self.assertTrue(entered.wait(1))
                self.w.pause_button.click();self.assertTrue(self.w._pending)
                key=second.key if latest else first.key
                button=self.w.question_stack.panels[key][3]
                self.app.processEvents();self.w.refresh()
                self.w.right_scroll.ensureWidgetVisible(button);self.app.processEvents()
                self.assertTrue(button.isVisible());self.assertTrue(button.isEnabled())
                self.assertTrue(self.w.right_scroll.viewport().rect().contains(
                    button.mapTo(self.w.right_scroll.viewport(),button.rect().center())))
                clicks=[];button.clicked.connect(lambda:clicks.append(True))
                QTest.mousePress(button,Qt.MouseButton.LeftButton);self.assertTrue(button.isDown())
                release.set();until(lambda:not self.w._pending,self.app)
                self.assertTrue(isValid(button) and button.isDown())
                self.assertIs(self.w.question_stack.panels[key][3],button)
                QTest.mouseRelease(button,Qt.MouseButton.LeftButton);self.app.processEvents()
                self.assertEqual(len(clicks),1)
                self.assertEqual([e.key for e in self.w.cards_log.entries()],
                    [first.key] if latest else [second.key])
            finally:release.set()

    def test_latest_history_delete_press_survives_pending_control_ack(self):
        self.pending_delete_press(True)

    def test_older_history_delete_press_survives_pending_control_ack(self):
        self.pending_delete_press(False)

    def test_bounded_history_uses_plain_text_and_hides_the_other_mode(self):
        self.seed();self.w.cards_log.LIMIT=3
        for text in ('기존 질문인가요?','다른 질문인가요?','추가 질문인가요?','마지막 질문인가요?'):self.generate(text)
        self.w.refresh();self.assertEqual(len(self.w.cards_log.entries()),3)
        self.assertEqual(len(self.w.question_stack.panels),2)
        panel=next(iter(self.w.question_stack.panels.values()))
        self.assertTrue(panel[2].isReadOnly())
        self.assertEqual(panel[2].toPlainText(),self.w.cards_log.entries()[0].body)


if __name__=='__main__':unittest.main()
