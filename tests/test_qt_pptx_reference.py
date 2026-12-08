"""Real offscreen PPTX cards and current bounded reference previews."""
import unittest
import test_qt_materials as fixtures
import test_qt_reference_lookup as lookup_fixtures
from test_pptx_reference_cards import install_pptx,use_all_references


@unittest.skipUnless(fixtures.AVAILABLE,'Dedicated Qt environment required')
class QtPptxReferenceTests(unittest.TestCase):
    setUpClass=classmethod(fixtures.QtMaterialTests.setUpClass.__func__)
    setUp=fixtures.QtMaterialTests.setUp
    cleanup=fixtures.QtMaterialTests.cleanup
    until=fixtures.QtMaterialTests.until
    settled=fixtures.QtMaterialTests.settled
    open_reference=lookup_fixtures.QtReferenceLookupTests.open_reference
    def show_card(self,emoji=False):
        self.fx.seed();self.sources=install_pptx(self.fx.flow,self.fx.session,self.fx.token());use_all_references(self.fx.provider)
        if emoji:
            self.fx.flow.select_materials(((self.sources[0].document_id,self.sources[0].revision),),user_confirmed=True)
            self.fx.provider.mutate=lambda body:body['reference_evidence'][0].update(quote='😀')
        self.assertEqual(self.fx.flow.run(self.fx.ticket(),self.fx.token()).status,'completed');self.calls=self.fx.provider.calls
        self.window.start_button.click();self.until(lambda:self.window.cards['presentation'][2].isEnabled())
    def test_actual_card_shows_both_notes_and_table_provenance(self):
        self.show_card();text=self.window.cards['presentation'][1].toPlainText()
        self.assertIn('PPTX 원문 위치',text);self.assertIn('발표자 노트',text);self.assertIn('표 1행 1셀',text)
        self.assertIn('숨김 포함',text);self.assertEqual(self.window.reference_choices.count(),2)
        choices=[self.window.reference_choices.itemText(i) for i in range(2)]
        self.assertTrue(any('발표자 노트' in c for c in choices));self.assertTrue(any('본문' in c for c in choices))
    def test_each_explicit_choice_opens_its_own_stream_metadata(self):
        self.show_card()
        for index in range(2):
            self.window.reference_choices.setCurrentIndex(index);d=self.open_reference();p=d._publication.preview
            self.assertIn('PPTX 원문 위치',d.locations.toPlainText())
            self.assertIn('발표자 노트' if p.pptx_origin.stream=='notes' else '본문',d.locations.toPlainText())
            self.assertEqual(d.body.textCursor().selectedText().replace('\u2029','\n'),p.quote)
            d.close();self.window.refresh()
    def test_nonbmp_quote_highlight_uses_utf16_cursor_positions(self):
        self.show_card(emoji=True);d=self.open_reference()
        self.assertEqual(d.body.textCursor().selectedText(),'😀');self.assertEqual(d._publication.preview.pptx_origin.locations[0].paragraph_end-d._publication.preview.pptx_origin.locations[0].paragraph_start,1)
    def test_asset_delete_immediately_clears_card_and_current_preview(self):
        self.show_card();d=self.open_reference();self.window.materials_button.click();editor=self.window._material_dialog
        row=next(i for i,item in enumerate(editor._baseline.items) if item.source.pptx_origin is not None)
        editor.list.setCurrentRow(row);editor.delete_button.click();self.settled(editor);self.until(lambda:d._closed)
        self.assertFalse(d.body.toPlainText());self.assertFalse(self.window.reference_button.isEnabled())

