from concurrent.futures import ThreadPoolExecutor
import importlib.util
import os
from pathlib import Path
from threading import Event,current_thread
import tempfile
import time
import unittest
from unittest.mock import patch

AVAILABLE=importlib.util.find_spec('PySide6') is not None
if AVAILABLE:
    os.environ['QT_QPA_PLATFORM']='offscreen'
    from PySide6.QtCore import Qt,QEvent,QCoreApplication
    from PySide6.QtWidgets import QApplication,QFileDialog
    from apps.windows.livecue_desktop.window import LiveCueWindow

import test_material_presentation as fixtures
from backend.livecue.application.material_editor import MaterialEditor
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.application.presentation_cards import PresentationCardProjector
from backend.livecue.domain.materials import MaterialLibrary


@unittest.skipUnless(AVAILABLE,'Dedicated Qt app environment required')
class QtMaterialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])

    def setUp(self):
        self.fx=fixtures.MaterialPresentationTests();self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.editor=MaterialEditor(self.fx.flow)
        self.controller=DesktopController(self.fx.session,publish_interval=.05,material_editor=self.editor,
            review_projectors=(PresentationCardProjector(self.fx.flow),))
        self.window=LiveCueWindow(self.controller);self.addCleanup(self.cleanup)
        self.calls=0

    def cleanup(self):
        self.fx.session.stop()
        if self.controller._thread is not None:
            with ThreadPoolExecutor(max_workers=1) as pool:self.assertTrue(pool.submit(self.controller.wait_stopped,3).result(4))
        self.window._timer.stop();self.window.close();self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
        self.assertEqual(self.fx.provider.calls,self.calls);self.fx.tearDown()

    def until(self,predicate):
        end=time.monotonic()+3
        while time.monotonic()<end:
            self.app.processEvents();self.window.refresh()
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('Synthetic Qt material timeout')

    def start(self):
        self.window.start_button.click();self.until(lambda:self.window.materials_button.isEnabled())
        self.window.materials_button.click();return self.window._material_dialog

    def settled(self,dialog):
        self.until(lambda:dialog._pending is None and self.controller.read().materials is not None)

    def put(self,dialog):
        dialog.title.setText('합성 발표 참고자료');dialog.body.setPlainText('합성 배터리 충전 시간은 30분입니다.')
        dialog.save_button.click();self.settled(dialog)

    def test_cold_window_no_editor_activity_or_implicit_registration(self):
        self.assertFalse(self.window.materials_button.isEnabled())
        self.assertIsNone(self.window._material_dialog)
        self.assertIsNone(self.controller.read().materials)

    def test_actual_create_select_edit_deselect_delete_buttons(self):
        dialog=self.start();self.assertFalse(dialog.isModal());self.put(dialog)
        view=self.controller.read().materials;self.assertEqual(len(view.items),1)
        self.assertFalse(view.items[0].selected)
        self.assertFalse(dialog.save_button.isEnabled())
        dialog.reload_button.click();dialog.list.item(0).setCheckState(Qt.CheckState.Checked)
        dialog.select_button.click();self.settled(dialog)
        self.assertTrue(self.controller.read().materials.items[0].selected)
        dialog.reload_button.click();dialog.list.setCurrentRow(0)
        dialog.body.setPlainText('수정된 합성 자료');dialog.save_button.click();self.settled(dialog)
        self.assertFalse(self.controller.read().materials.items[0].selected)
        dialog.reload_button.click();dialog.list.setCurrentRow(0)
        dialog.delete_button.click();self.settled(dialog)
        self.assertFalse(self.controller.read().materials.items)

    def test_hot_gui_reads_and_button_actions_use_no_backend(self):
        dialog=self.start();owner=current_thread();snapshot=self.editor.snapshot;apply=self.editor.apply
        def guard(function):
            def checked(*args,**kwargs):
                self.assertIsNot(current_thread(),owner);return function(*args,**kwargs)
            return checked
        with patch.object(self.editor,'snapshot',side_effect=guard(snapshot)),patch.object(self.editor,'apply',side_effect=guard(apply)):
            self.put(dialog)
            for _ in range(20):self.window.refresh()

    def test_other_control_invalidates_editor_preserving_typed_input(self):
        dialog=self.start();dialog.body.setPlainText('아직 적용하지 않은 합성 문장')
        self.window.pause_button.click();self.until(lambda:dialog._invalid)
        self.assertEqual(dialog.body.toPlainText(),'아직 적용하지 않은 합성 문장')
        self.assertFalse(dialog.save_button.isEnabled())
        self.assertFalse(self.controller.read().materials.items)

    def test_invalid_input_never_changes_material_or_echoes_backend_errors(self):
        dialog=self.start();dialog.title.setText('');dialog.body.setPlainText('synthetic text')
        dialog.save_button.click();self.window.refresh()
        self.assertFalse(self.controller.read().materials.items)
        self.assertNotIn('Traceback',dialog.message.text())

    def test_explicit_file_picker_imports_only_test_temp_file_on_worker(self):
        dialog=self.start();work=(Path(__file__).resolve().parents[1]/'.work').resolve()
        temporary=tempfile.TemporaryDirectory(prefix='livecue-qt-material-',dir=work);folder=Path(temporary.name).resolve()
        try:
            path=folder/'synthetic.md';path.write_bytes(b'# Synthetic\r\nOnly synthetic test data')
            with patch.object(QFileDialog,'getOpenFileName',return_value=(str(path),'text')):
                dialog.import_button.click()
            self.settled(dialog);source=self.controller.read().materials.items[0].source
            self.assertEqual(source.format.value,'md');self.assertEqual(source.text,'# Synthetic\r\nOnly synthetic test data')
        finally:
            assert folder.parent==work and folder.name.startswith('livecue-qt-material-')
            temporary.cleanup()

    def test_close_cancels_active_parse_and_clears_edit_widgets(self):
        dialog=self.start();entered=Event();release=Event();parse=MaterialLibrary._parse
        def blocked(*args):entered.set();release.wait(2);return parse(*args)
        with patch.object(MaterialLibrary,'_parse',blocked):
            dialog.title.setText('Synthetic');dialog.body.setPlainText('Synthetic pending body');dialog.save_button.click()
            try:
                self.assertTrue(entered.wait(1));dialog.close()
                self.assertFalse(dialog.body.toPlainText())
            finally:release.set()
            self.until(lambda:self.controller.read().materials)
        self.assertFalse(self.controller.read().materials.items)

    def test_material_edit_hides_actual_existing_review_without_new_provider_calls(self):
        source=self.fx.seed();self.assertEqual(self.fx.flow.run(self.fx.ticket(),self.fx.token()).status,'completed')
        self.calls=self.fx.provider.calls
        dialog=self.start();self.until(lambda:self.window.cards['presentation'][2].isEnabled())
        dialog.list.setCurrentRow(0);dialog.body.setPlainText('교체된 합성 자료');dialog.save_button.click()
        self.window.refresh();self.assertFalse(self.window.cards['presentation'][2].isEnabled())
        self.settled(dialog);self.assertFalse(self.fx.flow.drafts())
        self.assertFalse(self.window.cards['presentation'][2].isEnabled())

    def test_window_close_stops_worker_closes_editor_and_clears_material_cache(self):
        dialog=self.start();self.window.close()
        self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED)
        self.until(lambda:not dialog.isVisible())
        view=self.controller.read();self.assertTrue(view.material_cleanup_confirmed)
        self.assertFalse(view.worker_alive);self.assertIsNone(view.materials)
        self.assertTrue(view.session_closed_observed)


    def test_closed_editor_never_reacquires_private_snapshot_on_later_publication(self):
        dialog=self.start();dialog.title.setText('합성 임시 제목');dialog.body.setPlainText('합성 임시 본문')
        dialog.close();self.window.refresh()
        self.assertIsNone(dialog._latest);self.assertIsNone(dialog._baseline);self.assertIsNone(dialog._current)
        self.assertFalse(dialog.title.text());self.assertFalse(dialog.save_button.isEnabled());self.assertFalse(dialog.reload_button.isEnabled())


if __name__=='__main__':unittest.main()
