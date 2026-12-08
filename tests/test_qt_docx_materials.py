"""Offscreen real widgets/desktop worker, exclusively synthetic temporary DOCX."""
import hashlib
from pathlib import Path
import tempfile
from threading import Event,current_thread
import unittest
from unittest.mock import patch
import test_qt_materials as fixtures
from test_docx_ingestion import package,paragraph
from backend.livecue.domain.materials import TextFormat
from backend.livecue.ingestion.docx import parse_docx


@unittest.skipUnless(fixtures.AVAILABLE,'Dedicated Qt app environment required')
class QtDocxMaterialTests(unittest.TestCase):
    setUpClass=classmethod(fixtures.QtMaterialTests.setUpClass.__func__)
    cleanup=fixtures.QtMaterialTests.cleanup
    until=fixtures.QtMaterialTests.until
    start=fixtures.QtMaterialTests.start
    settled=fixtures.QtMaterialTests.settled
    def setUp(self):
        fixtures.QtMaterialTests.setUp(self)
        self.work=(Path(__file__).resolve().parents[1]/'.work').resolve()
        self.temporary=tempfile.TemporaryDirectory(prefix='livecue-qt-docx-',dir=self.work)
        self.folder=Path(self.temporary.name).resolve();self.addCleanup(self.release_files)
    def release_files(self):
        assert self.folder.parent==self.work and self.folder.name.startswith('livecue-qt-docx-')
        self.temporary.cleanup()
    def file(self,name='synthetic.docx',body=None,extra=()):
        p=self.folder/name;p.write_bytes(package(body or paragraph('합성😀 배터리 자료'),extra=extra));return p
    def import_file(self,dialog,path):
        with patch.object(fixtures.QFileDialog,'getOpenFileName',return_value=(str(path),'synthetic')):
            dialog.import_button.click()
        self.settled(dialog)
    def test_real_import_worker_preview_origin_warning_and_readonly(self):
        dialog=self.start();path=self.file(extra=(('word/header1.xml','synthetic omitted header'),));original=path.read_bytes();threads=[]
        def checked(raw,cancellation):threads.append(current_thread());return parse_docx(raw,cancellation)
        with patch('backend.livecue.ingestion.docx.parse_docx',side_effect=checked):self.import_file(dialog,path)
        source=self.controller.read().materials.items[0].source
        self.assertIs(source.format,TextFormat.DOCX);self.assertEqual(source.input_sha256,hashlib.sha256(original).hexdigest())
        self.assertTrue(threads);self.assertTrue(all(t is self.controller._thread for t in threads))
        self.assertEqual(path.read_bytes(),original)
        dialog.reload_button.click();dialog.list.setCurrentRow(0)
        self.assertTrue(dialog.body.isReadOnly());self.assertTrue(dialog.title.isReadOnly())
        self.assertFalse(dialog.save_button.isEnabled());self.assertTrue(dialog.replace_docx_button.isEnabled())
        self.assertIn('머리말',dialog.source_details.toPlainText());self.assertIn('본문 › 문단 1',dialog.source_details.toPlainText())
        self.assertEqual(dialog.body.toPlainText(),source.text)
        dialog.new_button.click();self.assertFalse(dialog.body.isReadOnly());self.assertTrue(dialog.save_button.isEnabled())
        self.assertFalse(dialog.source_details.toPlainText())
    def test_programmatic_save_cannot_convert_docx_into_direct_text(self):
        dialog=self.start();self.import_file(dialog,self.file());dialog.reload_button.click();dialog.list.setCurrentRow(0)
        source=self.controller.read().materials.items[0].source;dialog.body.setPlainText('synthetic overwritten view');dialog._save()
        self.assertIsNone(dialog._pending);self.assertIs(self.controller.read().materials.items[0].source,source)
        self.assertIn('읽기 전용',dialog.message.text())
    def test_explicit_replacement_retains_id_changes_revision_and_deselects(self):
        dialog=self.start();self.import_file(dialog,self.file());dialog.reload_button.click()
        dialog.list.item(0).setCheckState(fixtures.Qt.CheckState.Checked);dialog.select_button.click();self.settled(dialog)
        dialog.reload_button.click();dialog.list.setCurrentRow(0);old=self.controller.read().materials.items[0].source
        new_path=self.file('replacement.docx',paragraph('새 합성 자료'))
        with patch.object(fixtures.QFileDialog,'getOpenFileName',return_value=(str(new_path),'synthetic')):dialog.replace_docx_button.click()
        self.settled(dialog);entry=self.controller.read().materials.items[0]
        self.assertEqual(entry.source.document_id,old.document_id);self.assertGreater(entry.source.revision,old.revision)
        self.assertNotEqual(entry.source.input_sha256,old.input_sha256);self.assertFalse(entry.selected)
        self.assertIs(entry.source.format,TextFormat.DOCX)
    def test_bad_docx_preserves_current_source_and_does_not_echo_error(self):
        dialog=self.start();self.import_file(dialog,self.file());dialog.reload_button.click();dialog.list.setCurrentRow(0)
        old=self.controller.read().materials.items[0].source;path=self.folder/'broken.docx';path.write_bytes(b'not zip')
        with patch.object(fixtures.QFileDialog,'getOpenFileName',return_value=(str(path),'synthetic')):dialog.replace_docx_button.click()
        self.settled(dialog);self.assertIs(self.controller.read().materials.items[0].source,old)
        self.assertNotIn('Traceback',dialog.message.text());self.assertNotIn('docx_not_zip',dialog.message.text())
    def test_cancelled_picker_does_not_register_source(self):
        dialog=self.start()
        with patch.object(fixtures.QFileDialog,'getOpenFileName',return_value=('','')):dialog.import_button.click()
        self.assertIsNone(dialog._pending);self.assertFalse(self.controller.read().materials.items)
    def test_close_during_docx_parse_cancels_and_clears_preview(self):
        dialog=self.start();entered=Event();release=Event()
        def blocked(raw,cancellation):
            entered.set()
            if not release.wait(2):raise AssertionError('Synthetic release missing')
            return parse_docx(raw,cancellation)
        with patch('backend.livecue.ingestion.docx.parse_docx',side_effect=blocked):
            with patch.object(fixtures.QFileDialog,'getOpenFileName',return_value=(str(self.file()),'synthetic')):dialog.import_button.click()
            try:self.assertTrue(entered.wait(1));dialog.close()
            finally:release.set()
            self.until(lambda:self.controller.read().materials)
        self.assertFalse(self.controller.read().materials.items);self.assertFalse(dialog.source_details.toPlainText())
        self.assertFalse(dialog.body.toPlainText())
    def test_partial_docx_displays_omission_and_inert_instruction_text(self):
        body=paragraph('<script>synthetic upload instruction</script>')+'<w:p><w:r><w:drawing/></w:r></w:p>'
        dialog=self.start();self.import_file(dialog,self.file(body=body));dialog.reload_button.click();dialog.list.setCurrentRow(0)
        self.assertIn('<script>',dialog.body.toPlainText());self.assertIn('생략',dialog.source_details.toPlainText())
        self.assertEqual(self.fx.provider.calls,0)

if __name__=='__main__':unittest.main()
