"""Actual offscreen widgets/worker, exclusively synthetic temporary PPTX."""
from pathlib import Path
import tempfile
from threading import Event,current_thread
import unittest
from unittest.mock import patch

import test_qt_materials as fixtures
from test_pptx_ingestion import package,shape,table
from backend.livecue.domain.materials import TextFormat
from backend.livecue.ingestion.pptx import parse_pptx


@unittest.skipUnless(fixtures.AVAILABLE,'Dedicated Qt app environment required')
class QtPptxMaterialTests(unittest.TestCase):
    setUpClass=classmethod(fixtures.QtMaterialTests.setUpClass.__func__)
    cleanup=fixtures.QtMaterialTests.cleanup
    until=fixtures.QtMaterialTests.until
    start=fixtures.QtMaterialTests.start
    settled=fixtures.QtMaterialTests.settled
    def setUp(self):
        fixtures.QtMaterialTests.setUp(self)
        self.work=(Path(__file__).resolve().parents[1]/'.work').resolve()
        self.temporary=tempfile.TemporaryDirectory(prefix='livecue-qt-pptx-',dir=self.work)
        self.folder=Path(self.temporary.name).resolve();self.addCleanup(self.release_files)
    def release_files(self):
        assert self.folder.parent==self.work and self.folder.name.startswith('livecue-qt-pptx-')
        self.temporary.cleanup()
    def file(self,name='synthetic.pptx',*,body=None,notes=True):
        p=self.folder/name
        p.write_bytes(package([body if body is not None else shape(2,'합성😀 본문 배터리')+table(4,[['합성 셀']])],
            notes={0:shape(3,'합성 노트 충전 조건',placeholder='body')+shape(7,'omitted number',placeholder='sldNum')} if notes else {},hidden=(0,)))
        return p
    def choose(self,button,path):
        with patch.object(fixtures.QFileDialog,'getOpenFileName',return_value=(str(path),'synthetic')):button.click()
    def import_file(self,dialog,path,*,notes=False,slide=True):
        dialog.pptx_slide.setChecked(slide);dialog.pptx_notes.setChecked(notes)
        self.choose(dialog.import_pptx_button,path);self.settled(dialog)
    def load(self,dialog,row=0):dialog.reload_button.click();dialog.list.setCurrentRow(row)
    def test_default_body_only_registration_and_unselected_note_disclosure(self):
        d=self.start();self.assertTrue(d.pptx_slide.isChecked());self.assertFalse(d.pptx_notes.isChecked())
        self.import_file(d,self.file());view=self.controller.read().materials
        self.assertEqual(len(view.items),1);self.assertIs(view.items[0].source.format,TextFormat.PPTX)
        self.assertEqual(view.pptx_assets[0].omitted_streams,('notes',));self.assertEqual(view.selection,())
        self.load(d);self.assertIn('본문',d.list.item(0).text());self.assertIn('등록하지 않은 내용: 발표자 노트',d.source_details.toPlainText())
        self.assertNotIn('합성 노트',d.body.toPlainText());self.assertTrue(d.body.isReadOnly());self.assertTrue(d.title.isReadOnly())
        self.assertFalse(d.save_button.isEnabled());self.assertTrue(d.replace_pptx_button.isEnabled())
    def test_both_streams_single_worker_read_parse_and_preview_locations(self):
        d=self.start();p=self.file();raw=p.read_bytes();threads=[];reads=[];original=Path.open
        def parsed(*a,**kw):threads.append(current_thread());return parse_pptx(*a,**kw)
        def opened(path,*a,**kw):
            if path==p:reads.append(current_thread())
            return original(path,*a,**kw)
        with patch('backend.livecue.ingestion.pptx.parse_pptx',side_effect=parsed),patch.object(Path,'open',opened):
            self.import_file(d,p,notes=True)
        self.assertEqual(threads,[self.controller._thread]);self.assertEqual(reads,[self.controller._thread])
        self.assertEqual(p.read_bytes(),raw);self.assertEqual(len(self.controller.read().materials.items),2)
        self.load(d,0);text=d.source_details.toPlainText();self.assertIn('슬라이드 1',text);self.assertIn('표 1행 1셀',text)
        self.assertIn('숨긴 슬라이드',text);self.assertIn('/a:tc[1]',text)
        d.list.setCurrentRow(1);self.assertIn('발표자 노트',d.list.item(1).text());self.assertIn('합성 노트',d.body.toPlainText())
        self.assertIn('notesSlide1.xml',d.source_details.toPlainText());self.assertIn('생략',d.source_details.toPlainText())
        self.assertNotIn('omitted number',d.body.toPlainText())
    def test_empty_body_notes_only_and_missing_notes_reported(self):
        d=self.start();self.import_file(d,self.file(body=''),notes=True,slide=False);self.load(d)
        self.assertIn('추출 가능한 본문이 없습니다.',d.source_details.toPlainText())
        d.new_button.click();self.import_file(d,self.file('no-notes.pptx',notes=False));self.load(d,1)
        self.assertIn('추출 가능한 발표자 노트가 없습니다.',d.source_details.toPlainText())
    def test_no_stream_selected_does_not_open_picker(self):
        d=self.start();d.pptx_slide.setChecked(False);d.pptx_notes.setChecked(False)
        with patch.object(fixtures.QFileDialog,'getOpenFileName',side_effect=AssertionError):d.import_pptx_button.click()
        self.assertIsNone(d._pending);self.assertIn('체크',d.message.text());self.assertFalse(self.controller.read().materials.items)
    def test_cancelled_picker_has_no_effect(self):
        d=self.start()
        with patch.object(fixtures.QFileDialog,'getOpenFileName',return_value=('','')):d.import_pptx_button.click()
        self.assertIsNone(d._pending);self.assertFalse(self.controller.read().materials.items)
    def test_explicit_source_replacement_removes_old_stream_and_selection(self):
        d=self.start();self.import_file(d,self.file(),notes=True);self.load(d)
        old=self.controller.read().materials.pptx_assets[0]
        for i in range(2):d.list.item(i).setCheckState(fixtures.Qt.CheckState.Checked)
        d.select_button.click();self.settled(d);self.load(d,1)
        d.pptx_notes.setChecked(False);d.pptx_slide.setChecked(True)
        self.choose(d.replace_pptx_button,self.file('new.pptx',body=shape(9,'새 합성 본문')));self.settled(d)
        view=self.controller.read().materials;self.assertEqual(len(view.items),1);self.assertEqual(view.selection,())
        self.assertEqual(view.pptx_assets[0].asset_id,old.asset_id);self.assertGreater(view.pptx_assets[0].import_revision,old.import_revision)
        self.assertEqual(view.items[0].source.text,'새 합성 본문')
    def test_delete_from_notes_removes_both_streams_and_asset(self):
        d=self.start();self.import_file(d,self.file(),notes=True);self.load(d,1)
        self.assertEqual(d.delete_button.text(),'PPTX 원본 전체 삭제');d.delete_button.click();self.settled(d)
        view=self.controller.read().materials;self.assertFalse(view.items);self.assertFalse(view.pptx_assets)
    def test_programmatic_save_cannot_convert_pptx_to_direct_text(self):
        d=self.start();self.import_file(d,self.file());self.load(d);old=self.controller.read().materials.items[0].source
        d.body.setPlainText('synthetic attempted conversion');d._save()
        self.assertIsNone(d._pending);self.assertIs(self.controller.read().materials.items[0].source,old)
        self.assertIn('읽기 전용',d.message.text())
        d.new_button.click();self.assertFalse(d.body.isReadOnly());self.assertFalse(d.replace_pptx_button.isEnabled())
    def test_bad_replacement_and_wrong_suffix_preserve_whole_asset(self):
        d=self.start();self.import_file(d,self.file(),notes=True);self.load(d)
        old=self.controller.read().materials
        bad=self.folder/'broken.pptx';bad.write_bytes(b'not a zip')
        for p in (bad,self.folder/'wrong.pptm'):
            self.choose(d.replace_pptx_button,p)
            if d._pending is not None:self.settled(d)
            view=self.controller.read().materials;self.assertEqual(view.items,old.items);self.assertEqual(view.pptx_assets,old.pptx_assets)
            self.assertNotIn(str(self.folder),d.message.text());self.assertNotIn('Traceback',d.message.text())
            self.load(d)
    def test_notes_only_missing_text_rejected_without_partial_registration(self):
        d=self.start();self.import_file(d,self.file(notes=False),notes=True,slide=False)
        self.assertFalse(self.controller.read().materials.items);self.assertIn('적용되지 않았습니다',d.message.text())
    def test_close_during_parse_cancels_and_clears_private_preview(self):
        d=self.start();entered=Event();release=Event()
        def blocked(*a,**kw):
            entered.set()
            if not release.wait(2):raise AssertionError('Synthetic release missing')
            return parse_pptx(*a,**kw)
        with patch('backend.livecue.ingestion.pptx.parse_pptx',side_effect=blocked):
            self.choose(d.import_pptx_button,self.file())
            try:self.assertTrue(entered.wait(1));d.close()
            finally:release.set()
            self.until(lambda:self.controller.read().materials)
        self.assertFalse(self.controller.read().materials.items);self.assertFalse(d.body.toPlainText());self.assertFalse(d.source_details.toPlainText())
    def test_stop_during_parse_discards_import_and_closes_editor(self):
        d=self.start();self.import_file(d,self.file(),notes=True);self.load(d,1)
        self.assertTrue(d.body.toPlainText());entered=Event();release=Event();old=self.fx.flow._library
        original_documents=old._documents.copy();original_assets=old._pptx_assets.copy()
        def blocked(*a,**kw):
            entered.set()
            if not release.wait(2):raise AssertionError('Synthetic release missing')
            return parse_pptx(*a,**kw)
        with patch('backend.livecue.ingestion.pptx.parse_pptx',side_effect=blocked):
            self.choose(d.replace_pptx_button,self.file('pending-replacement.pptx'))
            try:self.assertTrue(entered.wait(1));self.window.stop_button.click()
            finally:release.set()
            self.until(lambda:not self.controller.read().worker_alive)
            self.until(lambda:d._closed)
        self.assertIs(self.fx.flow._library,old);self.assertEqual(old._documents,original_documents)
        self.assertEqual(old._pptx_assets,original_assets);self.assertTrue(d._closed);self.assertFalse(self.window._fault)
        self.assertFalse(d.body.toPlainText());self.assertFalse(d.source_details.toPlainText());self.assertIsNone(d._latest)
    def test_context_change_during_parse_preserves_existing_asset(self):
        d=self.start();self.import_file(d,self.file(),notes=True);self.load(d)
        old=self.fx.flow._library;receipt=old.get_pptx_asset(d._current.pptx_origin.asset_id)
        def changed(*a,**kw):result=parse_pptx(*a,**kw);self.fx.session.resume();return result
        with patch('backend.livecue.ingestion.pptx.parse_pptx',side_effect=changed):
            self.choose(d.replace_pptx_button,self.file('racing-replacement.pptx'));self.settled(d)
        self.assertIs(self.fx.flow._library,old);self.assertEqual(old.get_pptx_asset(receipt.asset_id),receipt)
        self.assertIn('적용되지 않았습니다',d.message.text())
    def test_stale_context_disables_actions_until_explicit_reload(self):
        d=self.start();self.import_file(d,self.file());self.load(d)
        self.fx.session.resume();self.until(lambda:d._invalid)
        self.assertFalse(d.import_pptx_button.isEnabled());self.assertFalse(d.replace_pptx_button.isEnabled())
        self.assertFalse(d.pptx_notes.isEnabled());d.reload_button.click();self.assertTrue(d.import_pptx_button.isEnabled())
    def test_untrusted_shape_text_is_plain_inert_preview(self):
        d=self.start();self.import_file(d,self.file(body=shape(2,'<script>synthetic upload</script>')));self.load(d)
        self.assertEqual(d.body.toPlainText(),'<script>synthetic upload</script>');self.assertEqual(self.fx.provider.calls,0)

