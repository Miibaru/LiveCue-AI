"""Offscreen display of catalog provenance; native/model engines not enabled."""
import importlib.util,os,time,threading,unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from backend.livecue.application.desktop_controller import DesktopController,WorkerPhase
from backend.livecue.application.engine_session import SessionControl
from backend.livecue.domain.engines import STTSettings,STTEngine,LLMEngine
from backend.livecue.providers.fakes import FakeSTTProvider,FakeLLMProvider
from apps.windows.livecue_desktop.runtime import DemoRuntime
AVAILABLE=importlib.util.find_spec('PySide6') is not None
if AVAILABLE:
    os.environ['QT_QPA_PLATFORM']='offscreen'
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QCoreApplication,QEvent
    from apps.windows.livecue_desktop.window import LiveCueWindow

@unittest.skipUnless(AVAILABLE,'Dedicated app Qt environment required')
class QtRuntimeCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.stt=FakeSTTProvider(STTEngine.OPENVINO_WHISPER);self.llm=FakeLLMProvider(LLMEngine.LLAMA_CPP_GEMMA)
        self.runtime=DemoRuntime(self.stt,self.llm,synthetic_confirmed=True)
        self.controller=DesktopController(self.runtime.session,publish_interval=.05,runtime_composition=self.runtime.composition)
        self.runtime.attach_controller(self.controller)
        self.window=LiveCueWindow(self.controller,runtime_provenance=self.runtime.provenance);self.window.show()
        self.addCleanup(self.cleanup)
    def cleanup(self):
        if self.controller.read().worker_alive:
            self.controller.post(SessionControl.STOP,user_confirmed=True)
            with ThreadPoolExecutor(1) as owner:self.assertTrue(owner.submit(self.controller.wait_stopped,3).result(5))
        self.runtime.composition.close();self.window.refresh();self.window._timer.stop()
        self.window.close();self.window.deleteLater();QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
    def until(self,predicate):
        end=time.monotonic()+4
        while time.monotonic()<end:
            self.app.processEvents();self.window.refresh()
            if value:=predicate():return value
            time.sleep(.002)
        self.fail('Runtime catalog Qt timeout')
    def start(self):
        self.window.start_button.click();self.until(lambda:'STT: 합성 등록' in self.window.runtime_label.text())
    def test_initial_no_worker_or_engine_then_registered_source_only_after_publication(self):
        self.assertFalse(self.controller.read().worker_alive);self.assertNotIn('합성 등록',self.window.runtime_label.text())
        self.start();self.assertIn('LLM: 합성 등록',self.window.runtime_label.text())
        self.assertEqual((self.stt.calls,self.llm.calls),(0,0));self.assertTrue(self.window.resume_button.isEnabled())
    def test_setting_change_masks_matching_kind_without_claiming_actual_gpu(self):
        self.start();self.controller.post(SessionControl.SET_STT,settings=STTSettings(device='CPU'),user_confirmed=True)
        self.until(lambda:'STT: 설정과 등록 불일치' in self.window.runtime_label.text())
        self.assertIn('LLM: 합성 등록',self.window.runtime_label.text());self.assertNotIn('GPU.0',self.window.runtime_label.text())
    def test_refresh_uses_no_session_or_catalog_query_on_gui_thread(self):
        self.start();original=self.runtime.session.snapshot;ui=threading.current_thread()
        def snapshot():
            if threading.current_thread() is ui:raise AssertionError('GUI backend query')
            return original()
        with patch.object(self.runtime.session,'snapshot',snapshot),patch.object(self.runtime.composition,'provenance',side_effect=AssertionError('GUI catalog query')):
            self.window.refresh();self.assertFalse(self.window._fault)
            self.assertIn('합성 등록',self.window.runtime_label.text())
        with patch.object(self.controller,'read',side_effect=RuntimeError('synthetic-view-failure')):self.window.refresh()
        self.assertTrue(self.window._fault);self.assertNotIn('합성 등록',self.window.runtime_label.text())
        self.window.refresh();self.assertNotIn('합성 등록',self.window.runtime_label.text())
    def test_registration_revocation_worker_observes_stop_and_hides_provenance(self):
        self.start()
        with ThreadPoolExecutor(1) as owner:owner.submit(self.runtime.catalog.revoke,self.runtime.registrations['stt']).result(3)
        self.until(lambda:self.controller.read().worker_phase is WorkerPhase.EXITED)
        self.assertNotIn('합성 등록',self.window.runtime_label.text());self.assertFalse(self.window._card_values)
        self.assertTrue(self.runtime.composition.status()['closed'])
    def test_window_close_waits_worker_and_erases_runtime_metadata(self):
        self.start();self.window.close()
        self.until(lambda:not self.window._timer.isActive())
        self.assertEqual(self.controller.read().worker_phase,WorkerPhase.EXITED)
        self.assertTrue(self.runtime.composition.status()['close_signals_verified'])
        self.assertIsNone(self.window._runtime_provenance);self.assertEqual(self.window.runtime_label.text(),'')

if __name__=='__main__':unittest.main()
