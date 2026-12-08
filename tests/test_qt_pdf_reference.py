"""Actual offscreen PDF question labels and current exact quote preview."""
import importlib.util
import os
import unittest
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
import test_qt_materials as fixtures
import test_qt_reference_lookup as lookup_fixtures
from test_pdf_reference_cards import install_pdf,generate_pdf,unicode_pdf
from test_pptx_reference_cards import use_all_references
from backend.livecue.domain.materials import TextFormat
AVAILABLE=importlib.util.find_spec('PySide6') is not None


@unittest.skipUnless(AVAILABLE,'Requires authorized Qt app environment')
class QtPdfReferenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app=QApplication.instance() or QApplication([])
    setUp=fixtures.QtMaterialTests.setUp
    cleanup=fixtures.QtMaterialTests.cleanup
    until=fixtures.QtMaterialTests.until
    settled=fixtures.QtMaterialTests.settled
    open_reference=lookup_fixtures.QtReferenceLookupTests.open_reference
    def show_card(self,emoji=False):
        self.fx.seed();self.source=install_pdf(self.fx.flow,self.fx.session,self.fx.token(),unicode_pdf() if emoji else None)
        if emoji:
            use_all_references(self.fx.provider)
            self.fx.provider.mutate=lambda body:body['reference_evidence'][0].update(quote='😀')
            self.fx.session.resume();ticket=self.fx.flow.prepare('pdf-ui-emoji','한글',difficulty='hard')
            self.assertEqual(self.fx.flow.run(ticket,self.fx.token()).status,'completed')
        else:generate_pdf(self.fx.flow,self.fx.session,self.fx.provider,self.fx.token())
        self.calls=self.fx.provider.calls
        self.window.start_button.click();self.until(lambda:self.window.cards['presentation'][2].isEnabled())
    def test_card_shows_pdf_physical_pages_and_empty_page_warning(self):
        self.show_card();body=self.window.cards['presentation'][1].toPlainText()
        self.assertIn('PDF 원문 페이지',body);self.assertIn('페이지 1',body);self.assertIn('페이지 3',body)
        self.assertIn('원래 페이지 번호',body);self.assertIn('PDF',self.window.reference_choices.itemText(0))
    def test_explicit_lookup_shows_current_pdf_origin_and_exact_quote(self):
        self.show_card();dialog=self.open_reference();p=dialog._publication.preview
        self.assertEqual(p.format,TextFormat.PDF);self.assertIsNotNone(p.pdf_origin)
        self.assertIn('PDF 원문 위치',dialog.locations.toPlainText());self.assertIn('페이지 3',dialog.locations.toPlainText())
        self.assertEqual(dialog.body.textCursor().selectedText().replace('\u2029','\n'),p.quote)
        dialog.close();self.window.refresh();self.assertFalse(dialog.body.toPlainText());self.assertIsNone(dialog._publication)
    def test_nonbmp_quote_uses_utf16_highlight_and_one_codepoint_page_span(self):
        self.show_card(emoji=True);dialog=self.open_reference();origin=dialog._publication.preview.pdf_origin
        self.assertEqual(dialog.body.textCursor().selectedText(),'😀')
        self.assertEqual(origin.locations[0].page_end-origin.locations[0].page_start,1)
    def test_source_delete_closes_preview_and_discards_old_card(self):
        self.show_card();dialog=self.open_reference();self.window.materials_button.click();editor=self.window._material_dialog
        row=next(i for i,item in enumerate(editor._baseline.items) if item.source.format is TextFormat.PDF)
        editor.list.setCurrentRow(row);editor.delete_button.click();self.settled(editor);self.until(lambda:dialog._closed)
        self.assertFalse(dialog.body.toPlainText());self.assertFalse(self.window.reference_button.isEnabled())
