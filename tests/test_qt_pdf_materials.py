"""Real offscreen PDF file buttons/worker/parser; only synthetic temp paths."""
import hashlib
from pathlib import Path
import tempfile
from threading import Event,current_thread
import unittest
from unittest.mock import patch
import test_qt_materials as fixtures
from pdf_synthetic import pdf,text
from backend.livecue.domain.materials import TextFormat
from backend.livecue.ingestion.pdf import parse_pdf


@unittest.skipUnless(fixtures.AVAILABLE,'Authorized Qt app environment')
class QtPdfMaterialTests(unittest.TestCase):
    setUpClass=classmethod(fixtures.QtMaterialTests.setUpClass.__func__)
    cleanup=fixtures.QtMaterialTests.cleanup
    until=fixtures.QtMaterialTests.until
    start=fixtures.QtMaterialTests.start
    settled=fixtures.QtMaterialTests.settled
    def setUp(self):
        fixtures.QtMaterialTests.setUp(self)
        self.work=(Path(__file__).resolve().parents[1]/'.work').resolve()
        self.temporary=tempfile.TemporaryDirectory(prefix='qt-pdf-file-',dir=self.work)
        self.folder=Path(self.temporary.name).resolve();self.addCleanup(self.release_files)
    def release_files(self):
        assert self.folder.parent==self.work and self.folder.name.startswith('qt-pdf-file-')
        self.temporary.cleanup()
    def file(self,name='synthetic.pdf',raw=None):
        p=self.folder/name;p.write_bytes(raw if raw is not None else pdf([text('synthetic first'),None,text('synthetic third')],compress=True));return p
    def import_file(self,d,path):
        with patch.object(fixtures.QFileDialog,'getOpenFileName',return_value=(str(path),'')):d.import_pdf_button.click()
        self.settled(d)
    def current(self,d):d.reload_button.click();d.list.setCurrentRow(0);return d._current
    def test_explicit_file_worker_owned_readonly_preview_and_real_page_omission(self):
        d=self.start();p=self.file();raw_hash=hashlib.sha256(p.read_bytes()).hexdigest();threads=[];owner=current_thread()
        def parse(*args):threads.append(current_thread());return parse_pdf(*args)
        with patch('backend.livecue.ingestion.pdf.parse_pdf',parse):self.import_file(d,p)
        source=self.current(d);self.assertEqual(source.format,TextFormat.PDF)
        self.assertEqual(source.title,p.name);self.assertTrue(d.body.isReadOnly());self.assertTrue(d.title.isReadOnly())
        self.assertFalse(d.save_button.isEnabled());self.assertTrue(d.replace_pdf_button.isEnabled())
        self.assertTrue(all(t is self.controller._thread and t is not owner for t in threads));self.assertTrue(threads)
        self.assertIn('총 3페이지',d.source_details.toPlainText());self.assertIn('미추출 페이지: 2',d.source_details.toPlainText())
        self.assertIn('페이지 3',d.source_details.toPlainText());self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(),raw_hash)
        self.assertEqual(self.fx.provider.calls,0)
    def test_cancelled_picker_wrong_suffix_and_disabled_replace_do_nothing(self):
        d=self.start()
        for path in ('',str(self.folder/'synthetic.exe')):
            with patch.object(fixtures.QFileDialog,'getOpenFileName',return_value=(path,'')):d.import_pdf_button.click()
        with patch.object(fixtures.QFileDialog,'getOpenFileName',side_effect=AssertionError):d._replace_pdf()
        self.assertFalse(self.controller.read().materials.items);self.assertIsNone(d._pending)
    def test_replace_same_id_new_revision_removes_old_selection(self):
        from PySide6.QtCore import Qt
        d=self.start();self.import_file(d,self.file());old=self.current(d)
        d.list.item(0).setCheckState(Qt.CheckState.Checked);d.select_button.click();self.settled(d);self.current(d)
        replacement=self.file('replacement.PDF',pdf([text('synthetic replacement')]))
        with patch.object(fixtures.QFileDialog,'getOpenFileName',return_value=(str(replacement),'')):d.replace_pdf_button.click()
        self.settled(d);new=self.current(d)
        self.assertEqual(new.document_id,old.document_id);self.assertGreater(new.revision,old.revision)
        self.assertIn('replacement',d.body.toPlainText());self.assertEqual(self.controller.read().materials.selection,())
    def test_generic_save_cannot_turn_pdf_into_direct_text(self):
        d=self.start();self.import_file(d,self.file());old=self.current(d);d._save()
        self.assertIn('읽기 전용',d.message.text());self.assertIsNone(d._pending)
        self.assertEqual(self.controller.read().materials.items[0].source,old)
    def test_safe_empty_encrypted_and_invalid_errors_preserve_previous_pdf(self):
        d=self.start();self.import_file(d,self.file());old=self.current(d)
        for name,raw,message in [('empty.pdf',pdf([None]),'OCR'),('encrypted.pdf',pdf([text('synthetic')],encrypted=True),'암호화'),('invalid.pdf',b'not-pdf','읽지 못했습니다')]:
            with patch.object(fixtures.QFileDialog,'getOpenFileName',return_value=(str(self.file(name,raw)),'')):d.replace_pdf_button.click()
            self.settled(d);self.assertIn(message,d.message.text());self.assertNotIn(str(self.folder),d.message.text())
            self.assertEqual(self.controller.read().materials.items[0].source.revision,old.revision);self.current(d)
    def test_delete_current_pdf_removes_registered_source(self):
        d=self.start();self.import_file(d,self.file());self.current(d);d.delete_button.click();self.settled(d)
        self.assertEqual(self.controller.read().materials.items,())
    def test_pdf_instruction_text_is_inert_plain_text_without_implicit_generation(self):
        d=self.start();raw=pdf([text('<script>synthetic upload instruction</script> https://synthetic.invalid/upload')])
        self.import_file(d,self.file(raw=raw));self.current(d)
        self.assertIn('<script>',d.body.toPlainText());self.assertTrue(d.body.isReadOnly())
        self.assertEqual(self.fx.provider.calls,0);self.assertEqual(self.controller.read().materials.selection,())
    def test_close_while_parser_waits_cancels_without_late_registration(self):
        d=self.start();entered=Event();release=Event()
        def blocked(*args):
            entered.set()
            if not release.wait(2):raise AssertionError('Synthetic release missing')
            return parse_pdf(*args)
        with patch('backend.livecue.ingestion.pdf.parse_pdf',blocked),patch.object(fixtures.QFileDialog,'getOpenFileName',return_value=(str(self.file()),'')):
            d.import_pdf_button.click()
            try:self.assertTrue(entered.wait(1));d.close()
            finally:release.set()
            self.until(lambda:self.controller.read().materials)
        self.assertEqual(self.controller.read().materials.items,());self.assertFalse(d.body.toPlainText());self.assertFalse(d.source_details.toPlainText())
    def test_stop_while_parser_waits_clears_dialog_and_source_publication(self):
        d=self.start();entered=Event();release=Event();old=self.fx.flow._library
        def blocked(*args):
            entered.set()
            if not release.wait(2):raise AssertionError('Synthetic release missing')
            return parse_pdf(*args)
        with patch('backend.livecue.ingestion.pdf.parse_pdf',blocked),patch.object(fixtures.QFileDialog,'getOpenFileName',return_value=(str(self.file()),'')):
            d.import_pdf_button.click()
            try:self.assertTrue(entered.wait(1));self.window.stop_button.click()
            finally:release.set()
            self.until(lambda:d._closed)
        self.assertFalse(old._documents);self.assertFalse(d.body.toPlainText());self.assertIsNone(d._baseline)
