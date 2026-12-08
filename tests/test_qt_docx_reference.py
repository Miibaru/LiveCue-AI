"""Real cached Qt question card with synthetic DOCX paragraph/heading provenance."""
import unittest
import test_qt_materials as fixtures
from test_docx_reference_cards import install_docx,docx_bytes


@unittest.skipUnless(fixtures.AVAILABLE,'Dedicated Qt app environment required')
class QtDocxReferenceTests(unittest.TestCase):
    setUpClass=classmethod(fixtures.QtMaterialTests.setUpClass.__func__)
    setUp=fixtures.QtMaterialTests.setUp
    cleanup=fixtures.QtMaterialTests.cleanup
    until=fixtures.QtMaterialTests.until
    settled=fixtures.QtMaterialTests.settled
    def show_card(self):
        self.fx.seed();source=install_docx(self.fx.flow,self.fx.session,self.fx.token(),docx_bytes())
        self.assertEqual(self.fx.flow.run(self.fx.ticket(),self.fx.token()).status,'completed');self.calls=self.fx.provider.calls
        self.window.start_button.click();self.until(lambda:self.window.cards['presentation'][2].isEnabled())
        return source
    def test_actual_card_widget_displays_exact_table_paragraph_and_omission_notice(self):
        source=self.show_card();body=self.window.cards['presentation'][1].toPlainText()
        self.assertIn('DOCX 원문 문단/표',body);self.assertIn('본문 › 문단 1',body)
        self.assertIn('본문 › 표 1 › 행 1 › 셀 1 › 문단 1',body);self.assertIn('생략',body)
        self.assertIn(source.text,body);self.assertNotIn('1~2행',body)
    def test_actual_material_delete_hides_docx_card_without_new_generation(self):
        self.show_card();self.window.materials_button.click();dialog=self.window._material_dialog
        dialog.list.setCurrentRow(0);dialog.delete_button.click();self.settled(dialog)
        self.until(lambda:not self.window.cards['presentation'][2].isEnabled())
        self.assertNotIn('DOCX 원문 문단/표',self.window.cards['presentation'][1].toPlainText())

if __name__=='__main__':unittest.main()
