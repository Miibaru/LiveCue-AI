"""Real offscreen reference query/worker/dialog; no user files or providers."""
from threading import Event,current_thread
from dataclasses import replace
import unittest
from unittest.mock import patch
import test_qt_docx_reference as fixtures
from backend.livecue.application.material_reference import MaterialReferenceQuery


@unittest.skipUnless(fixtures.fixtures.AVAILABLE,'Dedicated Qt environment required')
class QtReferenceLookupTests(unittest.TestCase):
    setUpClass=classmethod(fixtures.QtDocxReferenceTests.setUpClass.__func__)
    setUp=fixtures.QtDocxReferenceTests.setUp
    cleanup=fixtures.QtDocxReferenceTests.cleanup
    until=fixtures.QtDocxReferenceTests.until
    settled=fixtures.QtDocxReferenceTests.settled
    show_card=fixtures.QtDocxReferenceTests.show_card
    def open_reference(self):
        self.until(lambda:self.window.reference_button.isEnabled());self.window.reference_button.click()
        return self.until(lambda:self.window._reference_dialog if self.window._reference_dialog is not None and not self.window._reference_dialog._closed else None)
    def test_button_runs_lookup_on_worker_and_highlights_unicode_quote(self):
        self.fx.provider.mutate=lambda body:body['reference_evidence'][0].update(quote='😀')
        self.show_card();threads=[];lookup=self.editor.lookup_reference
        def checked(*args,**kwargs):threads.append(current_thread());return lookup(*args,**kwargs)
        before=self.fx.session.snapshot()
        with patch.object(self.editor,'lookup_reference',side_effect=checked):dialog=self.open_reference()
        self.assertTrue(threads);self.assertTrue(all(t is self.controller._thread for t in threads))
        self.assertIn('Synthetic DOCX',dialog.heading.text());self.assertTrue(dialog.body.isReadOnly())
        self.assertEqual(dialog.body.textCursor().selectedText(),'😀');self.assertIn('문단 1',dialog.locations.toPlainText())
        self.assertEqual(self.fx.session.snapshot(),before)
    def test_second_explicit_lookup_can_replace_previous_dialog(self):
        self.show_card();old=self.open_reference();new=self.open_reference()
        self.assertIsNot(old,new);self.assertTrue(old._closed);self.assertTrue(new.body.toPlainText())
    def test_second_lookup_survives_card_republication_during_gui_read(self):
        self.show_card();old=self.open_reference();channel=self.controller._reviews[0]
        self.until(lambda:self.window.reference_button.isEnabled())
        entered=Event();allow_publish=Event();published=Event();release=Event();reasons=[]
        publish=channel.publish_review;now=channel._now;read=channel.read
        def held_publish(*args,**kwargs):
            entered.set()
            if not allow_publish.wait(2):raise AssertionError('Synthetic publication release missing')
            result=publish(*args,**kwargs);published.set()
            if not release.wait(2):raise AssertionError('Synthetic worker release missing')
            return result
        def interleaved_now():
            if current_thread() is not self.controller._thread and not published.is_set():
                allow_publish.set()
                self.assertTrue(published.wait(1))
            return now()
        def observed_read():
            value=read();reasons.append(value.reason);return value
        with patch.object(channel,'publish_review',side_effect=held_publish), \
                patch.object(channel,'_now',side_effect=interleaved_now), \
                patch.object(channel,'read',side_effect=observed_read):
            try:
                self.controller._wake.set();self.assertTrue(entered.wait(1))
                self.window.reference_button.click()
                self.assertIn('cache_changed',reasons)
                self.assertIsNotNone(self.window._reference_ticket)
                self.assertTrue(old._closed)
                self.assertIsNone(self.window._reference_dialog)
            finally:allow_publish.set();release.set()
            new=self.until(lambda:self.window._reference_dialog if self.window._reference_dialog is not None
                and not self.window._reference_dialog._closed else None)
        self.assertIsNot(old,new);self.assertTrue(new.body.toPlainText());self.assertFalse(self.window._fault)
    def test_expired_card_still_cancels_pending_lookup_without_showing_a_preview(self):
        self.show_card();entered=Event();release=Event();lookup=self.editor.lookup_reference
        channel=self.controller._reviews[0]
        def fresh_card():
            value=channel.read()
            return value if value.fresh and self.window.reference_button.isEnabled() else None
        # Reproduce a miss in refresh followed by a fresh direct predicate read.
        # The explicit until loop drives refresh; stop the unrelated Qt timer so
        # it cannot consume the one-shot miss before that loop's refresh.
        self.window._timer.stop();sample=self.window._view.review_cards[0]
        read=channel.read;missed=[]
        def one_miss():
            if not missed:
                missed.append(True)
                return replace(sample,fresh=False,card=None,reason='cache_changed')
            return read()
        with patch.object(channel,'read',side_effect=one_miss):
            current=self.until(fresh_card)
        self.assertEqual(missed,[True])
        def blocked(*args,**kwargs):
            entered.set()
            if not release.wait(2):raise AssertionError('Synthetic lookup release missing')
            return lookup(*args,**kwargs)
        with patch.object(self.editor,'lookup_reference',side_effect=blocked):
            try:
                self.window.reference_button.click();self.assertTrue(entered.wait(1))
                with patch.object(channel,'read',return_value=replace(current,fresh=False,card=None,reason='expired')):
                    self.window.refresh()
                self.assertIsNone(self.window._reference_ticket)
                self.assertIsNone(self.window._reference_dialog)
            finally:release.set()
            self.until(lambda:not self.controller._materials.busy)
        self.window.refresh();self.assertIsNone(self.controller.read().material_reference)
        self.assertIsNone(self.window._reference_dialog)
    def test_close_clears_private_widgets_and_does_not_reopen_from_cache(self):
        self.show_card();dialog=self.open_reference();dialog.close()
        self.window.refresh();self.assertTrue(dialog._closed);self.assertIsNone(dialog._publication)
        self.assertFalse(dialog.body.toPlainText());self.assertFalse(dialog.heading.text());self.assertFalse(dialog.locations.toPlainText())
        self.assertIsNone(self.controller.read().material_reference)
    def test_material_edit_immediately_hides_and_clears_existing_preview(self):
        self.show_card();dialog=self.open_reference();self.window.materials_button.click();editor=self.window._material_dialog
        editor.list.setCurrentRow(0);editor.delete_button.click();self.settled(editor)
        self.until(lambda:dialog._closed);self.assertFalse(dialog.body.toPlainText());self.assertIsNone(self.controller.read().material_reference)
    def test_pause_and_stop_close_reference_preview(self):
        self.show_card();dialog=self.open_reference();self.window.pause_button.click();self.window.refresh()
        self.assertTrue(dialog._closed);self.assertFalse(self.window.reference_button.isEnabled());self.assertIsNone(self.controller.read().material_reference)
    def test_stop_during_lookup_discards_without_showing_dialog(self):
        self.show_card();entered=Event();release=Event();lookup=self.editor.lookup_reference
        def blocked(*args,**kwargs):
            entered.set()
            if not release.wait(2):raise AssertionError('Synthetic release missing')
            return lookup(*args,**kwargs)
        with patch.object(self.editor,'lookup_reference',side_effect=blocked):
            self.window.reference_button.click()
            try:self.assertTrue(entered.wait(1));self.window.stop_button.click()
            finally:release.set()
            self.until(lambda:self.controller.read().session_closed_observed)
        self.assertIsNone(self.controller.read().material_reference)
        self.assertTrue(self.window._reference_dialog is None or self.window._reference_dialog._closed)
    def test_explicit_title_is_visible_and_no_lookup_without_button(self):
        self.show_card();body=self.window.cards['presentation'][1].toPlainText()
        self.assertIn('Synthetic DOCX · DOCX',body);self.assertEqual(self.window.reference_choices.currentText(),'1. Synthetic DOCX')
        self.assertIsNone(self.controller.read().material_reference);self.assertIsNone(self.window._reference_dialog)

    def test_second_reference_choice_is_kept_and_opens_corresponding_source(self):
        from backend.livecue.domain.materials import TextFormat
        self.fx.seed();first=self.fx.flow._library.get('doc-1')
        second=self.fx.flow.put_material('other-doc',TextFormat.DIRECT,'합성 배터리 독립 검증 조건입니다.',title='두번째 자료')
        self.fx.flow.select_materials(((first.document_id,first.revision),(second.document_id,second.revision)),user_confirmed=True)
        def both(body):
            refs=[s for s in self.fx.provider.payloads[-1]['sources'] if s['kind']=='reference']
            body['reference_evidence']=[{k:s[k] for k in ('source_id','revision','locator')}|{'quote':s['text']} for s in refs]
        self.fx.provider.mutate=both
        self.assertEqual(self.fx.flow.run(self.fx.ticket(),self.fx.token()).status,'completed');self.calls=self.fx.provider.calls
        self.window.start_button.click();self.until(lambda:self.window.reference_choices.count()==2)
        self.window.reference_choices.setCurrentIndex(1);self.window.refresh();self.assertEqual(self.window.reference_choices.currentIndex(),1)
        dialog=self.open_reference();expected=self.fx.flow.drafts()[-1].reference_spans[1][1]
        self.assertEqual(dialog._publication.preview.document_id,expected.document_id)
        self.assertEqual(dialog.body.textCursor().selectedText(),expected.quote)

if __name__=='__main__':unittest.main()
